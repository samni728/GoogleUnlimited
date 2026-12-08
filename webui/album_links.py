"""Offline planning for one cloud media object in several Google Photos albums.

This module never calls Google, uploads media, modifies the NAS, or reads
credentials. A transport adapter MUST independently verify cloud operations.
"""
from __future__ import annotations
import re
import sqlite3
import time
from webui.album_mapping import MappingError

SHA256 = re.compile(r"^[0-9a-f]{64}$")


def initialize(connection: sqlite3.Connection) -> None:
    """Create separate additive tables; never modify the legacy job queue."""
    connection.executescript("""
    CREATE TABLE IF NOT EXISTS v2_album_buckets (
      source_id INTEGER NOT NULL,
      bucket TEXT NOT NULL,
      album_name TEXT NOT NULL,
      album_key TEXT NOT NULL DEFAULT '',
      PRIMARY KEY(source_id,bucket)
    );
    CREATE TABLE IF NOT EXISTS v2_content_media (
      digest TEXT PRIMARY KEY,
      size_bytes INTEGER NOT NULL,
      cloud_media_key TEXT NOT NULL DEFAULT '',
      cloud_verified_at REAL,
      CHECK(size_bytes>=0)
    );
    CREATE TABLE IF NOT EXISTS v2_album_intents (
      digest TEXT NOT NULL,
      source_id INTEGER NOT NULL,
      bucket TEXT NOT NULL,
      state TEXT NOT NULL DEFAULT 'planned',
      updated_at REAL NOT NULL,
      PRIMARY KEY(digest,source_id,bucket),
      FOREIGN KEY(digest) REFERENCES v2_content_media(digest)
    );
    """)


def register_bucket(connection, source_id: int, bucket: str, album_name: str,
                    album_key: str = "") -> None:
    if not isinstance(source_id, int) or source_id < 1 or not isinstance(bucket, str):
        raise MappingError("invalid bucket identity")
    if not isinstance(album_name, str) or not album_name.strip():
        raise MappingError("album name required")
    if not isinstance(album_key, str):
        raise MappingError("invalid album key")
    existing = connection.execute(
        "SELECT album_key FROM v2_album_buckets WHERE source_id=? AND bucket=?",
        (source_id, bucket)).fetchone()
    if existing and existing[0] and album_key and existing[0] != album_key:
        raise MappingError("already bound to different album; manual migration required")
    connection.execute("""
      INSERT INTO v2_album_buckets(source_id,bucket,album_name,album_key)
      VALUES(?,?,?,?)
      ON CONFLICT(source_id,bucket) DO UPDATE SET
       album_name=excluded.album_name,
       album_key=CASE WHEN v2_album_buckets.album_key!=''
                 THEN v2_album_buckets.album_key ELSE excluded.album_key END
       """, (source_id, bucket, album_name, album_key))


def record_content(connection, digest: str, size: int,
                   cloud_media_key: str = "", cloud_verified: bool = False) -> None:
    if not isinstance(digest, str) or not SHA256.fullmatch(digest):
        raise MappingError("invalid SHA-256")
    if not isinstance(size, int) or size < 0:
        raise MappingError("invalid content size")
    if cloud_verified and (not isinstance(cloud_media_key, str) or not cloud_media_key):
        raise MappingError("cloud verified requires media key")
    prev = connection.execute(
        "SELECT size_bytes,cloud_media_key,cloud_verified_at FROM v2_content_media WHERE digest=?",
        (digest,)).fetchone()
    if prev and prev[0] != size:
        raise MappingError("SHA-256 identity cannot change size")
    if prev and prev[1] and cloud_media_key and prev[1] != cloud_media_key:
        raise MappingError("cloud media ID conflict; manual verification required")
    key = (prev[1] if prev else "") or cloud_media_key
    # Explicit verification is never inferred merely from media_key or api_accepted.
    verified = (prev[2] if prev else None) or (time.time() if cloud_verified else None)
    connection.execute("""INSERT INTO v2_content_media VALUES(?,?,?,?)
      ON CONFLICT(digest) DO UPDATE SET cloud_media_key=excluded.cloud_media_key,
        cloud_verified_at=excluded.cloud_verified_at""",
                       (digest, size, key, verified))


def register_intent(connection, digest: str, source_id: int, bucket: str) -> None:
    if not isinstance(digest, str) or not SHA256.fullmatch(digest):
        raise MappingError("invalid SHA-256")
    has_content = connection.execute(
        "SELECT 1 FROM v2_content_media WHERE digest=?", (digest,)).fetchone()
    has_album = connection.execute(
        "SELECT 1 FROM v2_album_buckets WHERE source_id=? AND bucket=?",
        (source_id, bucket)).fetchone()
    if not has_content or not has_album:
        raise MappingError("unknown media or album bucket")
    connection.execute("""INSERT OR IGNORE INTO v2_album_intents
       (digest,source_id,bucket,state,updated_at) VALUES(?,?,?,'planned',?)""",
                       (digest, source_id, bucket, time.time()))


def preview(connection) -> dict:
    """Worklist only. No item is declared 'attached' without explicit evidence."""
    rows = connection.execute("""
      SELECT i.digest,i.source_id,i.bucket,i.state,c.size_bytes,
             c.cloud_media_key,c.cloud_verified_at,b.album_key,b.album_name
        FROM v2_album_intents i
        JOIN v2_content_media c ON c.digest=i.digest
        JOIN v2_album_buckets b ON b.source_id=i.source_id AND b.bucket=i.bucket
        ORDER BY i.digest,i.source_id,i.bucket
    """).fetchall()
    items = []
    counts = {"ready": 0, "needs_cloud_verification": 0, "needs_album_binding": 0, "linked": 0}
    for digest, sid, bucket, state, size, media_key, verified, album_key, name in rows:
        if state == "linked":
            category = "linked"
        elif not media_key or not verified:
            category = "needs_cloud_verification"
        elif not album_key:
            category = "needs_album_binding"
        else:
            category = "ready"
        counts[category] += 1
        items.append({"digest": digest, "source_id": sid, "bucket": bucket,
                      "album_name": name, "size_bytes": size, "status": category,
                      "existing_cloud_media": bool(media_key),
                      "cloud_verified": bool(verified),
                      "album_bound": bool(album_key),
                      "cloud_action_performed": False})
    unique_media = len({i["digest"] for i in items})
    return {"counts": counts, "intents": len(items), "unique_media": unique_media,
            "uploads_performed": 0, "cloud_action_performed": False,
            "items": items}


def confirm_linked(connection, digest: str, source_id: int, bucket: str,
                   *, externally_verified: bool = False) -> None:
    """Only an adapter that actually verified album membership may call this."""
    if not externally_verified:
        raise MappingError("external album-membership confirmation is required")
    row = connection.execute("""
      SELECT c.cloud_verified_at,b.album_key
        FROM v2_album_intents i JOIN v2_content_media c ON i.digest=c.digest
        JOIN v2_album_buckets b ON i.source_id=b.source_id AND i.bucket=b.bucket
        WHERE i.digest=? AND i.source_id=? AND i.bucket=?
    """, (digest, source_id, bucket)).fetchone()
    if not row or not all(row):
        raise MappingError("media and target album must be verified and bound")
    connection.execute("""
      UPDATE v2_album_intents SET state='linked',updated_at=?
       WHERE digest=? AND source_id=? AND bucket=?""",
                       (time.time(), digest, source_id, bucket))
