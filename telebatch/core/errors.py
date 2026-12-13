"""Failures with a meaning, and what to do about them."""
from __future__ import annotations

import asyncio
import random
import re


class JobError(Exception):
    """A file could not be fetched or stored. `reason` is shown to the user;
    `detail` (tool output) goes to the failure log."""

    permanent = False

    def __init__(self, reason: str, detail: str = "", command: str = ""):
        super().__init__(reason)
        self.reason, self.detail, self.command = reason, detail, command


class PermanentError(JobError):
    """Trying again would give the same answer."""
    permanent = True


class UnsupportedURL(PermanentError):
    """This source can't handle the link — the next matching one may."""


class Deferred(Exception):
    """Not a failure: a site refuses this SERVER for now (YouTube blocking
    the server's IP address), not the link. The job goes back to the queue
    uncounted and every link with the same `key` (Source.hold_key) waits
    BLOCK_WAIT_MINUTES; the rest of the batch goes on.

    Deliberately not a JobError: it must never be retried, failed or
    counted (its detail often says "HTTP Error 403", which is_permanent()
    would take for a failure). `site` and `reason` are shown to people;
    `detail` is masked tool output for the log."""

    def __init__(self, key: str, reason: str, detail: str = "", command: str = "", site: str = ""):
        super().__init__(reason)
        self.key, self.reason, self.detail, self.command = key, reason, detail, command
        self.site = site or key


# Tool messages that mean "don't retry". Add to this list rather than
# raising the number of attempts: retries inside a tool times attempts here
# multiply (8 × 3 tries of a dead link is 24 pointless downloads).
# Reason and tool output are both searched, and tool output holds URLs and
# paths: keep the words specific ("DRM protected", not "DRM").
# Not here: yt-dlp's "fragment N not found, unable to continue". It follows
# a 503 as well as a 404; a missing piece is recognised by its 404 (sources/ytdlp.py).
_PERMANENT = re.compile(
    r"HTTP Error (?:400|401|403|404|410|451)|status (?:400|401|403|404|410|451)\b"
    r"|Unsupported URL|is not a valid URL|Video unavailable|Private video|members-only"
    r"|Sign in to confirm|login required|This video has been removed|copyright (?:claim|grounds)"
    r"|DRM[- ]protect|No video formats found|Requested format is not available"
    r"|No space left on device|name or service not known|certificate verify failed"
    r"|This video is not available|Invalid data found when processing input"
    r"|Server returned 40[0134]|aria2c exited with code (?:3|24)\b|errorCode=3 Resource not found"
    r"|not successful\. status=(?:401|403|404|410)\b",
    re.I)


def is_permanent(error: BaseException) -> bool:
    if isinstance(error, JobError):
        return error.permanent or bool(_PERMANENT.search(f"{error.reason}\n{error.detail}"))
    return isinstance(error, (ValueError, TypeError, FileNotFoundError, PermissionError))


def describe(error: BaseException) -> str:
    """A short reason for people."""
    if isinstance(error, JobError):
        return error.reason
    if isinstance(error, (asyncio.TimeoutError, TimeoutError)):
        return "timed out"
    return f"{type(error).__name__}: {error}"[:160]


def backoff(attempt: int, base: float = 4.0, cap: float = 60.0) -> float:
    """4s, 8s, 16s … with jitter, so many jobs don't retry in lockstep."""
    return min(base * 2 ** (attempt - 1), cap) * random.uniform(0.75, 1.25)
