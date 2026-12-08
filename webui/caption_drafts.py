"""Optional offline caption-draft ledger; independent from upload and Google APIs.

Callers must explicitly opt in and pass already-indexed (job_id, path) pairs.
This module does not scan, open or modify media files; connection belongs to
its caller and can point to a standalone SQLite DB rather than the upload DB.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

from webui.photo_captions import description_from_folder, CaptionPathError
from webui.caption_tags import folder_keywords, description_with_keywords


class DraftError(ValueError):
    """Invalid, stale or unauthorized local draft operation."""


def _positive(value, label):
    if type(value) is not int or value <= 0:
        raise DraftError(f"{label} must be a positive integer")
    return value


def initialize(db: sqlite3.Connection) -> None:
    """Create an isolated additive table; do not alter legacy sources/jobs."""
    db.execute("""
        CREATE TABLE IF NOT EXISTS local_caption_drafts (
            source_id INTEGER NOT NULL,
            job_id INTEGER NOT NULL,
            base_text TEXT NOT NULL,
            draft_text TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'draft'
                CHECK(status IN ('draft','approved')),
            keywords_json TEXT NOT NULL DEFAULT '[]',
            updated_at TEXT NOT NULL,
            PRIMARY KEY(source_id,job_id)
        )
    """)


def prepare(db: sqlite3.Connection, source_id: int, source_path: str,
            indexed_media, *, source_kind: str = "directory") -> dict:
    """Refresh *unreviewed* drafts for an explicitly selected source.

    Validate all paths before any database write. Approved drafts are immutable
    under a later scan. The caller decides transaction/rollback boundaries.
    """
    _positive(source_id, "source_id")
    if source_kind not in ("directory", "file"):
        raise DraftError("invalid source kind")
    planned = []
    seen = set()
    for job_id, media_path in indexed_media:
        _positive(job_id, "job_id")
        if job_id in seen:
            raise DraftError("duplicate job_id")
        seen.add(job_id)
        try:
            base = description_from_folder(source_path, media_path,
                                           source_kind=source_kind)
        except (CaptionPathError, ValueError, OSError) as exc:
            raise DraftError("media path is outside the declared source") from exc
        planned.append((job_id, base))
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    inserted = refreshed = preserved = 0
    for job_id, base in planned:
        row = db.execute("""SELECT base_text,status FROM local_caption_drafts
                            WHERE source_id=? AND job_id=?""",
                         (source_id, job_id)).fetchone()
        if row is None:
            db.execute("""INSERT INTO local_caption_drafts
                         (source_id,job_id,base_text,draft_text,updated_at)
                         VALUES(?,?,?,?,?)""",
                       (source_id, job_id, base, base, stamp))
            inserted += 1
        elif row[1] == "approved":
            preserved += 1
        elif row[0] != base:
            db.execute("""UPDATE local_caption_drafts SET base_text=?,draft_text=?,
                          keywords_json='[]',updated_at=?
                          WHERE source_id=? AND job_id=? AND status='draft'""",
                       (base, base, stamp, source_id, job_id))
            refreshed += 1
    return {"source_id": source_id, "created": inserted,
            "refreshed": refreshed, "preserved_approved": preserved,
            "cloud_written": False}


def preview(db: sqlite3.Connection, source_id: int, *, limit: int = 50) -> dict:
    _positive(source_id, "source_id")
    if type(limit) is not int or not 1 <= limit <= 200:
        raise DraftError("limit must be between 1 and 200")
    rows = db.execute("""SELECT job_id,base_text,draft_text,status,keywords_json
                          FROM local_caption_drafts WHERE source_id=?
                          ORDER BY job_id LIMIT ?""", (source_id, limit)).fetchall()
    entries = []
    for job_id, base, draft, status, chosen in rows:
        entries.append({"job_id": job_id, "suggestion": base,
                        "draft": draft, "status": status,
                        "folder_keywords": folder_keywords(base, limit=8),
                        "selected_keywords": json.loads(chosen)})
    return {"source_id": source_id, "examples": entries,
            "cloud_written": False}


def approve(db: sqlite3.Connection, source_id: int, job_id: int,
            chosen_keywords: list[str], *, expected_draft: str) -> dict:
    """Persist explicit local review, refusing stale or invented keywords."""
    _positive(source_id, "source_id")
    _positive(job_id, "job_id")
    if (type(expected_draft) is not str or
        type(chosen_keywords) is not list or len(chosen_keywords) > 8 or
        any(type(x) is not str or not x or len(x) > 60 for x in chosen_keywords) or
        len(chosen_keywords) != len(set(chosen_keywords))):
        raise DraftError("invalid local review request")
    row = db.execute("""SELECT base_text,draft_text,status FROM local_caption_drafts
                        WHERE source_id=? AND job_id=?""",(source_id,job_id)).fetchone()
    if row is None or row[2] != "draft" or row[1] != expected_draft:
        raise DraftError("draft is missing, approved or stale; refresh preview")
    allowed = set(folder_keywords(row[0], limit=8))
    if any(word not in allowed for word in chosen_keywords):
        raise DraftError("keywords must come from the declared folder names")
    draft = description_with_keywords(row[0], chosen_keywords)
    db.execute("""UPDATE local_caption_drafts SET draft_text=?,status='approved',
                 keywords_json=?,updated_at=?
                 WHERE source_id=? AND job_id=? AND status='draft'""",
               (draft,json.dumps(chosen_keywords,ensure_ascii=False),
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
                source_id,job_id))
    return {"source_id": source_id, "job_id": job_id,
            "status": "approved", "draft": draft, "cloud_written": False}
