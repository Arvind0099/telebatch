"""Hide secrets in anything shown, stored for showing, or logged.

A display filter, not a security boundary: new code should still avoid
putting secrets in text in the first place.
"""
from __future__ import annotations

import re

HIDDEN = "<hidden>"

_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    # user:password inside any URL
    (re.compile(r"([a-z][a-z0-9+.-]*://)[^/@\s\"']+@", re.I), r"\1" + HIDDEN + "@"),
    # Telegram bot token
    (re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{30,}\b"), HIDDEN),
    # credential-bearing headers
    (re.compile(r"(?i)\b((?:proxy-)?authorization|cookie|set-cookie|x-[a-z-]*(?:token|key|auth)[a-z-]*)"
                r"(\s*[:=]\s*)[^\"'\n]+"), r"\1\2" + HIDDEN),
    # --password x / --cookies x and friends
    (re.compile(r"(--(?:password|username|video-password|key|token)[ =])(\"[^\"]*\"|'[^']*'|\S+)"),
     r"\1" + HIDDEN),
)


class Masker:
    """Rules above plus the exact secret values of this deployment."""

    def __init__(self, secrets: list[str] | None = None):
        self._secrets = sorted((s for s in secrets or [] if s), key=len, reverse=True)

    def __call__(self, text: str) -> str:
        if not isinstance(text, str) or not text:
            return text
        for secret in self._secrets:
            if secret in text:
                text = text.replace(secret, HIDDEN)
        for pattern, replacement in _RULES:
            text = pattern.sub(replacement, text)
        return text


mask = Masker()
