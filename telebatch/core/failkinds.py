"""What kind of failure is it? A handful of kinds, read from the reason
people see, so the Failed page can group, colour and filter them.

Pure and stdlib only. `register(connection)` makes `kind` the SQLite
function failure_kind(reason, stage) (db/sqlite.py does it on every
connection), so a filter by kind pages in SQL. The scheduler stores the kind
of each failure on its run for the failure card (bot/reporter.py).

At most 8 kinds plus "other": the dashboard has 8 chart colours and gives
them out in this order (`colour`), so a kind keeps its colour. A new kind
goes at the end (before "other"); never reorder.
"""
from __future__ import annotations

import re
import sqlite3

KINDS = ("blocked", "signin", "missing", "unsupported", "limits", "network", "restart", "upload", "other")

LABELS = {
    "blocked": "Refused or expired",
    "signin": "Sign-in or cookies",
    "missing": "Not available",
    "unsupported": "Link not supported",
    "limits": "Size or disk",
    "network": "Network or temporary",
    "restart": "Restarts or memory",
    "upload": "Upload",
    "other": "Other",
}

# The first rule that matches wins. Worded for the reasons this bot writes
# (sources/*.py, storage/*.py, core/scheduler.py) and yt-dlp's usual errors.
_RULES: tuple[tuple[str, re.Pattern[str]], ...] = tuple((name, re.compile(rule, re.I)) for name, rule in (
    ("network", r"answered 5\d\d"),  # before "unavailable": a 503 is the server's trouble, not the file's
    ("blocked", r"refused|forbidden|\b40[13]\b|\b410\b|\b451\b|expired|access denied|unauthori[sz]ed"),
    ("signin", r"sign[- ]?in|log ?in required|cookies|members-only|\bprivate\b(?!\s+networks?)"),
    ("missing", r"does not exist|\b404\b|unavailable|not available|removed|no playable|not found"
                r"|pieces? (?:of the video )?(?:is |are )?missing"),  # HLS pieces the server lost (sources/ytdlp.py)
    ("unsupported", r"not supported|no source can handle|web page, not a file|not a valid link|invalid link"
                    r"|unsupported link|has no host|private networks?|too many redirects"),
    ("limits", r"larger than the limit|disk is full|no space left|too big"),
    ("network", r"timed? ?out|took longer|no progress for|connection|could not connect|could not be opened"
                r"|cannot resolve|answered 5\d\d|empty file|temporar|reset by peer|name or service not known"
                r"|\bnetwork\b"),
    ("restart", r"interrupted by \d+ crash|restarting|out of memory|killed"),
))


def kind(reason: str | None, stage: str | None = None) -> str:
    """The kind of one failure. Anything that failed while uploading is an
    upload problem, whatever the message says. Never raises: SQLite calls
    it on every row of a filter."""
    if stage == "upload":
        return "upload"
    text = reason if isinstance(reason, str) else str(reason or "")
    for name, pattern in _RULES:
        if pattern.search(text):
            return name
    return "other"


failure_kind = kind  # the name SQL knows it by


def label(name: str) -> str:
    return LABELS.get(name, name.replace("_", " ").capitalize())


def colour(name: str) -> int:
    """The chart colour of a kind: 1–8 in the order of KINDS, 0 for "other"
    (and for anything unknown). The dashboard paints --k<n>."""
    if name == "other" or name not in KINDS:
        return 0
    return min(KINDS.index(name) + 1, 8)


def register(connection: sqlite3.Connection) -> None:
    """`SELECT failure_kind(reason, stage) …` on this connection."""
    connection.create_function("failure_kind", 2, kind, deterministic=True)
