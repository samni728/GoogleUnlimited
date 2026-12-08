#!/usr/bin/env python3
"""GoogleUnlimited local-only WebUI. Python stdlib; does not import MI3MountMac."""
from __future__ import annotations

import argparse
from collections import deque
from contextlib import contextmanager
from datetime import datetime
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from engine.verify_local_build import verify as verify_owned_engine
from webui import review_thumbnail
STATIC = Path(__file__).resolve().parent
DEFAULT_STATE = STATIC / "state"
MEDIA = frozenset(("jpg jpeg png heic heif webp gif bmp tiff tif avif dng raw cr2 cr3 nef arw orf rw2 pef srw raf mp4 mov mkv avi m4v 3gp 3g2 wmv webm mpg mpeg mts m2ts ts flv vob").split())
VIDEO_EXTS = frozenset("mp4 mov mkv avi m4v 3gp 3g2 wmv webm mpg mpeg mts m2ts ts flv vob".split())
IMAGE_EXTS = MEDIA - VIDEO_EXTS
MIN_SIZE = 10240
MAX_SCAN_FILES = 10000
MAX_REQUEST_BYTES = 16384
PINNED_MAC_CLI_SHA256 = "d697e23c648881cf5e7db7b93f815f6d3dcbd9d7718a40d0edffee90456b0557"


def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def contained(path: Path, root: Path):
    try:
        return os.path.commonpath((str(path), str(root))) == str(root)
    except ValueError:
        return False


class UserError(Exception):
    pass


