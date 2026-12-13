"""The PDF watermark's settings, as /watermark and the System page's card
handle them.

They are ordinary live settings (config.TUNABLES, group "PDF watermark";
core/live.py): the environment gives the default (PDF_MARK_*), a change is
one kv row "setting:<key>" that reaches MongoDB and the backups and wins
until it is reset. /control and the Settings page show them too. This module
adds only what a card needs on top: all six at once, checked together, and
input as people type it ("Tiled", "30%").

Values are read when a file is processed (`current(app.settings)`), never
copied into a constant.
"""
from __future__ import annotations

from typing import Any

KEYS = ("pdf_mark_enabled", "pdf_mark_text", "pdf_mark_style", "pdf_mark_color", "pdf_mark_opacity", "pdf_mark_size")


def current(settings) -> dict[str, Any]:
    """Every watermark value now. `settings`: the Runtime view (live over
    environment), or a plain Settings in tests."""
    return {key: getattr(settings, key) for key in KEYS}


def describe(live) -> list[dict]:
    """Each one as LiveSettings.item gives it (none of them is a secret):
    key, label, kind, value, default, changed, lo/hi, choices, …"""
    return [live.item(key) for key in KEYS]


def typed(spec, raw: Any) -> Any:
    """What a person typed, in the shape Setting.parse takes: a choice in any
    case, a percentage with its sign."""
    if isinstance(raw, str):
        if spec.kind == "choice":
            return next((c for c in spec.choices if str(c).lower() == raw.strip().lower()), raw)
        if spec.kind == "int" and spec.unit == "%":
            return raw.strip().removesuffix("%").strip()
    return raw


def check(live, changes: dict) -> dict[str, Any]:
    """{key: value or None (= back to the default)} → the checked values.
    KeyError for a key that is not one of these, ValueError with a message
    for people for a bad value. Nothing is stored."""
    out = {}
    for key, raw in changes.items():
        if key not in KEYS:
            raise KeyError(key)
        out[key] = None if raw is None else live.spec(key).parse(typed(live.spec(key), raw))
    return out


async def apply(live, changes: dict, by: str) -> None:
    """Store checked values (check() first: then nothing half-valid is
    stored). The store's own error if it failed."""
    for key, value in changes.items():
        if value is None:
            await live.reset(key, by=by)
        else:
            await live.set(key, value, by=by)


async def reset_all(live, by: str) -> None:
    for key in KEYS:
        await live.reset(key, by=by)
