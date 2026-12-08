"""Bounded local-only image thumbnail for manual duplicate review.

A thumbnail is produced into a transient private file using macOS sips.
Original photos are never modified and no network/cloud API is accessed.
"""
from __future__ import annotations

from pathlib import Path
import os
import subprocess
import tempfile

IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".heic", ".heif", ".tif", ".tiff", ".webp", ".bmp"})
MAX_INPUT_BYTES = 100 * 1024 * 1024
MAX_OUTPUT_BYTES = 2 * 1024 * 1024


class PreviewUnavailable(ValueError):
    """Request was not an authorized, readable local photo."""


def create_thumbnail(media_path: str, source_root: str, *, source_kind: str = "directory") -> bytes:
    """Only create thumbnails of indexed, source-confined images; caller verifies job eligibility."""
    if source_kind not in ("directory", "file"):
        raise PreviewUnavailable("invalid source kind")
    try:
        media = Path(media_path).resolve(strict=True)
        source = Path(source_root).resolve(strict=True)
        if source_kind == "file":
            if media != source:
                raise PreviewUnavailable("photo is outside source")
        elif media == source or not media.is_relative_to(source):
            raise PreviewUnavailable("photo is outside source")
        if media.suffix.lower() not in IMAGE_SUFFIXES or not media.is_file():
            raise PreviewUnavailable("not a supported local image")
        if not 0 < media.stat().st_size <= MAX_INPUT_BYTES:
            raise PreviewUnavailable("photo exceeds preview limit")
        with tempfile.TemporaryDirectory(prefix="gu-review-thumb-") as private_dir:
            os.chmod(private_dir, 0o700)
            output = Path(private_dir) / "preview.jpg"
            proc = subprocess.run(
                ["/usr/bin/sips", "-s", "format", "jpeg", "-Z", "480",
                 str(media), "--out", str(output)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=9, check=False)
            if proc.returncode or not output.is_file() or not 0 < output.stat().st_size <= MAX_OUTPUT_BYTES:
                raise PreviewUnavailable("thumbnail unavailable")
            raw = output.read_bytes()
            if not raw.startswith(b"\xff\xd8\xff"):
                raise PreviewUnavailable("invalid jpeg output")
            return raw
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        if isinstance(exc, PreviewUnavailable):
            raise
        raise PreviewUnavailable("preview unavailable") from exc
