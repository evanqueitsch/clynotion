"""Normalize a name and date of birth before hashing. The raw values are not stored."""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime

_PUNCT = re.compile(r"[^a-z0-9\s]+")
_SPACE = re.compile(r"\s+")


def normalize_name(value: str) -> str:
    text = unicodedata.normalize("NFKD", value or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower()
    text = _PUNCT.sub(" ", text)
    return _SPACE.sub(" ", text).strip()


def normalize_dob(value: str) -> str:
    raw = _SPACE.sub(" ", (value or "").strip())
    if not raw:
        raise ValueError("date of birth is required")
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y"):
        try:
            parsed = datetime.strptime(raw, fmt)
        except ValueError:
            continue
        if parsed.year < 100:
            parsed = parsed.replace(year=parsed.year + 1900)
        return parsed.date().isoformat()
    raise ValueError("date of birth is not a date")
