"""Local folder-keyword suggestions for photo description drafts.

Local only. No photo edits, model downloads or Google requests. Uses directory text only; no AI-inferred people, places, or dates.
"""
from __future__ import annotations

import re

# The pilot demonstrated useful, broad concepts. No people, identities, places,
# locations or names may be inferred from imagery alone.
DATE = re.compile(r"(?<!\d)(?:19|20)\d{2}年(?:\d{1,2}月)?(?:\d{1,2}日)?")
SEP = re.compile(r"[、，,；;|｜＋+_]+")
PREFIX = re.compile(r"^\s*(?:\d{1,3}[.．、)）-]+)\s*")


def folder_keywords(description: str, *, limit: int = 5) -> list[str]:
    """Segment only explicit directory text. Never hallucinate locations/dates."""
    original = str(description or "").strip()
    if not original:
        return []
    cleaned = PREFIX.sub("", original)
    tokens = []
    seen = set()
    def add(value: str):
        value = value.strip(" \t-·.．#")
        if value and value not in seen and len(value) <= 60:
            seen.add(value)
            tokens.append(value)
    # Preserve complete context for unusual Chinese folder names; date is an
    # additional literal, not a guessed EXIF shooting date.
    for m in DATE.finditer(cleaned):
        add(m.group())
    for part in SEP.split(cleaned):
        part = PREFIX.sub("", part).strip()
        if not part:
            continue
        # Distinguish `2020年9月井店湖晚霞` without a Chinese NLP model. Keep
        # the exact residual phrase instead of making up inferred places.
        remainder = DATE.sub("", part).strip()
        if remainder:
            add(remainder)
    if not tokens:
        add(cleaned)
    return tokens[:max(0, min(int(limit), 8))]


def description_with_keywords(base: str, tags: list[str]) -> str:
    """Plain Google description text, no unverified '#' or API keyword syntax."""
    base = str(base or "").strip()
    tags = [t.strip() for t in tags if isinstance(t, str) and t.strip()]
    unique = list(dict.fromkeys(tags))[:8]
    if not base or not unique:
        return base[:1000]
    additional = "\n关键词：" + "、".join(unique)
    return (base[:1000 - len(additional)] + additional)[:1000]
