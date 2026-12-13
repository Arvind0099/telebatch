"""Small text helpers shared by the bot and the dashboard."""
from __future__ import annotations

import re
import unicodedata

_UNSAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


def human_size(num: float | None) -> str:
    num = float(num or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024:
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} TB"


def human_time(seconds: float | None) -> str:
    seconds = int(seconds or 0)
    if seconds < 60:
        return f"{seconds}s"
    parts = []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            parts.append(f"{seconds // size}{unit}")
            seconds %= size
    return " ".join(parts[:2])


def bar(pct: float, width: int = 12) -> str:
    pct = max(0.0, min(float(pct or 0), 100.0))
    filled = round(width * pct / 100)
    return "▰" * filled + "▱" * (width - filled)


def safe_name(name: str, fallback: str = "file", limit: int = 120) -> str:
    """A file name that is valid on every OS (letters of any script are kept)."""
    name = unicodedata.normalize("NFC", name or "")
    name = _UNSAFE.sub(" ", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:limit].rstrip(" .") or fallback


def clip(text: str, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[: max(limit - 1, 0)].rstrip() + "…"