class Store:
    """Independent database, directory configuration and uploader worker."""

    def __init__(self, state_dir=None, *, allow_upload=False, cli=None,
                 engine="release", worker=True):
        if engine not in ("release", "owned"):
            raise UserError("上传引擎必须为 release 或 owned")
        self.state_dir = Path(state_dir or DEFAULT_STATE).expanduser().resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.state_dir.chmod(0o700)
        self.db = self.state_dir / "queue.sqlite3"
        self.credentials = self.state_dir / "gotohp.config"
        self.engine = engine
        self.cli = Path(cli or (
            ROOT / "engine/bin/gotohp-cli-owned-arm64" if engine == "owned"
            else ROOT / "gotohp-cli-macos-universal"))
        self.allow_upload = allow_upload
        self.upload_enabled = False
        self.monitor_enabled = False
        self.auto_sync_requested = False
        self.lock = threading.RLock()
        self.scan_lock = threading.Lock()
        self.scan_request_lock = threading.Lock()
        self.scan_pending = False
        self.scan_pending_source_ids = set()
        self.scan_thread_running = False
        self.scan_thread = None
        self.scan_running = False
        self.scanning_sources = set()
        self.last_scan = None
        self.last_scan_error = None
        self.last_scan_report = None
        self.progress_lock = threading.RLock()
        self.live_progress = None
        self.stop_event = threading.Event()
        self.wake_event = threading.Event()
        self._initialize()
        # Only restore an explicitly enabled, locally authorized sync policy.
        # A user stop remains stopped across service restart and disk remount.
        with self.connection() as con:
            setting = con.execute("SELECT value FROM settings WHERE key='auto_sync'").fetchone()
            self.auto_sync_requested = bool(setting and setting["value"] == "1")
        if self.auto_sync_requested and worker:
            try:
                self._ensure_upload_ready()
            except UserError:
                pass  # Fail closed if the account or pinned engine is unavailable.
            else:
                self.monitor_enabled = True
                self.upload_enabled = True
        # Rebuild historical summaries from SQLite alone (no disk or NAS reads).
        with self.connection() as con:
            source_ids = [row["id"] for row in con.execute("SELECT id FROM sources")]
        for source_id in source_ids:
            self._rebuild_folder_index(source_id)
        self.thread = None
        if worker:
            self.thread = threading.Thread(target=self._worker_loop, daemon=True, name="gu-webui-worker")
            self.thread.start()

    @contextmanager
    def connection(self):
        with self.lock:
            conn = sqlite3.connect(str(self.db), timeout=10)
            conn.row_factory = sqlite3.Row
            try:
                yield conn
                conn.commit()
            finally:
                conn.close()

    def _initialize(self):
        with self.connection() as con:
            con.executescript("""
              PRAGMA journal_mode=WAL;
              CREATE TABLE IF NOT EXISTS sources (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                path TEXT NOT NULL UNIQUE,
                kind TEXT NOT NULL CHECK(kind IN ('directory','file')),
                enabled INTEGER NOT NULL DEFAULT 1,
                upload_ready INTEGER NOT NULL DEFAULT 0,
                added_at TEXT NOT NULL,
                archived INTEGER NOT NULL DEFAULT 0,
                location_kind TEXT NOT NULL DEFAULT 'local',
                mount_root TEXT NOT NULL DEFAULT '',
                availability TEXT NOT NULL DEFAULT 'unknown',
                last_checked_at TEXT NOT NULL DEFAULT '',
                ui_visibility TEXT NOT NULL DEFAULT 'visible',
                album_name TEXT NOT NULL DEFAULT '',
                album_key TEXT NOT NULL DEFAULT '',
                album_confirmed INTEGER NOT NULL DEFAULT 0,
                album_confirmed_at TEXT NOT NULL DEFAULT '',
                upload_quality TEXT NOT NULL DEFAULT 'original'
              );
              CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                path TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL,
                source_id INTEGER NOT NULL,
                bytes INTEGER NOT NULL,
                digest TEXT NOT NULL,
                mtime_ns INTEGER NOT NULL DEFAULT 0,
                media_kind TEXT NOT NULL DEFAULT '',
                extension TEXT NOT NULL DEFAULT '',
                first_seen_at TEXT NOT NULL DEFAULT '',
                last_seen_at TEXT NOT NULL DEFAULT '',
                last_scan_token TEXT NOT NULL DEFAULT '',
                file_available INTEGER NOT NULL DEFAULT 1,
                cloud_verified_at TEXT NOT NULL DEFAULT '',
                cloud_verify_method TEXT NOT NULL DEFAULT '',
                ctime_ns INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                retry_at REAL NOT NULL DEFAULT 0,
                error TEXT NOT NULL DEFAULT '',
                media_key TEXT NOT NULL DEFAULT '',
                duplicate_of INTEGER,
                change_kind TEXT NOT NULL DEFAULT '',
                completed_at TEXT NOT NULL DEFAULT '',
                duration_seconds REAL NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
              );
              CREATE INDEX IF NOT EXISTS idx_jobs_work ON jobs(status,retry_at);
              CREATE INDEX IF NOT EXISTS idx_jobs_digest ON jobs(digest,status);
              CREATE TABLE IF NOT EXISTS folder_index (
                source_id INTEGER NOT NULL,
                path TEXT NOT NULL,
                file_count INTEGER NOT NULL,
                image_count INTEGER NOT NULL,
                video_count INTEGER NOT NULL,
                total_bytes INTEGER NOT NULL,
                accepted_count INTEGER NOT NULL,
                verified_count INTEGER NOT NULL,
                failed_count INTEGER NOT NULL,
                missing_count INTEGER NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(source_id,path)
              );
              CREATE TABLE IF NOT EXISTS source_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                created_at TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT ''
              );
              CREATE INDEX IF NOT EXISTS idx_source_events_id
                ON source_events(source_id,id);
              CREATE TABLE IF NOT EXISTS job_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id INTEGER NOT NULL,
                path TEXT NOT NULL,
                name TEXT NOT NULL,
                source_id INTEGER NOT NULL,
                bytes INTEGER NOT NULL,
                digest TEXT NOT NULL,
                mtime_ns INTEGER NOT NULL DEFAULT 0,
                ctime_ns INTEGER NOT NULL DEFAULT 0,
                media_kind TEXT NOT NULL DEFAULT '',
                extension TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                media_key TEXT NOT NULL DEFAULT '',
                duplicate_of INTEGER,
                cloud_verified_at TEXT NOT NULL DEFAULT '',
                cloud_verify_method TEXT NOT NULL DEFAULT '',
                attempts INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                archived_at TEXT NOT NULL
              );
              CREATE INDEX IF NOT EXISTS idx_job_history_job ON job_history(job_id,id);
              CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
              );
            """)
            source_cols = {
                "upload_ready": "INTEGER NOT NULL DEFAULT 0",
                "archived": "INTEGER NOT NULL DEFAULT 0",
                "location_kind": "TEXT NOT NULL DEFAULT 'local'",
                "mount_root": "TEXT NOT NULL DEFAULT ''",
                "availability": "TEXT NOT NULL DEFAULT 'unknown'",
                "last_checked_at": "TEXT NOT NULL DEFAULT ''",
                "ui_visibility": "TEXT NOT NULL DEFAULT 'visible'",
                "album_name": "TEXT NOT NULL DEFAULT ''",
                "album_key": "TEXT NOT NULL DEFAULT ''",
                "album_confirmed": "INTEGER NOT NULL DEFAULT 0",
                "album_confirmed_at": "TEXT NOT NULL DEFAULT ''",
                "upload_quality": "TEXT NOT NULL DEFAULT 'original'",
            }
            job_cols = {
                "mtime_ns": "INTEGER NOT NULL DEFAULT 0",
                "media_kind": "TEXT NOT NULL DEFAULT ''",
                "extension": "TEXT NOT NULL DEFAULT ''",
                "first_seen_at": "TEXT NOT NULL DEFAULT ''",
                "last_seen_at": "TEXT NOT NULL DEFAULT ''",
                "last_scan_token": "TEXT NOT NULL DEFAULT ''",
                "file_available": "INTEGER NOT NULL DEFAULT 1",
                "cloud_verified_at": "TEXT NOT NULL DEFAULT ''",
                "cloud_verify_method": "TEXT NOT NULL DEFAULT ''",
                "ctime_ns": "INTEGER NOT NULL DEFAULT 0",
                "change_kind": "TEXT NOT NULL DEFAULT ''",
                "completed_at": "TEXT NOT NULL DEFAULT ''",
                "duration_seconds": "REAL NOT NULL DEFAULT 0",
            }
            for table, columns in (("sources", source_cols), ("jobs", job_cols)):
                existing = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
                for column, definition in columns.items():
                    if column not in existing:
                        con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            # Existing sources receive a suggested album name without authorizing
            # any upload. Preserve a previously confirmed custom album name.
            for row in con.execute("SELECT id,path,album_name FROM sources WHERE album_name=''"):
                con.execute("UPDATE sources SET album_name=? WHERE id=?",
                            (Path(row["path"]).name, row["id"]))
            # Migrate pre-WebUI-upgrade jobs in place. Never erase their status.
            older = con.execute("""SELECT id,name,updated_at FROM jobs
                                   WHERE media_kind='' OR first_seen_at=''""").fetchall()
            for job in older:
                ext = Path(job["name"]).suffix.lstrip(".").lower()
                kind = "video" if ext in VIDEO_EXTS else "image" if ext in IMAGE_EXTS else "unknown"
                con.execute("""UPDATE jobs SET media_kind=?,extension=?,
                               first_seen_at=CASE WHEN first_seen_at='' THEN ? ELSE first_seen_at END,
                               last_seen_at=CASE WHEN last_seen_at='' THEN ? ELSE last_seen_at END
                               WHERE id=?""",
                            (kind, ext, job["updated_at"], job["updated_at"], job["id"]))
            # Crash after an API request may have already uploaded the file.
            # Require an explicit human decision before retrying such jobs.
            con.execute("""UPDATE jobs SET status='interrupted',
                           error='上次上传进程中断，云端结果未知。请人工核对后决定是否重试',
                           updated_at=? WHERE status='uploading'""", (now(),))
            # Old versions physically deleted source rows while retaining jobs.
            # Restore the *source metadata only* as an archived, disabled source.
            # This preserves the original source IDs, media ledger and progress
            # without reading files, re-scanning, or starting any upload.
            orphans = con.execute("""SELECT DISTINCT j.source_id FROM jobs j
                        LEFT JOIN sources s ON s.id=j.source_id
                        WHERE s.id IS NULL ORDER BY j.source_id""").fetchall()
            for orphan in orphans:
                source_id = orphan["source_id"]
                paths = [row["path"] for row in con.execute(
                    "SELECT path FROM jobs WHERE source_id=?", (source_id,))]
                if not paths:
                    continue
                if len(paths) == 1:
                    recovered_path = str(Path(paths[0]))
                    kind = "file"
                else:
                    recovered_path = os.path.commonpath(paths)
                    kind = "directory"
                try:
                    con.execute("""INSERT INTO sources
                           (id,path,kind,enabled,added_at,archived,location_kind,
                            mount_root,availability,last_checked_at)
                           VALUES(?,?,?,0,?,1,'local','','archived',?)""",
                                (source_id, recovered_path, kind, now(), now()))
                except sqlite3.IntegrityError:
                    # A collision with another active source must not overwrite
                    # either source or change historic backup results.
                    print("WebUI: overlapping legacy source path needs manual review",
                          flush=True)
        self.db.chmod(0o600)

    def _path(self, raw, *, kind=None):
        if not isinstance(raw, str) or len(raw) > 4096:
            raise UserError("请输入有效的本地路径")
        item = Path(raw.strip()).expanduser()
        if not item.is_absolute() or item.is_symlink():
            raise UserError("必须选择 Mac 的绝对路径，不能选择符号链接")
        item = item.resolve(strict=False)
        roots = [Path.home().resolve(), Path("/Volumes").resolve()]
        if not any(contained(item, root) for root in roots):
            raise UserError("只允许浏览 Mac 用户目录和 /Volumes 外接磁盘")
        protected = Path.home() / "Library" / "Application Support" / "MI3MountMac"
        if contained(item, protected):
            raise UserError("MI3MountMac 的运行目录受到保护，不能作为上传源")
        if kind == "directory" and not item.is_dir():
            raise UserError("文件夹不存在或不可访问")
        if kind == "file":
            if not item.is_file() or not self._eligible(item):
                raise UserError("请选择已存在且至少 10 KB 的照片或视频文件")
        return item

    @staticmethod
    def _mounted_volumes():
        """Read macOS mount table only. Never mount volumes or read credentials."""
        volumes = []
        if sys.platform != "darwin":
            return volumes
        try:
            result = subprocess.run(["/sbin/mount"], capture_output=True, text=True,
                                    timeout=5, check=False)
            if result.returncode:
                return volumes
        except (OSError, subprocess.TimeoutExpired):
            return volumes
        network_fs = {"smbfs", "nfs", "afpfs", "webdav", "fuse.sshfs", "macfuse"}
        for line in result.stdout.splitlines():
            match = re.match(r"^.*? on (.+?) \(([^,)]+)", line)
            if not match:
                continue
            mountpoint = Path(match.group(1))
            if not mountpoint.is_absolute() or mountpoint.is_symlink():
                continue
            fs_type = match.group(2).strip().lower()
            if not (contained(mountpoint, Path("/Volumes")) or
                    contained(mountpoint, Path.home())):
                continue
            if fs_type not in network_fs:
                continue
            volumes.append({"name": mountpoint.name, "path": str(mountpoint),
                            "fs_type": fs_type, "kind": "network", "mounted": True})
        return volumes

    def volumes(self):
        network = self._mounted_volumes()
        network_paths = {v["path"] for v in network}
        local = []
        root = Path("/Volumes")
        try:
            for item in root.iterdir():
                if (item.name.startswith(".") or item.is_symlink() or
                        str(item) in network_paths or not item.is_dir()):
                    continue
                local.append({"name": item.name, "path": str(item),
                              "fs_type": "local/other", "kind": "local", "mounted": True})
        except OSError:
            pass
        return {"network": network, "local": sorted(local, key=lambda v: v["name"].lower())}

    def connect_share(self, raw):
        """Ask macOS Finder to mount SMB; macOS owns all authentication dialogs."""
        if sys.platform != "darwin":
            raise UserError("连接共享需在 Mac 上运行；Linux 可先在系统中挂载")
        if not isinstance(raw, str) or len(raw) > 2048:
            raise UserError("请输入有效的 SMB 共享地址")
        try:
            uri = urlsplit(raw.strip())
            if (uri.scheme.lower() != "smb" or not uri.hostname or uri.username or
                    uri.password or uri.query or uri.fragment or "@" in uri.netloc):
                raise UserError("仅支持不含账号密码的 smb://服务器/共享目录 地址")
        except ValueError as exc:
            raise UserError("SMB 地址格式不正确") from exc
        try:
            subprocess.Popen(["/usr/bin/open", "-a", "Finder", raw.strip()],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, close_fds=True)
        except OSError as exc:
            raise UserError("无法请求 Finder 连接共享，请在 Finder 中手动连接服务器") from exc
        return {"requested": True, "message": "已请求 Finder 连接。请在 macOS 窗口完成授权，然后刷新网络磁盘列表；尚未确认挂载成功"}

    @staticmethod
    def _eligible(file):
        try:
            return (not file.is_symlink() and file.is_file()
                    and file.suffix.lstrip(".").lower() in MEDIA
                    and file.stat().st_size >= MIN_SIZE)
        except OSError:
            return False

    @staticmethod
    def _digest(file):
        hasher = hashlib.sha256()
        with file.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                hasher.update(chunk)
        return hasher.hexdigest()

    def browse(self, raw=None):
        directory = self._path(raw or str(Path.home()), kind="directory")
        folders, files = [], []
        try:
            children = sorted(directory.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
        except OSError as exc:
            raise UserError("无法读取目录") from exc
        for item in children[:600]:
            if item.name.startswith(".") or item.is_symlink():
                continue
            if item.is_dir() and not item.name.endswith((".app", ".photoslibrary")):
                folders.append({"name": item.name, "path": str(item)})
            elif self._eligible(item):
                files.append({"name": item.name, "path": str(item), "bytes": item.stat().st_size})
        parent = directory.parent if directory != Path.home() else None
        if parent and not (contained(parent, Path.home()) or contained(parent, Path("/Volumes"))):
            parent = None
        return {"path": str(directory), "parent": str(parent) if parent else None,
                "folders": folders[:300], "files": files[:300]}

    def sources(self, include_hidden=True):
        with self.connection() as con:
            rows = [dict(r) for r in con.execute("""SELECT s.*,
                       (SELECT COUNT(*) FROM jobs j WHERE j.source_id=s.id) AS indexed_files,
                       (SELECT COUNT(*) FROM folder_index f WHERE f.source_id=s.id) AS indexed_folders,
                       (SELECT COUNT(*) FROM jobs j WHERE j.source_id=s.id AND j.media_kind='image') AS images,
                       (SELECT COUNT(*) FROM jobs j WHERE j.source_id=s.id AND j.media_kind='video') AS videos,
                       (SELECT COUNT(*) FROM jobs j WHERE j.source_id=s.id AND j.status='api_accepted') AS api_accepted,
                       (SELECT COUNT(*) FROM jobs j WHERE j.source_id=s.id AND j.status='uploading') AS uploading,
                       (SELECT COUNT(*) FROM jobs j WHERE j.source_id=s.id AND j.status='pending_review') AS pending_review_count,
                       (SELECT COALESCE(SUM(j.bytes),0) FROM jobs j WHERE j.source_id=s.id AND j.status='pending_review') AS pending_review_bytes,
                       (SELECT COUNT(*) FROM jobs j WHERE j.source_id=s.id AND j.status='pending_review' AND j.change_kind='changed') AS changed_count,
                       (SELECT COUNT(*) FROM jobs j WHERE j.source_id=s.id AND j.cloud_verified_at!='') AS cloud_verified
                       FROM sources s WHERE (?=1 OR s.ui_visibility='visible')
                       ORDER BY s.archived,s.id DESC""", (int(include_hidden),))]
        for row in rows:
            row["scanning"] = row["id"] in self.scanning_sources
        return rows

    def source_events(self, source_id):
        with self.connection() as con:
            source = con.execute("SELECT id FROM sources WHERE id=?", (int(source_id),)).fetchone()
            if not source:
                raise UserError("历史来源不存在")
            return [dict(row) for row in con.execute(
                """SELECT id,source_id,action,created_at,note FROM source_events
                   WHERE source_id=? ORDER BY id DESC LIMIT 80""", (int(source_id),))]

    @staticmethod
    def _event(con, source_id, action, note=""):
        con.execute("""INSERT INTO source_events(source_id,action,created_at,note)
                       VALUES(?,?,?,?)""", (source_id, action, now(), note))

    def set_album(self, source_id, title):
        """Set and explicitly confirm one album for this source; never auto-upload."""
        if (not isinstance(title, str) or not 1 <= len(title.strip()) <= 120 or
                title != title.strip() or any(ord(c) < 32 or ord(c) == 127 for c in title)):
            raise UserError("相册名称必须为 1–120 个非控制字符，不能有首尾空格")
        with self.connection() as con:
            source = con.execute("SELECT id,album_name,album_key,upload_ready FROM sources WHERE id=?",
                                 (int(source_id),)).fetchone()
            if not source:
                raise UserError("来源不存在")
            if self.upload_enabled and source["upload_ready"]:
                raise UserError("请先暂停此来源的上传，再修改相册名称")
            if con.execute("""SELECT 1 FROM jobs WHERE source_id=? AND status='uploading'
                              LIMIT 1""", (int(source_id),)).fetchone():
                raise UserError("来源有进行中的上传，请在结束后修改相册")
            if source["album_key"] and source["album_name"] != title:
                raise UserError("已绑定云端相册 ID，不能仅改本地名称而创建重复相册")
            con.execute("""UPDATE sources SET album_name=?,album_confirmed=1,
                           album_confirmed_at=? WHERE id=?""",
                        (title, now(), int(source_id)))
            self._event(con, int(source_id), "album_confirmed",
                        "用户确认相册名：" + title)
        return self.sources()

    @staticmethod
    def _album_key(value):
        """Accept a Google Photos existing album URL or key, never an album title."""
        if not isinstance(value, str):
            raise UserError("请输入已有相册的 Google Photos 链接或 ID")
        value = value.strip()
        if value.startswith("https://photos.google.com/album/"):
            parsed = urlsplit(value)
            value = parsed.path.removeprefix("/album/")
        if not re.fullmatch(r"AF1Qip[A-Za-z0-9_-]{8,500}", value):
            raise UserError("相册 ID 无效，请在 Google Photos 打开目标相册复制链接")
        return value

    def bind_album(self, source_id, album_ref):
        """Explicitly reuse an existing album. Never moves or deletes cloud media."""
        key = self._album_key(album_ref)
        with self.connection() as con:
            source = con.execute(
                "SELECT id,album_name,album_key,upload_ready FROM sources WHERE id=?",
                (int(source_id),)).fetchone()
            if not source or not source["album_name"]:
                raise UserError("请先设置相册名称")
            if self.upload_enabled and source["upload_ready"]:
                raise UserError("请先暂停此来源的上传，再绑定相册")
            if con.execute("""SELECT 1 FROM jobs WHERE source_id=? AND status='uploading'
                              LIMIT 1""", (int(source_id),)).fetchone():
                raise UserError("等待当前文件上传完成后再绑定相册")
            if source["album_key"] and source["album_key"] != key:
                raise UserError("已绑定另一个相册，不能直接覆盖，避免文件分散")
            con.execute("""UPDATE sources SET album_key=?,album_confirmed=1,
                           album_confirmed_at=? WHERE id=?""",
                        (key, now(), int(source_id)))
            self._event(con, int(source_id), "album_bound", "已绑定现有 Google Photos 相册")
        self.wake_event.set()
        return self.sources()

    def set_upload_quality(self, source_id, quality):
        """Change the upload quality for future media only."""
        if quality not in ("storage_saver", "original"):
            raise UserError("仅支持 Storage saver 或 Original quality")
        with self.connection() as con:
            source = con.execute("SELECT upload_quality,upload_ready FROM sources WHERE id=?",
                                 (int(source_id),)).fetchone()
            if not source:
                raise UserError("来源不存在")
            if self.upload_enabled and source["upload_ready"]:
                raise UserError("请先暂停此来源的上传，再调整画质")
            if con.execute("""SELECT 1 FROM jobs WHERE source_id=? AND status='uploading'
                              LIMIT 1""", (int(source_id),)).fetchone():
                raise UserError("当前文件正在上传，请上传结束后再修改画质")
            if source["upload_quality"] != quality:
                con.execute("UPDATE sources SET upload_quality=? WHERE id=?",
                            (quality, int(source_id)))
                self._event(con, int(source_id), "upload_quality", "后续上传画质：" + quality)
        return self.sources()

    def set_display(self, source_id, mode):
        if mode not in ("visible", "hidden", "removed"):
            raise UserError("无效的显示操作")
        with self.connection() as con:
            row = con.execute("SELECT id,ui_visibility FROM sources WHERE id=?",
                              (int(source_id),)).fetchone()
            if not row:
                raise UserError("来源不存在")
            if row["ui_visibility"] == mode:
                pass
            elif mode == "removed":
                # Detach source without touching any job's progress or its files.
                con.execute("""UPDATE sources SET ui_visibility='removed',archived=1,
                               enabled=0,upload_ready=0,availability='archived',last_checked_at=? WHERE id=?""",
                            (now(), int(source_id)))
            else:
                con.execute("UPDATE sources SET ui_visibility=? WHERE id=?",
                            (mode, int(source_id)))
            if row["ui_visibility"] != mode:
                self._event(con, int(source_id), mode, "界面操作；文件及任务历史未删除")
        return self.sources()

    @staticmethod
    def _jobs_filter(source_id=None, kind=None, status=None, include_hidden=True):
        query = " FROM jobs WHERE 1=1"
        params = []
        if not include_hidden:
            query += """ AND source_id IN
                     (SELECT id FROM sources WHERE ui_visibility='visible')"""
        if source_id is not None:
            query += " AND source_id=?"
            params.append(int(source_id))
        if kind in ("image", "video"):
            query += " AND media_kind=?"
            params.append(kind)
        if status in ("pending_review", "queued", "uploading", "retrying", "failed", "interrupted", "paused",
                      "api_accepted", "duplicate"):
            query += " AND status=?"
            params.append(status)
        return query, params

    def jobs_total(self, source_id=None, kind=None, status=None, include_hidden=True):
        clause, params = self._jobs_filter(source_id, kind, status, include_hidden)
        with self.connection() as con:
            return con.execute("SELECT COUNT(*)" + clause, params).fetchone()[0]

    def jobs(self, limit=120, source_id=None, kind=None, status=None,
             offset=0, include_hidden=True):
        query = """SELECT id,path,name,source_id,bytes,digest,status,attempts,
                   media_kind,extension,first_seen_at,last_seen_at,
                   file_available,cloud_verified_at,cloud_verify_method,
                   retry_at,error,duplicate_of,change_kind,completed_at,duration_seconds,updated_at"""
        clause, params = self._jobs_filter(source_id, kind, status, include_hidden)
        query += clause + " ORDER BY id DESC LIMIT ? OFFSET ?"
        params.extend((min(500, max(1, int(limit))), min(1000000, max(0, int(offset)))))
        with self.connection() as con:
            rows = con.execute(query, params)
            return [dict(row) for row in rows]

    def duplicate_review_groups(self, limit=30, offset=0):
        """Read-only exact-hash groups of available, visible, pending files."""
        limit = min(50, max(1, int(limit)))
        offset = min(1000000, max(0, int(offset)))
        scope = """FROM jobs j JOIN sources s ON s.id=j.source_id
                   WHERE j.status='pending_review' AND j.file_available=1
                     AND s.archived=0 AND s.ui_visibility='visible'
                     AND length(j.digest)=64"""
        grouped = ("SELECT j.digest,COUNT(*) n,MIN(j.bytes) bytes,"
                   "COUNT(DISTINCT j.source_id) source_count " + scope +
                   " GROUP BY j.digest HAVING COUNT(*)>1")
        with self.connection() as con:
            total = con.execute("SELECT COUNT(*) FROM ("+grouped+")").fetchone()[0]
            rows = con.execute(grouped + " ORDER BY n DESC,j.digest LIMIT ? OFFSET ?",
                               (limit,offset)).fetchall()
        return {"groups":[dict(x) for x in rows],"total":total,"limit":limit,"offset":offset,
                "read_only":True}

    def duplicate_review_members(self,digest,limit=50,offset=0):
        if not isinstance(digest,str) or not re.fullmatch(r"[0-9a-f]{64}",digest):
            raise UserError("无效内容指纹")
        limit=min(100,max(1,int(limit)))
        offset=min(1000000,max(0,int(offset)))
        scope="""FROM jobs j JOIN sources s ON s.id=j.source_id
                 WHERE j.digest=? AND j.status='pending_review'
                   AND j.file_available=1 AND s.archived=0
                   AND s.ui_visibility='visible'"""
        with self.connection() as con:
            total=con.execute("SELECT COUNT(*) "+scope,(digest,)).fetchone()[0]
            rows=con.execute("""SELECT j.id,j.name,j.path,j.bytes,j.source_id,
                         j.media_kind,s.album_name """+scope+
                         " ORDER BY j.source_id,j.id LIMIT ? OFFSET ?",
                         (digest,limit,offset)).fetchall()
        return {"members":[dict(x) for x in rows],"total":total,"limit":limit,
                "offset":offset,"read_only":True}

    def duplicate_review_thumbnail(self, job_id):
        if type(job_id) is not int or job_id<=0:
            raise UserError("无效照片编号")
        with self.connection() as con:
            row=con.execute("""SELECT j.path,s.path source_path,s.kind
                FROM jobs j JOIN sources s ON s.id=j.source_id
                WHERE j.id=? AND j.status='pending_review' AND j.file_available=1
                AND j.media_kind='image' AND s.archived=0
                AND s.ui_visibility='visible'""",(job_id,)).fetchone()
        if not row:
            raise UserError("此照片不允许预览")
        try:
            return review_thumbnail.create_thumbnail(row["path"],row["source_path"],
                                                       source_kind=row["kind"])
        except review_thumbnail.PreviewUnavailable as exc:
            raise UserError("此照片格式或路径无法预览") from exc

    def folders(self, source_id):
        with self.connection() as con:
            return [dict(row) for row in con.execute("""SELECT * FROM folder_index
                       WHERE source_id=? ORDER BY path LIMIT 500""", (int(source_id),))]

    def status(self, include_hidden=True):
        with self.connection() as con:
            scope = ("" if include_hidden else
                     " WHERE source_id IN (SELECT id FROM sources WHERE ui_visibility='visible')")
            rows = con.execute("""SELECT status,COUNT(*) n,COALESCE(SUM(bytes),0) size
                                  FROM jobs""" + scope + " GROUP BY status")
            counts = {r["status"]: {"count": r["n"], "bytes": r["size"]} for r in rows}
            indexed = con.execute("""SELECT COUNT(*) files,
                            SUM(CASE WHEN media_kind='image' THEN 1 ELSE 0 END) images,
                            SUM(CASE WHEN media_kind='video' THEN 1 ELSE 0 END) videos,
                            SUM(CASE WHEN cloud_verified_at!='' THEN 1 ELSE 0 END) manually_verified,
                            COALESCE(SUM(bytes),0) bytes
                            FROM jobs""" + scope).fetchone()
            hidden_sources = con.execute("""SELECT COUNT(*) FROM sources
                                 WHERE ui_visibility!='visible'""").fetchone()[0]
            stored_files = con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        credentials_present = self.credentials.is_file() and self.credentials.stat().st_mode & 0o077 == 0
        cli_present = self.cli.is_file()
        owned_verified = False
        if self.engine == "owned" and cli_present:
            owned_verified, _ = verify_owned_engine(ROOT)
        return {"monitor_enabled": self.monitor_enabled, "upload_enabled": self.upload_enabled,
                "auto_sync_enabled": self.monitor_enabled and self.upload_enabled,
                "auto_sync_requested": self.auto_sync_requested,
                "allow_real_upload": self.allow_upload, "credentials_present": credentials_present,
                "cli_present": cli_present, "upload_engine": self.engine,
                "owned_build_verified": owned_verified,
                "scan_running": self.scan_running,
                "last_scan": self.last_scan, "last_scan_error": self.last_scan_error,
                "last_scan_report": self.last_scan_report,
                "sources": self.sources(include_hidden=include_hidden),
                "hidden_sources": hidden_sources,
                "stored_files": stored_files,
                "counts": counts,
                "indexed": {k: indexed[k] or 0 for k in indexed.keys()},
                "supported_formats": {"image": sorted(IMAGE_EXTS), "video": sorted(VIDEO_EXTS)},
                "cloud_verification": "not_available",
                "progress_source": "gotohp JSONL byte events; actual request-body bytes",
                "upload_progress": self.progress_snapshot()}

    def add_source(self, raw, kind):
        if kind not in ("directory", "file"):
            raise UserError("来源类型无效")
        path = str(self._path(raw, kind=kind))
        if path in (str(Path.home()), "/Volumes"):
            raise UserError("请选一个具体文件夹，而不是整个用户目录或磁盘根目录")
        network_matches = [v for v in self._mounted_volumes()
                           if contained(Path(path), Path(v["path"]))]
        matched = max(network_matches, key=lambda v: len(v["path"])) if network_matches else None
        with self.connection() as con:
            prior = con.execute("SELECT id,archived,ui_visibility FROM sources WHERE path=?",
                                (path,)).fetchone()
            con.execute("""INSERT INTO sources
                           (path,kind,enabled,upload_ready,added_at,archived,location_kind,mount_root,availability,last_checked_at,upload_quality)
                           VALUES(?,?,1,0,?,0,?,?, 'online',?,'original')
                           ON CONFLICT(path) DO UPDATE SET
                           kind=excluded.kind,enabled=1,upload_ready=0,archived=0,ui_visibility='visible',
                           location_kind=excluded.location_kind,mount_root=excluded.mount_root,
                           availability='unknown',last_checked_at=excluded.last_checked_at""",
                        (path, kind, now(), "network" if matched else "local",
                         matched["path"] if matched else "", now()))
            source = con.execute("SELECT id FROM sources WHERE path=?", (path,)).fetchone()
            con.execute("""UPDATE sources SET album_name=? WHERE id=? AND album_name=''""",
                        (Path(path).name, source["id"]))
            if prior:
                # A reattached source may have queued jobs paused when it was
                # disabled. Restore their queue state, but upload_ready stays
                # OFF so reattachment alone never authorizes an upload.
                con.execute("""UPDATE jobs SET status='queued',updated_at=?
                               WHERE source_id=? AND status='paused'""",
                            (now(), source["id"]))
            # A suggested folder name is not consent to upload. A new source
            # must confirm its album and enable uploading explicitly.
            self._event(con, source["id"],
                        "reload" if prior else "added",
                        "复用原索引与所有备份状态" if prior else "新增来源")
        # A re-addition refreshes the known path. Unchanged files are handled
        # by the cached size/mtime/ctime branch without rehashing the media.
        self.request_scan(source["id"])
        self.wake_event.set()
        return self.sources()

    def _set_source(self, source_id, enabled=None, remove=False):
        with self.connection() as con:
            row = con.execute("SELECT id,archived FROM sources WHERE id=?", (source_id,)).fetchone()
            if not row:
                raise UserError("该来源不存在")
            if remove:
                # Backwards-compatible 'remove' means remove only from WebUI.
                con.execute("""UPDATE sources SET archived=1,enabled=0,upload_ready=0,
                               ui_visibility='removed',availability='archived',
                               last_checked_at=? WHERE id=?""",
                            (now(), source_id))
                self._event(con, source_id, "removed", "仅移除 WebUI 显示；保留全部原任务状态")
            else:
                if row["archived"]:
                    raise UserError("此来源已归档，请先恢复历史来源")
                con.execute("UPDATE sources SET enabled=? WHERE id=?", (int(enabled), source_id))
                if not enabled:
                    con.execute("UPDATE sources SET upload_ready=0 WHERE id=?", (source_id,))
                    con.execute("""UPDATE jobs SET status='paused',updated_at=?
                                   WHERE source_id=? AND status IN ('queued','retrying')""", (now(), source_id))
                else:
                    con.execute("""UPDATE jobs SET status='queued',updated_at=?
                                   WHERE source_id=? AND status='paused'""", (now(), source_id))
        if enabled:
            self.wake_event.set()

    def restore_source(self, source_id):
        with self.connection() as con:
            row = con.execute("SELECT path,kind FROM sources WHERE id=?", (int(source_id),)).fetchone()
            if not row:
                raise UserError("历史来源不存在")
        # Restore saved metadata immediately. Don't hash a huge 80+ GB volume
        # merely because the user opened its historical index.
        self._path(row["path"], kind=row["kind"])
        with self.connection() as con:
            con.execute("""UPDATE sources SET archived=0,enabled=1,upload_ready=0,ui_visibility='visible',
                           availability='unknown',
                           last_checked_at=? WHERE id=?""", (now(), source_id))
            con.execute("""UPDATE jobs SET status='queued',updated_at=?
                           WHERE source_id=? AND status='paused'""",
                        (now(), int(source_id)))
            self._event(con, source_id, "restored", "保留既有媒体索引和上传状态")
        self.request_scan(int(source_id))
        self.wake_event.set()
        return self.sources()

    def set_cloud_verified(self, job_id, verified):
        with self.connection() as con:
            row = con.execute("SELECT status FROM jobs WHERE id=?", (int(job_id),)).fetchone()
            if not row or row["status"] != "api_accepted":
                raise UserError("只有 API 已接收的任务可以在人工核对后标记云端确认")
            con.execute("""UPDATE jobs SET cloud_verified_at=?,cloud_verify_method=?,updated_at=?
                           WHERE id=?""",
                        (now() if verified else "", "manual" if verified else "", now(), job_id))
            source_id = con.execute("SELECT source_id FROM jobs WHERE id=?", (job_id,)).fetchone()[0]
        self._rebuild_folder_index(source_id)

    def _add_job(self, source_id, file, scan_token=""):
        """Index one stable media file; new/changed content waits for human review."""
        if not self._eligible(file):
            return "ignored"
        try:
            before = file.stat()
            size = before.st_size
            mtime_ns = before.st_mtime_ns
            ctime_ns = before.st_ctime_ns
            extension = file.suffix.lstrip(".").lower()
            media_kind = "video" if extension in VIDEO_EXTS else "image"
            path = str(file)
            with self.connection() as con:
                cached = con.execute("SELECT * FROM jobs WHERE path=?", (path,)).fetchone()
                if (cached and cached["bytes"] == size and cached["mtime_ns"] == mtime_ns
                        and cached["ctime_ns"] == ctime_ns):
                    con.execute("""UPDATE jobs SET source_id=?,last_seen_at=?,last_scan_token=?,
                                   file_available=1,media_kind=?,extension=? WHERE id=?""",
                                (source_id, now(), scan_token, media_kind, extension, cached["id"]))
                    return "existing"
                if cached and cached["status"] == "uploading":
                    return "active"
            digest = self._digest(file)
            after = file.stat()
            if (before.st_size != after.st_size or before.st_mtime_ns != after.st_mtime_ns
                    or before.st_ctime_ns != after.st_ctime_ns):
                return "unstable"
        except OSError:
            return "unavailable"
        with self.connection() as con:
            previous = con.execute("SELECT * FROM jobs WHERE path=?", (path,)).fetchone()
            if previous and previous["bytes"] == size and previous["digest"] == digest:
                con.execute("""UPDATE jobs SET source_id=?,mtime_ns=?,ctime_ns=?,media_kind=?,extension=?,
                               last_seen_at=?,last_scan_token=?,file_available=1 WHERE id=?""",
                            (source_id, mtime_ns, ctime_ns, media_kind, extension,
                             now(), scan_token, previous["id"]))
                return "existing"
            accepted = con.execute("""SELECT id FROM jobs WHERE digest=? AND status='api_accepted'
                                      ORDER BY id LIMIT 1""", (digest,)).fetchone()
            state = "duplicate" if accepted else "pending_review"
            if previous:
                # Preserve the previous uploaded/verified version before replacing
                # the current path snapshot with the newly observed file content.
                con.execute("""INSERT INTO job_history
                    (job_id,path,name,source_id,bytes,digest,mtime_ns,ctime_ns,media_kind,extension,
                     status,media_key,duplicate_of,cloud_verified_at,cloud_verify_method,attempts,
                     updated_at,archived_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (previous["id"], previous["path"], previous["name"], previous["source_id"],
                     previous["bytes"], previous["digest"], previous["mtime_ns"], previous["ctime_ns"],
                     previous["media_kind"], previous["extension"], previous["status"],
                     previous["media_key"], previous["duplicate_of"], previous["cloud_verified_at"],
                     previous["cloud_verify_method"], previous["attempts"], previous["updated_at"], now()))
                con.execute("""UPDATE jobs SET source_id=?,name=?,bytes=?,digest=?,mtime_ns=?,ctime_ns=?,
                                media_kind=?,extension=?,last_seen_at=?,last_scan_token=?,file_available=1,
                                cloud_verified_at='',cloud_verify_method='',status=?,attempts=0,
                                retry_at=0,error=?,media_key='',duplicate_of=?,change_kind=?,completed_at='',
                                duration_seconds=0,updated_at=? WHERE id=?""",
                            (source_id, file.name, size, digest, mtime_ns, ctime_ns, media_kind, extension,
                             now(), scan_token, state,
                             "检测到文件内容变化，等待确认新版本" if state == "pending_review" else "",
                             accepted["id"] if accepted else None,
                             "changed" if state == "pending_review" else "duplicate",
                             now(), previous["id"]))
                return "changed" if state == "pending_review" else "duplicate"
            con.execute("""INSERT INTO jobs
                           (path,name,source_id,bytes,digest,mtime_ns,ctime_ns,media_kind,extension,
                            first_seen_at,last_seen_at,last_scan_token,file_available,status,duplicate_of,
                            change_kind,updated_at)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1,?,?,?,?)""",
                        (path, file.name, source_id, size, digest, mtime_ns, ctime_ns, media_kind,
                         extension, now(), now(), scan_token, state,
                         accepted["id"] if accepted else None,
                         "duplicate" if accepted else "new", now()))
            return "duplicate" if accepted else "new"

    def _rebuild_folder_index(self, source_id):
        """Persist per-directory historical counts without accessing source media."""
        with self.connection() as con:
            source = con.execute("SELECT path,kind FROM sources WHERE id=?",
                                 (source_id,)).fetchone()
            if not source:
                return
            root = Path(source["path"]) if source["kind"] == "directory" else Path(source["path"]).parent
            totals = {}
            entries = con.execute("""SELECT path,media_kind,bytes,status,cloud_verified_at,
                                    file_available FROM jobs WHERE source_id=?""", (source_id,))
            for entry in entries:
                parent = Path(entry["path"]).parent
                while contained(parent, root):
                    if str(parent) not in totals:
                        totals[str(parent)] = [0] * 8
                    a = totals[str(parent)]
                    a[0] += 1
                    a[1] += int(entry["media_kind"] == "image")
                    a[2] += int(entry["media_kind"] == "video")
                    a[3] += entry["bytes"]
                    a[4] += int(entry["status"] == "api_accepted")
                    a[5] += int(bool(entry["cloud_verified_at"]))
                    a[6] += int(entry["status"] in ("failed", "retrying"))
                    a[7] += int(not entry["file_available"])
                    if parent == root:
                        break
                    parent = parent.parent
            con.execute("DELETE FROM folder_index WHERE source_id=?", (source_id,))
            con.executemany("""INSERT INTO folder_index
                           (source_id,path,file_count,image_count,video_count,total_bytes,
                            accepted_count,verified_count,failed_count,missing_count,updated_at)
                            VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                            [(source_id, folder, *values, now()) for folder, values in totals.items()])

    def scan(self, source_id=None, source_ids=None):
        """Explicitly scan selected sources; discovered new/changed media needs approval."""
        self.scan_lock.acquire()
        self.scan_running = True
        self.last_scan_error = None
        report = {"new": 0, "changed": 0, "existing": 0, "duplicate": 0,
                  "unavailable": 0, "unstable": 0, "missing": 0, "scanned_entries": 0,
                  "source_ids": []}
        try:
            seen = 0
            mounted = {v["path"] for v in self._mounted_volumes()}
            selected = set(int(x) for x in (source_ids or []))
            if source_id is not None:
                selected.add(int(source_id))
            sources = [s for s in self.sources() if not s["archived"] and
                       (not selected or s["id"] in selected)]
            for source in sources:
                path = Path(source["path"])
                sid = source["id"]
                report["source_ids"].append(sid)
                self.scanning_sources.add(sid)
                remote_offline = (source["location_kind"] == "network" and
                                  source["mount_root"] not in mounted)
                if remote_offline or not path.exists():
                    self.last_scan_error = "部分来源暂不可用（网络共享或外置磁盘已断开），保留历史任务"
                    with self.connection() as con:
                        con.execute("""UPDATE sources SET availability='offline',last_checked_at=?
                                       WHERE id=?""", (now(), sid))
                        con.execute("UPDATE jobs SET file_available=0 WHERE source_id=?", (sid,))
                    report["unavailable"] += 1
                    self._rebuild_folder_index(sid)
                    self.scanning_sources.discard(sid)
                    continue
                token = secrets.token_hex(12)
                complete = True

                def record_error(_error):
                    nonlocal complete
                    complete = False

                def record_file(file):
                    result = self._add_job(sid, file, token)
                    report["scanned_entries"] += 1
                    if result in ("new", "changed", "existing", "duplicate", "unavailable", "unstable"):
                        report[result] += 1

                if source["kind"] == "file":
                    record_file(path)
                    seen += 1
                else:
                    for root, dirs, files in os.walk(path, followlinks=False, onerror=record_error):
                        dirs[:] = [d for d in dirs if not d.startswith(".")
                                   and not (Path(root) / d).is_symlink()
                                   and not d.endswith((".app", ".photoslibrary"))]
                        for name in files:
                            if name.startswith("."):
                                continue
                            file = Path(root) / name
                            if file.suffix.lstrip(".").lower() in MEDIA:
                                record_file(file)
                            seen += 1
                            if seen >= MAX_SCAN_FILES:
                                complete = False
                                self.last_scan_error = f"扫描上限 {MAX_SCAN_FILES} 项，请缩小监控范围"
                                break
                        if seen >= MAX_SCAN_FILES:
                            break
                if source["location_kind"] == "network" and source["mount_root"] not in {
                        v["path"] for v in self._mounted_volumes()}:
                    complete = False
                with self.connection() as con:
                    con.execute("""UPDATE sources SET availability=?,last_checked_at=? WHERE id=?""",
                                ("online" if complete else "interrupted", now(), sid))
                    if complete:
                        con.execute("""UPDATE jobs SET file_available=0 WHERE source_id=?
                                       AND last_scan_token!=? AND status!='uploading'""", (sid, token))
                if not complete and not self.last_scan_error:
                    self.last_scan_error = "来源扫描中断，已保留此前索引记录"
                self._rebuild_folder_index(sid)
                self.scanning_sources.discard(sid)
                if seen >= MAX_SCAN_FILES:
                    break
            with self.connection() as con:
                for sid in report["source_ids"]:
                    pending = con.execute("""SELECT COUNT(*) n,COALESCE(SUM(bytes),0) b
                                             FROM jobs WHERE source_id=? AND status='pending_review'""",
                                          (sid,)).fetchone()
                    missing = con.execute("""SELECT COUNT(*) n FROM jobs
                                             WHERE source_id=? AND file_available=0""",
                                          (sid,)).fetchone()
                    report.setdefault("pending_count", 0)
                    report.setdefault("pending_bytes", 0)
                    report["pending_count"] += pending["n"]
                    report["pending_bytes"] += pending["b"]
                    report["missing"] += missing["n"]
            self.last_scan = now()
            report["finished_at"] = self.last_scan
            report["error"] = self.last_scan_error
            self.last_scan_report = report
            return report
        except Exception as exc:
            self.last_scan_error = "扫描错误：" + type(exc).__name__
            report["error"] = self.last_scan_error
            self.last_scan_report = report
            return report
        finally:
            self.scanning_sources.clear()
            self.scan_running = False
            self.scan_lock.release()

    def request_scan(self, source_id=None):
        with self.scan_request_lock:
            if self.stop_event.is_set():
                return
            if source_id is None:
                self.scan_pending = True
                self.scan_pending_source_ids.clear()
            elif not self.scan_pending:
                self.scan_pending_source_ids.add(int(source_id))
            if self.scan_thread_running:
                return
            self.scan_thread_running = True
            self.scan_thread = threading.Thread(target=self._scan_runner, daemon=True,
                                                name="gu-scan")
            self.scan_thread.start()

    def _scan_runner(self):
        while not self.stop_event.is_set():
            with self.scan_request_lock:
                if not self.scan_pending and not self.scan_pending_source_ids:
                    self.scan_thread_running = False
                    return
                if self.scan_pending:
                    source_ids = None
                    self.scan_pending = False
                    self.scan_pending_source_ids.clear()
                else:
                    source_ids = sorted(self.scan_pending_source_ids)
                    self.scan_pending_source_ids.clear()
            self.scan(source_ids=source_ids)
        with self.scan_request_lock:
            self.scan_thread_running = False

    def set_monitor(self, enabled):
        # Compatibility switch only; directory scanning is always explicit.
        self.monitor_enabled = bool(enabled)
        self.wake_event.set()

    def set_auto_sync(self, enabled):
        """Global start/stop; only explicitly approved sources may upload."""
        enabled = bool(enabled)
        if enabled:
            self._ensure_upload_ready()
        with self.connection() as con:
            con.execute("""INSERT INTO settings(key,value) VALUES('auto_sync',?)
                           ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                        ("1" if enabled else "0",))
        self.auto_sync_requested = enabled
        self.monitor_enabled = enabled
        self.upload_enabled = enabled
        # A stop prevents the NEXT file; an in-flight file may finish safely.
        self.wake_event.set()

    def set_source_upload(self, source_id, enabled):
        """Explicit, persistent upload permission for one source only."""
        with self.connection() as con:
            source = con.execute("""SELECT id,enabled,archived,ui_visibility,
                                   album_confirmed,album_name,album_key
                                   FROM sources WHERE id=?""", (int(source_id),)).fetchone()
            if not source:
                raise UserError("来源不存在")
            if enabled:
                if not source["enabled"] or source["archived"] or source["ui_visibility"] != "visible":
                    raise UserError("请先恢复并显示来源，再允许上传")
                if not source["album_confirmed"] or not source["album_name"]:
                    raise UserError("请先保存并确认相册名称，然后选择画质")
                prior = con.execute("""SELECT 1 FROM jobs WHERE source_id=?
                        AND status='api_accepted' LIMIT 1""", (int(source_id),)).fetchone()
                if prior and not source["album_key"]:
                    raise UserError("已有上传记录但云端相册 ID 未绑定，禁止创建重复相册")
            con.execute("UPDATE sources SET upload_ready=? WHERE id=?",
                        (int(bool(enabled)), int(source_id)))
            self._event(con, int(source_id), "upload_approved" if enabled else "upload_paused",
                        "用户明确允许上传" if enabled else "用户暂停来源上传；保留队列")
        self.wake_event.set()
        return self.sources()

    def confirm_scan(self, source_id, job_ids):
        """Explicitly approve only the selected scan candidates for normal queueing."""
        if not isinstance(job_ids, list) or not job_ids or len(job_ids) > 500:
            raise UserError("请选择 1–500 个待确认文件")
        try:
            selected = sorted({int(value) for value in job_ids})
        except (TypeError, ValueError):
            raise UserError("扫描确认列表包含无效文件 ID")
        with self.connection() as con:
            source = con.execute("""SELECT id,enabled,upload_ready,archived,ui_visibility,album_confirmed,
                                    album_name,upload_quality FROM sources WHERE id=?""",
                                 (int(source_id),)).fetchone()
            if not source or source["archived"] or source["ui_visibility"] != "visible":
                raise UserError("请先恢复并显示此来源")
            if not source["album_confirmed"] or not source["album_name"]:
                raise UserError("请先保存并确认目标 Google Photos 相册")
            if source["upload_quality"] not in ("storage_saver", "original"):
                raise UserError("请先选择有效的上传画质")
            placeholders = ",".join("?" for _ in selected)
            rows = con.execute(
                f"""SELECT id,path,bytes,mtime_ns,ctime_ns FROM jobs
                    WHERE source_id=? AND status='pending_review' AND id IN ({placeholders})""",
                [int(source_id), *selected]).fetchall()
            if len(rows) != len(selected):
                raise UserError("部分文件已不在待确认列表，请刷新扫描结果后再试")
            stale = []
            for row in rows:
                try:
                    info = Path(row["path"]).stat()
                    if (not Path(row["path"]).is_file() or info.st_size != row["bytes"] or
                            info.st_mtime_ns != row["mtime_ns"] or info.st_ctime_ns != row["ctime_ns"]):
                        stale.append(row["id"])
                except OSError:
                    stale.append(row["id"])
            if stale:
                raise UserError("有文件在扫描后发生变化或已离线，请重新执行增量扫描")
            total_bytes = sum(row["bytes"] for row in rows)
            con.executemany("""UPDATE jobs SET status='queued',change_kind='',error='',
                               updated_at=? WHERE id=? AND status='pending_review'""",
                            [(now(), row["id"]) for row in rows])
            self._event(con, int(source_id), "scan_confirmed",
                        f"用户确认 {len(rows)} 个文件进入上传队列，共 {total_bytes} 字节")
        self.wake_event.set()
        return {"confirmed_count": len(rows), "confirmed_bytes": total_bytes,
                "job_ids": selected, "upload_enabled": self.upload_enabled,
                "source_upload_ready": bool(source["upload_ready"])}

    def _auth_ready(self):
        return (self.allow_upload and self.cli.is_file() and self.credentials.is_file()
                and self.credentials.stat().st_mode & 0o077 == 0)

    def set_upload(self, enabled):
        if enabled:
            self._ensure_upload_ready()
        self.upload_enabled = bool(enabled)
        self.wake_event.set()

    def _ensure_upload_ready(self):
        if not self._auth_ready():
            raise UserError("真实上传未开放：请先在 Mac 本机完成独立账号授权，并用 --allow-real-upload 启动")
        if self.engine == "owned":
            expected = ROOT / "engine/bin/gotohp-cli-owned-arm64"
            if self.cli.resolve() != expected.resolve():
                raise UserError("只允许使用本项目自行编译的上传引擎")
            ok, reason = verify_owned_engine(ROOT)
            if not ok:
                raise UserError("本地上传引擎验证失败：" + reason)
        else:
            if self.cli.resolve() != (ROOT / "gotohp-cli-macos-universal").resolve():
                raise UserError("仅允许使用已确认的发行版上传引擎路径")
            if self._digest(self.cli) != PINNED_MAC_CLI_SHA256:
                raise UserError("发行版上传引擎 SHA-256 校验失败，拒绝上传")

    def retry(self, job_id):
        with self.connection() as con:
            row = con.execute("SELECT source_id,status FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not row or row["status"] not in ("failed", "retrying", "interrupted"):
                raise UserError("只有失败、重试或中断待核对的任务可重新入队")
            active = con.execute("SELECT enabled FROM sources WHERE id=?", (row["source_id"],)).fetchone()
            if not active or not active["enabled"]:
                raise UserError("请先恢复此任务的来源目录")
            con.execute("""UPDATE jobs SET status='queued',attempts=0,retry_at=0,error='',
                           updated_at=? WHERE id=?""", (now(), job_id))
        self.wake_event.set()

    def _next_job(self, *, source_id=None, image_only=False, allow_unready=False,
                  allow_pending_review=False, job_id=None):
        args = [time.time()]
        condition = ""
        if source_id is not None:
            condition += " AND j.source_id=?"
            args.append(int(source_id))
        if job_id is not None:
            condition += " AND j.id=?"
            args.append(int(job_id))
        if image_only:
            condition += " AND j.media_kind='image'"
        if not allow_unready:
            condition += " AND s.upload_ready=1"
        ordering = "j.bytes ASC,j.id ASC" if image_only else "j.id ASC"
        with self.connection() as con:
            return con.execute("""SELECT j.* FROM jobs j
                 JOIN sources s ON s.id=j.source_id AND s.enabled=1
                 AND s.archived=0 AND s.availability='online'
                 AND s.album_confirmed=1 AND s.album_name!=''
                 AND (s.album_key!='' OR NOT EXISTS (
                      SELECT 1 FROM jobs old WHERE old.source_id=s.id
                      AND old.status='api_accepted'))
                 WHERE (j.status='queued' OR (j.status='retrying' AND j.retry_at<=?)""" +
                 (" OR j.status='pending_review'" if allow_pending_review else "") + """)
                   AND j.file_available=1 """ + condition +
                 " ORDER BY " + ordering + " LIMIT 1", args).fetchone()

    def _begin_progress(self, job):
        with self.progress_lock:
            self.live_progress = {
                "job_id": int(job["id"]), "source_id": int(job["source_id"]),
                "file_name": job["name"], "status": "starting",
                "bytes_uploaded": 0, "bytes_total": int(job["bytes"]),
                "attempt": 0, "started_at": now(),
                "started_monotonic": time.monotonic(),
                "last_sample_at": None, "last_sample_bytes": 0,
                "samples": deque(maxlen=12), "speed_bps": 0.0,
            }

    def _consume_cli_progress(self, job_id, line_or_event):
        if isinstance(line_or_event, str):
            try:
                event = json.loads(line_or_event)
            except (ValueError, TypeError):
                return
        elif isinstance(line_or_event, dict):
            event = line_or_event
        else:
            return
        if event.get("event") != "thread_status":
            return
        with self.progress_lock:
            current = self.live_progress
            if not current or current["job_id"] != int(job_id):
                return
            current["status"] = str(event.get("status") or current["status"])[:32]
            current["file_name"] = str(event.get("file_name") or current["file_name"])[:255]
            current["attempt"] = max(0, int(event.get("attempt") or 0))
            uploaded = max(0, int(event.get("bytes_uploaded") or 0))
            total = max(0, int(event.get("bytes_total") or current["bytes_total"]))
            current["bytes_uploaded"] = min(uploaded, total) if total else uploaded
            current["bytes_total"] = total
            if current["status"] != "uploading" or total <= 0:
                return
            sampled_at = time.monotonic()
            if current["attempt"] != current.get("sample_attempt"):
                current["samples"].clear()
                current["last_sample_at"] = None
                current["sample_attempt"] = current["attempt"]
            previous_at = current["last_sample_at"]
            previous_bytes = current["last_sample_bytes"]
            if previous_at is None:
                current["samples"].append((sampled_at, uploaded))
            elif sampled_at > previous_at and uploaded >= previous_bytes:
                current["samples"].append((sampled_at, uploaded))
            current["last_sample_at"] = sampled_at
            current["last_sample_bytes"] = uploaded
            samples = current["samples"]
            if len(samples) >= 2:
                elapsed = samples[-1][0] - samples[0][0]
                if elapsed > 0:
                    current["speed_bps"] = max(0.0, (samples[-1][1] - samples[0][1]) / elapsed)

    def _finish_progress(self, job_id):
        with self.progress_lock:
            if self.live_progress and self.live_progress["job_id"] == int(job_id):
                self.live_progress = None

    def progress_snapshot(self):
        with self.progress_lock:
            current = dict(self.live_progress) if self.live_progress else None
            if current:
                current["samples"] = list(current.get("samples", []))
        with self.connection() as con:
            counts = {row["status"]: row["n"] for row in con.execute(
                "SELECT status,COUNT(*) n FROM jobs GROUP BY status")}
            totals = con.execute("""SELECT
                COALESCE(SUM(CASE WHEN status IN ('api_accepted','duplicate') THEN 1 ELSE 0 END),0) done,
                COALESCE(SUM(CASE WHEN status IN ('api_accepted','duplicate','pending_review','queued','retrying','uploading','failed','paused','interrupted') THEN 1 ELSE 0 END),0) total,
                COALESCE(SUM(CASE WHEN status IN ('api_accepted','duplicate') THEN bytes ELSE 0 END),0) done_bytes,
                COALESCE(SUM(CASE WHEN status IN ('api_accepted','duplicate','pending_review','queued','retrying','uploading','failed','paused','interrupted') THEN bytes ELSE 0 END),0) total_bytes
                FROM jobs""").fetchone()
            durations = [float(row["duration_seconds"]) for row in con.execute(
                """SELECT duration_seconds FROM jobs WHERE status='api_accepted'
                   AND duration_seconds>0 ORDER BY completed_at DESC,id DESC LIMIT 20""")]
            last = con.execute("""SELECT name,bytes,COALESCE(NULLIF(completed_at,''),updated_at) completed_at
                                  FROM jobs WHERE status='api_accepted'
                                  ORDER BY COALESCE(NULLIF(completed_at,''),updated_at) DESC,id DESC LIMIT 1""").fetchone()
        average = sum(durations) / len(durations) if durations else None
        current_out = None
        current_eta = None
        if current:
            elapsed = max(0.0, time.monotonic() - current["started_monotonic"])
            speed = max(0.0, float(current.get("speed_bps") or 0))
            total = int(current.get("bytes_total") or 0)
            uploaded = int(current.get("bytes_uploaded") or 0)
            percent = round(min(100.0, uploaded * 100.0 / total)) if total else None
            if current.get("status") == "uploading" and speed > 0 and total >= uploaded:
                current_eta = (total - uploaded) / speed
            current_out = {
                "job_id": current["job_id"], "source_id": current["source_id"],
                "file_name": current["file_name"], "status": current["status"],
                "bytes_uploaded": uploaded, "bytes_total": total, "percent": percent,
                "speed_bps": speed, "elapsed_seconds": elapsed,
                "eta_seconds": current_eta, "attempt": current["attempt"],
                "started_at": current["started_at"],
            }
        uploadable_remaining = int(counts.get("queued", 0) + counts.get("retrying", 0))
        pending_review = int(counts.get("pending_review", 0))
        done = int(totals["done"] or 0)
        total = int(totals["total"] or 0)
        data_total = int(totals["total_bytes"] or 0)
        data_done = int(totals["done_bytes"] or 0)
        queue_eta = None
        # A queue ETA is deliberately withheld until there are at least three
        # completed samples; a single file is too noisy to extrapolate from.
        if average is not None and len(durations) >= 3 and (uploadable_remaining or current):
            queue_eta = average * uploadable_remaining
            if current:
                queue_eta += current_eta if current_eta is not None else max(0.0, average - current_out["elapsed_seconds"])
        return {
            "current": current_out,
            "last_completed": ({"file_name": last["name"], "bytes": last["bytes"],
                                "completed_at": last["completed_at"]} if last else None),
            "queue": {
                "done": done, "total": total, "remaining": max(0, total - done),
                "uploadable_remaining": uploadable_remaining,
                "pending_review": pending_review,
                "percent": round(done * 100 / total) if total else 0,
                "data_done_bytes": data_done, "data_total_bytes": data_total,
                "data_percent": round(data_done * 100 / data_total) if data_total else 0,
                "average_file_seconds": average, "average_sample_count": len(durations),
                "eta_seconds": queue_eta,
            },
        }

    def _run_upload(self, job, *, quality_override=None):
        """Only called when explicit credentials, env gate and UI enable all hold."""
        path = Path(job["path"])
        if not self._eligible(path):
            return False, "", "源文件消失或无效", ""
        if self._digest(path) != job["digest"]:
            return False, "", "源文件内容变化，请重新扫描", ""
        with self.connection() as con:
            source = con.execute("""SELECT album_name,album_key,album_confirmed,enabled,archived,upload_quality
                                    FROM sources WHERE id=?""", (job["source_id"],)).fetchone()
        if not source or not source["album_confirmed"] or not source["album_name"]:
            return False, "", "来源相册尚未确认，禁止上传", ""
        if not source["enabled"] or source["archived"]:
            return False, "", "来源未启用，禁止上传", ""
        if source["upload_quality"] not in ("storage_saver", "original"):
            return False, "", "未知上传画质，拒绝上传", ""
        if quality_override is not None and quality_override not in ("storage_saver", "original"):
            return False, "", "无效的单张测试画质", ""
        effective_quality = quality_override or source["upload_quality"]
        if not source["album_key"]:
            with self.connection() as con:
                prior = con.execute("""SELECT 1 FROM jobs WHERE source_id=?
                        AND status='api_accepted' LIMIT 1""", (job["source_id"],)).fetchone()
            if prior:
                return False, "", "旧相册 ID 未绑定，请先确认目标相册后再继续", ""
        timeout = min(21600, max(600, job["bytes"] // 51200))
        cmd = [str(self.cli), "--config", str(self.credentials), "upload",
               "--no-tui", "--json-progress"]
        if effective_quality == "storage_saver":
            cmd.append("--saver")
        cmd.extend(["--album", source["album_key"] or source["album_name"], str(path)])
        process = None
        stdout_parts = []
        reader_errors = []

        def drain_stdout():
            try:
                stdout_parts.append(process.stdout.read())
            except Exception as exc:
                reader_errors.append(type(exc).__name__)

        def drain_progress():
            try:
                for line in process.stderr:
                    # JSONL records are newline-delimited; pass a normalized
                    # single record to the parser/telemetry hook.
                    self._consume_cli_progress(job["id"], line.rstrip("\r\n"))
            except Exception as exc:
                reader_errors.append(type(exc).__name__)

        try:
            process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       text=True, bufsize=1)
            stdout_thread = threading.Thread(target=drain_stdout, daemon=True)
            progress_thread = threading.Thread(target=drain_progress, daemon=True)
            stdout_thread.start()
            progress_thread.start()
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                stdout_thread.join(timeout=5)
                progress_thread.join(timeout=5)
                return False, "", "上传进程超时，已停止当前文件", ""
            stdout_thread.join(timeout=10)
            progress_thread.join(timeout=10)
        except OSError as exc:
            return False, "", "上传进程异常：" + type(exc).__name__, ""
        finally:
            if process is not None:
                self._finish_progress(job["id"])
        if process.returncode != 0:
            return False, "", f"上传进程退出码 {process.returncode}（详情请在本机 CLI 排查）", ""
        # stdout retains gotohp's final JSON summary; progress JSONL is isolated
        # on stderr and never exposes local absolute paths or credentials.
        output = "".join(stdout_parts)
        if re.search(r'"(?:error|message)"\s*:\s*"(?!")', output):
            return False, "", "API 返回错误", ""
        key = re.search(r'"mediaKey"\s*:\s*"([^"]{1,500})"', output)
        if not key:
            return False, "", "缺少可核对的 mediaKey，未登记为成功", ""
        album = re.search(r'"albumKeys"\s*:\s*\[\s*"([^"]{1,550})"', output)
        album_key = album.group(1) if album else ""
        if album_key and not re.fullmatch(r"AF1Qip[A-Za-z0-9_-]{8,500}", album_key):
            album_key = ""
        # If the CLI succeeded but omitted albumKeys, retain the accepted
        # mediaKey. The next job is blocked until an album ID is bound.
        return True, key.group(1), "", album_key

    def run_one(self, *, source_id=None, image_only=False, manual=False,
                job_id=None, quality_override=None):
        if not ((manual or self.upload_enabled) and self._auth_ready()):
            return False
        # Refuse a replaced executable and stop the bulk worker safely.
        try:
            self._ensure_upload_ready()
        except UserError:
            self.upload_enabled = False
            return False
        job = self._next_job(source_id=source_id, image_only=image_only,
                             allow_unready=manual, allow_pending_review=manual, job_id=job_id)
        if job is None:
            return False
        with self.connection() as con:
            source = con.execute("SELECT location_kind,mount_root FROM sources WHERE id=?",
                                 (job["source_id"],)).fetchone()
        if source and source["location_kind"] == "network" and source["mount_root"] not in {
                v["path"] for v in self._mounted_volumes()}:
            with self.connection() as con:
                con.execute("""UPDATE sources SET availability='offline',last_checked_at=?
                               WHERE id=?""", (now(), job["source_id"]))
                con.execute("UPDATE jobs SET file_available=0 WHERE source_id=?", (job["source_id"],))
            self._rebuild_folder_index(job["source_id"])
            return False
        is_duplicate = False
        with self.connection() as con:
            dupe = con.execute("""SELECT id FROM jobs WHERE digest=? AND status='api_accepted'
                                  AND id!=? LIMIT 1""", (job["digest"], job["id"])).fetchone()
            if dupe:
                con.execute("UPDATE jobs SET status='duplicate',duplicate_of=?,updated_at=? WHERE id=?",
                            (dupe["id"], now(), job["id"]))
                is_duplicate = True
            else:
                con.execute("UPDATE jobs SET status='uploading',updated_at=? WHERE id=?", (now(), job["id"]))
        if is_duplicate:
            self._rebuild_folder_index(job["source_id"])
            return True
        started_monotonic = time.monotonic()
        self._begin_progress(job)
        outcome = (self._run_upload(job, quality_override=quality_override)
                   if quality_override is not None else self._run_upload(job))
        duration_seconds = max(0.0, time.monotonic() - started_monotonic)
        self._finish_progress(job["id"])
        ok, media_key, error = outcome[:3]
        album_key = outcome[3] if len(outcome) > 3 else ""
        with self.connection() as con:
            if ok:
                if album_key:
                    con.execute("""UPDATE sources SET album_key=?
                                   WHERE id=? AND album_key=''""",
                                (album_key, job["source_id"]))
                completed_at = now()
                con.execute("""UPDATE jobs SET status='api_accepted',media_key=?,error='',
                               completed_at=?,duration_seconds=?,updated_at=? WHERE id=?""",
                            (media_key, completed_at, duration_seconds, completed_at, job["id"]))
                con.execute("""UPDATE jobs SET status='duplicate',duplicate_of=?,updated_at=?
                               WHERE digest=? AND status IN ('queued','retrying')
                               AND id!=?""", (job["id"], now(), job["digest"], job["id"]))
            else:
                attempts = job["attempts"] + 1
                status = "failed" if attempts >= 3 else "retrying"
                retry_at = time.time() + min(3600, 30 * 2 ** attempts)
                con.execute("""UPDATE jobs SET status=?,attempts=?,retry_at=?,error=?,updated_at=?
                               WHERE id=?""", (status, attempts, retry_at, error, now(), job["id"]))
        self._rebuild_folder_index(job["source_id"])
        return True

    def preview_test_image(self, source_id):
        """Read-only preflight: prefer the clicked source, then other confirmed sources.

        Never borrow a different source's photo for the clicked source's album.
        Its album remains that of its original registered source; one-shot
        quality follows the clicked source and does not mutate either setting.
        """
        with self.connection() as con:
            selected = con.execute("""SELECT id,album_name,album_confirmed,upload_quality
                FROM sources WHERE id=? AND enabled=1 AND archived=0""", (int(source_id),)).fetchone()
        if not selected:
            raise UserError("来源不存在或已经暂停")
        if not selected["album_confirmed"]:
            raise UserError("请先确认相册名称，再进行单张测试")
        candidate = self._next_job(source_id=source_id,image_only=True,allow_unready=True,
                                   allow_pending_review=True)
        if candidate is None:
            candidate = self._next_job(image_only=True,allow_unready=True,
                                       allow_pending_review=True)
        if candidate is None:
            raise UserError("已确认的来源中没有待上传照片；请检查其他来源是否已扫描并确认相册")
        with self.connection() as con:
            owner = con.execute("""SELECT id,album_name FROM sources WHERE id=?""",
                                (candidate["source_id"],)).fetchone()
        if not owner:
            raise UserError("单张测试候选的来源已失效")
        return {"id":candidate["id"], "source_id":owner["id"],
                "name":candidate["name"], "bytes":candidate["bytes"],
                "album":owner["album_name"],
                "quality":selected["upload_quality"],
                "fallback":owner["id"] != selected["id"]}

    def test_one_image(self, source_id, expected_job_id=None):
        """Explicit one-photo upload; the global bulk-upload switch remains OFF."""
        if self.upload_enabled:
            raise UserError("请先关闭批量上传开关，再测试单张图片")
        self._ensure_upload_ready()
        candidate = self.preview_test_image(source_id)
        if expected_job_id is not None and candidate["id"] != int(expected_job_id):
            raise UserError("测试照片已变化，请重新预览后确认，只允许本次选择的单张照片")
        # Single synchronous attempt only; never launches a 217-item batch.
        if not self.run_one(source_id=candidate["source_id"], image_only=True,
                            manual=True, job_id=candidate["id"],
                            quality_override=candidate["quality"]):
            raise UserError("测试照片尚未进入上传过程，请重新检查来源及队列状态")
        with self.connection() as con:
            done = con.execute("""SELECT id,status,error,name FROM jobs WHERE id=?""",
                               (candidate["id"],)).fetchone()
        return {"id": done["id"], "status": done["status"],
                "name": done["name"], "error": done["error"],
                "album": candidate["album"], "source_id":candidate["source_id"],
                "quality":candidate["quality"], "fallback":candidate["fallback"]}

    def _worker_loop(self):
        while not self.stop_event.is_set():
            if self.upload_enabled and self._auth_ready():
                if self.run_one():
                    continue
            self.wake_event.wait(timeout=2)
            self.wake_event.clear()

    def close(self):
        self.stop_event.set()
        self.wake_event.set()
        with self.scan_request_lock:
            self.scan_pending = False
            self.scan_pending_source_ids.clear()
        if self.thread is not None:
            self.thread.join(timeout=3)
        if self.scan_thread is not None and self.scan_thread.is_alive():
            self.scan_thread.join(timeout=10)


def make_handler(store):
    csrf = secrets.token_urlsafe(32)

    class Handler(BaseHTTPRequestHandler):
        server_version = "GoogleUnlimited-Local/1.0"

        def _allowed_host(self):
            host = self.headers.get("Host", "").split(":")[0].lower()
            return host in ("127.0.0.1", "localhost")

        def _send(self, code, payload, *, mime="application/json; charset=utf-8"):
            data = (json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    if mime.startswith("application/json") else payload)
            self.send_response(code)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; script-src 'self'; style-src 'self';"
                             " connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(data)

        def _json(self, code, value):
            self._send(code, value)

        def do_GET(self):
            if not self._allowed_host():
                return self._json(403, {"error": "invalid host"})
            uri = urlsplit(self.path)
            if uri.path in ("/", "/index.html", "/app.js", "/style.css",
                            "/review.html", "/review.js", "/review.css"):
                name = "index.html" if uri.path == "/" else uri.path.lstrip("/")
                types = {".html": "text/html; charset=utf-8",
                         ".js": "application/javascript; charset=utf-8",
                         ".css": "text/css; charset=utf-8"}
                file = STATIC / name
                if not file.is_file():
                    return self._json(404, {"error": "not found"})
                return self._send(200, file.read_bytes(), mime=types[file.suffix])
            if uri.path == "/api/status":
                q = parse_qs(uri.query)
                show_all = q.get("include_hidden", ["0"])[0] == "1"
                return self._json(200, {**store.status(include_hidden=show_all), "csrf": csrf})
            if uri.path == "/api/progress":
                return self._json(200, store.progress_snapshot())
            if uri.path == "/api/source/test-candidate":
                try:
                    q=parse_qs(uri.query)
                    return self._json(200, {"candidate":store.preview_test_image(int(q["source_id"][0]))})
                except (UserError,ValueError,KeyError,IndexError) as exc:
                    return self._json(400, {"error":str(exc)})
            if uri.path == "/api/duplicate-review/thumbnail":
                try:
                    job_id=int(parse_qs(uri.query)["job_id"][0])
                    return self._send(200,store.duplicate_review_thumbnail(job_id),
                                      mime="image/jpeg")
                except (UserError,ValueError,TypeError,KeyError,IndexError):
                    return self._json(404,{"error":"照片不可预览"})
            if uri.path in ("/api/duplicate-review/groups",
                            "/api/duplicate-review/members"):
                try:
                    q=parse_qs(uri.query)
                    limit=int(q.get("limit",[30])[0])
                    offset=int(q.get("offset",[0])[0])
                    result=(store.duplicate_review_groups(limit,offset)
                        if uri.path.endswith("/groups") else
                        store.duplicate_review_members(q.get("digest",[""])[0],limit,offset))
                    return self._json(200,result)
                except (UserError,ValueError,TypeError,OverflowError):
                    return self._json(400,{"error":"无效的重复分组查询"})
            if uri.path == "/api/jobs":
                try:
                    q = parse_qs(uri.query)
                    source_id = int(q["source_id"][0]) if "source_id" in q else None
                    kind = q.get("kind", [None])[0]
                    status = q.get("status", [None])[0]
                    limit = min(500, max(1, int(q.get("limit", [120])[0])))
                    offset = min(1000000, max(0, int(q.get("offset", [0])[0])))
                    show_all = q.get("include_hidden", ["0"])[0] == "1"
                    return self._json(200, {"jobs": store.jobs(
                        limit=limit,offset=offset,source_id=source_id,kind=kind,status=status,
                        include_hidden=show_all),
                        "total": store.jobs_total(source_id=source_id,kind=kind,status=status,
                                                   include_hidden=show_all),
                        "limit": limit,"offset": offset})
                except (ValueError, TypeError):
                    return self._json(400, {"error": "无效的查询参数"})
            if uri.path == "/api/folders":
                try:
                    q = parse_qs(uri.query)
                    source_id = int(q["source_id"][0])
                    if q.get("include_hidden", ["0"])[0] != "1" and not any(
                            s["id"] == source_id for s in store.sources(include_hidden=False)):
                        return self._json(404, {"error": "此来源已隐藏，请先显示隐藏记录"})
                    return self._json(200, {"folders": store.folders(source_id)})
                except (ValueError, KeyError, IndexError):
                    return self._json(400, {"error": "缺少有效的来源 ID"})
            if uri.path == "/api/volumes":
                return self._json(200, store.volumes())
            if uri.path == "/api/source/events":
                try:
                    source_id = int(parse_qs(uri.query)["source_id"][0])
                    return self._json(200, {"events": store.source_events(source_id)})
                except (KeyError, IndexError, ValueError):
                    return self._json(400, {"error": "请输入来源 ID"})
            if uri.path == "/api/browse":
                try:
                    path = parse_qs(uri.query).get("path", [None])[0]
                    return self._json(200, store.browse(path))
                except UserError as exc:
                    return self._json(400, {"error": str(exc)})
            return self._json(404, {"error": "not found"})

        def do_POST(self):
            if not self._allowed_host():
                return self._json(403, {"error": "invalid host"})
            origin = self.headers.get("Origin")
            if origin and origin != f"http://{self.headers.get('Host')}":
                return self._json(403, {"error": "origin mismatch"})
            if not secrets.compare_digest(self.headers.get("X-GU-CSRF", ""), csrf):
                return self._json(403, {"error": "CSRF token required"})
            try:
                n = int(self.headers.get("Content-Length", "0"))
                if n <= 0 or n > MAX_REQUEST_BYTES:
                    return self._json(413, {"error": "invalid request length"})
                payload = json.loads(self.rfile.read(n))
                if not isinstance(payload, dict):
                    raise UserError("请求格式无效")
                uri = urlsplit(self.path).path
                if uri == "/api/sources":
                    result = {"sources": store.add_source(payload.get("path"), payload.get("kind"))}
                elif uri == "/api/source/toggle":
                    store._set_source(int(payload["id"]), enabled=payload.get("enabled") is True)
                    result = {"sources": store.sources()}
                elif uri == "/api/source/remove":
                    store._set_source(int(payload["id"]), remove=True)
                    result = {"sources": store.sources()}
                elif uri == "/api/source/display":
                    result = {"sources": store.set_display(
                        int(payload["id"]), payload.get("mode"))}
                elif uri == "/api/source/album":
                    result = {"sources": store.set_album(
                        int(payload["id"]), payload.get("album_name"))}
                elif uri == "/api/source/album/bind":
                    result = {"sources": store.bind_album(
                        int(payload["id"]), payload.get("album_ref"))}
                elif uri == "/api/source/quality":
                    result = {"sources": store.set_upload_quality(
                        int(payload["id"]), payload.get("quality"))}
                elif uri == "/api/source/upload":
                    result = {"sources": store.set_source_upload(
                        int(payload["id"]), payload.get("enabled") is True)}
                elif uri == "/api/source/scan":
                    source_id = int(payload["id"])
                    if not any(s["id"] == source_id and not s["archived"]
                               for s in store.sources(include_hidden=False)):
                        raise UserError("请先恢复并显示此来源")
                    store.request_scan(source_id)
                    result = {"scan_queued": True, "source_id": source_id}
                elif uri == "/api/source/scan/confirm":
                    result = {"confirmation": store.confirm_scan(
                        int(payload["id"]), payload.get("job_ids"))}
                elif uri == "/api/source/test-upload":
                    result = {"test": store.test_one_image(int(payload["id"]),
                              expected_job_id=int(payload["candidate_id"])
                              if "candidate_id" in payload else None)}
                elif uri == "/api/source/restore":
                    result = {"sources": store.restore_source(int(payload["id"]))}
                elif uri == "/api/cloud/verify":
                    store.set_cloud_verified(int(payload["id"]), payload.get("verified") is True)
                    result = {"jobs": store.jobs()}
                elif uri == "/api/share/connect":
                    result = store.connect_share(payload.get("url"))
                elif uri == "/api/monitor":
                    store.set_monitor(payload.get("enabled") is True)
                    result = {"monitor_enabled": store.monitor_enabled}
                elif uri == "/api/sync":
                    store.set_auto_sync(payload.get("enabled") is True)
                    result = {"auto_sync_enabled": store.monitor_enabled and store.upload_enabled}
                elif uri == "/api/upload":
                    store.set_auto_sync(payload.get("enabled") is True)
                    result = {"upload_enabled": store.upload_enabled}
                elif uri == "/api/scan":
                    store.request_scan()
                    result = {"scan_queued": True}
                elif uri == "/api/retry":
                    store.retry(int(payload["id"]))
                    result = {"retry_queued": True}
                else:
                    return self._json(404, {"error": "not found"})
                return self._json(200, result)
            except (UserError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
                return self._json(400, {"error": str(exc)})
            except Exception as exc:
                print(f"WebUI error: {type(exc).__name__}", flush=True)
                return self._json(500, {"error": "内部错误，请查看本地日志"})

        def log_message(self, fmt, *args):
            # Never log full URL paths (they may contain personal filenames).
            if args and isinstance(args[0], str):
                print(f"WebUI HTTP {args[1] if len(args)>1 else ''}", flush=True)

    return Handler


def main():
    parser = argparse.ArgumentParser(description="GoogleUnlimited local-only dashboard")
    parser.add_argument("--port", type=int, default=8796)
    parser.add_argument("--state-dir", default=str(DEFAULT_STATE))
    parser.add_argument("--engine", choices=("release", "owned"), default="release",
                        help="Select verified release CLI or self-compiled local CLI")
    parser.add_argument("--allow-real-upload", action="store_true",
                        help="Enable manual upload switch after independent Google credentials setup")
    args = parser.parse_args()
    store = Store(args.state_dir, allow_upload=args.allow_real_upload,
                  engine=args.engine)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(store))
    print(f"GoogleUnlimited WebUI: http://127.0.0.1:{server.server_port}", flush=True)
    print("Upload initially OFF; monitoring initially OFF; independent state only.", flush=True)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        store.close()


if __name__ == "__main__":
    main()
