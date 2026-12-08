"""Source-relative hierarchical directory captions; local-only and non-destructive.

Never edit originals/EXIF or claim a Google Photos description has been synced.
"""
from pathlib import Path
import re

MAX_CAPTION = 1000
# Ignore purely technical directory layers, not user-named people or events.
TECHNICAL_FOLDERS = frozenset({
    "原图", "原始文件", "备份", "缩略图", "缩略图缓存", "临时", "临时文件",
    "backup", "backups", "original", "originals", "thumbnail", "thumbnails",
    "thumb", "thumbs", "temp", "tmp", "dcim", "misc",
})
CAMERA_FOLDER = re.compile(r"^\d{3}(?:MSDCF|CANON|APPLE|MEDIA)$", re.I)
COPY_ONLY_FOLDER = re.compile(
    r"^复件(?:\s*[（(]\d+[)）])?(?:\s*\d{4}[-.]\d{1,2}[-.]\d{1,2})?$")
COPY_PREFIX = re.compile(r"^复件(?:\s*[（(]\d+[)）])?\s+(.+)$")
NUMBERED_PREFIX = re.compile(r"^\s*\d{1,3}\s*[、.．)）-]\s*")

class CaptionPathError(ValueError):
    pass


def _meaningful_folder(name):
    cleaned = " ".join("".join(" " if ord(c) < 32 or ord(c) == 127
                                 else c for c in str(name)).split()).strip()
    cleaned = NUMBERED_PREFIX.sub("", cleaned).strip()
    if not cleaned or cleaned.casefold() in TECHNICAL_FOLDERS:
        return ""
    if CAMERA_FOLDER.fullmatch(cleaned) or COPY_ONLY_FOLDER.fullmatch(cleaned):
        return ""
    match=COPY_PREFIX.fullmatch(cleaned)
    if match:
        cleaned=match.group(1).strip()
    return cleaned


def description_from_folder(source_path, file_path, *, source_kind="directory"):
    """Include selected source's basename and meaningful subfolders, top-down.

    /mnt/Photos/TEST Photo/2008年4月在西湖太姥姥家/x.jpg
    -> TEST Photo｜2008年4月在西湖太姥姥家

    Paths above selected source, filenames, synthetic dates and AI identity
    guesses are excluded. Single-file source uses its containing folder.
    """
    # Realpath confinement applies to symlinked folders as well as to ../.
    source = Path(source_path).resolve(strict=False)
    media = Path(file_path).resolve(strict=False)
    if source_kind == "file":
        if media != source:
            raise CaptionPathError("file is not the declared single-file source")
        names = [source.parent.name]
    else:
        try:
            rel = media.relative_to(source)
        except ValueError as exc:
            raise CaptionPathError("file is outside the source") from exc
        if not rel.parts or rel.parts[-1] in (".", "..") or any(
                part in (".", "..") for part in rel.parts):
            raise CaptionPathError("file path is not a valid child of the source")
        names = [source.name, *rel.parts[:-1]]
    result = []
    for name in names:
        folder = _meaningful_folder(name)
        if folder and folder not in result:
            result.append(folder)
    return "｜".join(result)[:MAX_CAPTION]
