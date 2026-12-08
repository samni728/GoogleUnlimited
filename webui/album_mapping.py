"""One-level Google Photos album planning. Pure and read-only.

Photo scanning may recurse, but a source's immediate children are the deepest
album buckets. No cloud requests, credential reads or filesystem mutations.
"""
from __future__ import annotations
from collections import defaultdict
from pathlib import Path
import os
import re

MAX_NAME = 120


class MappingError(ValueError):
    """Unsafe source or conflicting album name."""


def _clean_name(name: str) -> str:
    if not isinstance(name, str):
        raise MappingError("album display name must be text")
    name = name.strip()
    if not name or len(name) > MAX_NAME or any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise MappingError("album display name must have 1-120 non-control characters")
    return name


def group_for(source_root: str | Path, media_path: str | Path) -> str:
    """Return '' for root photos, otherwise the first directory below source.

    Must never accept a path outside the registered source. The planning layer
    assumes input paths were collected by a no-follow-symlink scanner.
    """
    # Resolve real filesystem links before the containment decision. This also
    # rejects an in-tree symbolic link pointing to a directory outside source.
    root = Path(os.path.abspath(os.fspath(source_root))).resolve(strict=False)
    media = Path(os.path.abspath(os.fspath(media_path))).resolve(strict=False)
    try:
        parts = media.relative_to(root).parts
    except ValueError as exc:
        raise MappingError("media path is outside source root") from exc
    if len(parts) < 1:
        raise MappingError("source root is not a media file")
    if len(parts) == 1:
        return ""
    if parts[0] in (".", ".."):
        raise MappingError("invalid folder component")
    return parts[0]


def proposed_album(root_album: str, prefix: str, bucket: str,
                   alias: str | None = None) -> str:
    """A user-specified alias can add descriptive terms; it is not deeper grouping."""
    if not bucket:
        return _clean_name(root_album)
    if alias is not None:
        return _clean_name(alias)
    return _clean_name(_clean_name(prefix) + "｜" + _clean_name(bucket))


def plan(source_id: int, source_root: str | Path, media_paths,
         root_album: str, prefix: str, aliases=None, bindings=None) -> dict:
    """Return deterministic per-bucket plan and file assignments, no side effects.

    bindings: mapping of bucket -> known cloud album ID, '' denotes root.
    aliases: mapping of bucket -> explicit display name.
    """
    if not isinstance(source_id, int) or source_id < 1:
        raise MappingError("source_id must be positive integer")
    aliases = aliases or {}
    bindings = bindings or {}
    buckets = defaultdict(list)
    for path in media_paths:
        bucket = group_for(source_root, path)
        buckets[bucket].append(str(Path(os.path.abspath(os.fspath(path)))))
    names = {}
    output = []
    for bucket in sorted(buckets, key=lambda x: (x != "", x.casefold(), x)):
        name = proposed_album(root_album, prefix, bucket, aliases.get(bucket))
        if name in names and names[name] != bucket:
            raise MappingError("album display names collide; resolve with an alias")
        names[name] = bucket
        album_key = bindings.get(bucket, "")
        if not isinstance(album_key, str):
            raise MappingError("album id must be text")
        output.append({
            "source_id": source_id, "bucket": bucket,
            "album_name": name, "album_key": album_key,
            "action": "reuse_bound" if album_key else "review_create_or_bind",
            "file_count": len(buckets[bucket]),
            "files": sorted(buckets[bucket]),
        })
    return {
        "source_id": source_id, "source_root": str(Path(os.path.abspath(os.fspath(source_root)))),
        "scanned_files": sum(len(x) for x in buckets.values()),
        "album_count": len(output),
        "groups": output,
        "cloud_changes": False,
    }
