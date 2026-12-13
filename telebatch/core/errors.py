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


# Tool messages that mean "don't retry". Add to this list rather than
# raising the number of attempts.
_PERMANENT = re.compile(
    r"HTTP Error (?:400|401|403|404|410|451)|status (?:400|401|403|404|410|451)\b"
    r"|Unsupported URL|is not a valid URL|Video unavailable|Private video|members-only"
    r"|Sign in to confirm|login required|This video has been removed|copyright"
    r"|DRM|No video formats found|Requested format is not available"
    r"|No space left on device|name or service not known|certificate verify failed",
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
