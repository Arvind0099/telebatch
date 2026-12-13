"""Hide secrets in anything shown, stored for showing, or logged.

A display filter, not a security boundary: new code should still avoid
putting secrets in text in the first place.

There is ONE masker, `mask`, for log lines, job commands, tool output,
failure records and API answers. The app gives it the deployment's secrets
(set_secrets) and the variables' redactor (add_redactor) at start.
"""
from __future__ import annotations

import re
from collections.abc import Callable

HIDDEN = "<hidden>"

_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    # user:password inside any URL. Tried only where a run of scheme letters
    # starts: tried at every letter, one long line took seconds (quadratic).
    (re.compile(r"(?<![a-z0-9+.-])([0-9+.-]*+[a-z][a-z0-9+.-]*+://)[^/@\s\"']+@", re.I), r"\1" + HIDDEN + "@"),
    # Telegram bot token
    (re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{30,}\b"), HIDDEN),
    # TeleBatch API key (web/apikeys.py)
    (re.compile(r"\btbk_[A-Za-z0-9_-]{20,}"), HIDDEN),
    # credential-bearing headers
    (re.compile(r"(?i)\b((?:proxy-)?authorization|cookie|set-cookie|x-[a-z-]*(?:token|key|auth)[a-z-]*)"
                r"(\s*[:=]\s*)[^\"'\n]+"), r"\1\2" + HIDDEN),
    # --password x / --cookies x and friends
    (re.compile(r"(--(?:password|username|video-password|key|token)[ =])(\"[^\"]*\"|'[^']*'|\S+)"),
     r"\1" + HIDDEN),
)

Redactor = Callable[[str], str]


class Masker:
    """Exact secret values of this deployment, then the redactors (values
    known only at runtime), then the rules above.

    Called from logging in any thread: secrets and redactors are tuples that
    are replaced, never changed in place, so a call reads one consistent set."""

    def __init__(self, secrets: list[str] | None = None):
        self._secrets: tuple[str, ...] = ()
        self._redactors: tuple[Redactor, ...] = ()
        self.set_secrets(secrets)

    def set_secrets(self, secrets: list[str] | None) -> None:
        self._secrets = tuple(sorted((s for s in secrets or [] if s), key=len, reverse=True))

    def add_redactor(self, fn: Redactor) -> None:
        if fn not in self._redactors:
            self._redactors = (*self._redactors, fn)

    def remove_redactor(self, fn: Redactor) -> None:
        self._redactors = tuple(r for r in self._redactors if r != fn)

    def __call__(self, text: str) -> str:
        if not isinstance(text, str) or not text:
            return text
        for secret in self._secrets:
            if secret in text:
                text = text.replace(secret, HIDDEN)
        for redactor in self._redactors:
            try:
                text = redactor(text)
            except Exception:  # never let masking break a log line (and never log from here)
                pass
        for pattern, replacement in _RULES:
            text = pattern.sub(replacement, text)
        return text


mask = Masker()

# scheme, user info (also an already masked "<hidden>@"), host, the rest
_LINK = re.compile(r"\b((?:https?|wss?|ftp)://)(?:[^/\s\"'?#@]*@)?([^/\s\"'<>?#@]+)([^\s\"'<>]*)", re.I)


def hide_links(text: str) -> str:
    """https://user@host/path?token=… → https://host/…  For text that leaves the
    dashboard (shared pages): a link can carry a key in its path or query
    that no masking rule knows (signed links, ?token=)."""
    if not isinstance(text, str) or not text:
        return text
    return _LINK.sub(lambda m: m.group(1) + m.group(2) + ("/…" if m.group(3) else ""), text)
