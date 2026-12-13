"""The owner's cookie jar for yt-dlp (any site; YouTube is the usual reason).

A signed-in jar is what gets YouTube to serve a server ("Sign in to confirm
you're not a bot" otherwise). The owner uploads a Netscape cookies.txt with
/cookies or on the dashboard. It is kept in the database under a `secret:`
key: never logged, never returned by the API, never in a backup.

* clean() makes it a file yt-dlp loads. yt-dlp reads jars with Python's
  MozillaCookieJar, which refuses the WHOLE file unless the first line is the
  "# Netscape HTTP Cookie File" header; a BOM breaks that too, and rows with
  spaces instead of tabs (pasted text) are skipped.
* parse() summarises it: counts, login cookies, earliest expiry. Never a
  name's value.
* Every job gets its own copy (copy_for): yt-dlp writes the jar back when it
  ends, and two runs sharing one file corrupt it. The stored jar stays as it
  was exported; whatever a run rotated is thrown away with the job's folder.
* YouTube saying "cookies are no longer valid" marks the jar rejected, but
  only the jar that run got: saving or removing one starts a new generation.
  In memory only; after a restart the next YouTube download finds out again.
"""
from __future__ import annotations

import asyncio
import functools
import logging
import math
import os
import re
import shutil
import sysconfig
import time
from collections.abc import Callable
from dataclasses import dataclass
from html import escape
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from telebatch.db.store import StoreError
from telebatch.utils import clock
from telebatch.utils.aio import in_thread

LOG = logging.getLogger("telebatch.cookies")

KEY = "secret:cookies"
MAX_BYTES = 1024 * 1024   # a real jar is a few KB
HEADER = "# Netscape HTTP Cookie File"
_MAGIC = re.compile(r"#( Netscape)? HTTP Cookie File")
_HTTP_ONLY = "#HttpOnly_"  # marks a REAL cookie, not a comment

# The cookies that make YouTube treat a request as signed in.
LOGIN_NAMES = frozenset({
    "SID", "HSID", "SSID", "APISID", "SAPISID", "LOGIN_INFO",
    "__Secure-1PSID", "__Secure-3PSID", "__Secure-1PAPISID", "__Secure-3PAPISID",
})

NO_COOKIES = ("No cookies found. Export in Netscape format (tab-separated, 7 columns), "
              "e.g. with the 'Get cookies.txt LOCALLY' browser extension.")
TOO_BIG = "That is far too big for a cookie file (1 MB at most)."
NOT_SENT = "No cookies were sent."
DOWN = "The database did not answer. Nothing was changed."

# How to export a jar that keeps working (the card, /cookies, the README).
HOWTO = (
    "Open a private window and sign in to YouTube there (a spare account is safest).",
    "In the same tab open youtube.com/robots.txt.",
    "Export with the “Get cookies.txt LOCALLY” extension (allow it in private windows).",
    "Close the window. Do not sign out: signing out ends the session.",
)
HOWTO_WHY = ("Cookies taken from a browser where YouTube stays open are rotated and stop "
             "working within minutes.")
TOOLS_MISSING = "YouTube gives only some formats or none without them"


class CookieError(StoreError):
    """Meant for the person who sent the jar. `status` is the HTTP answer."""
    status = 400


# ── the file ────────────────────────────────────────────────────────
def clean(text: str) -> str:
    """The jar as yt-dlp can load it: no BOM, LF line ends, the header line
    first, tab-separated rows. Idempotent. Only spaces and CR are trimmed:
    the trailing tab of a cookie with an empty value is a field."""
    lines = []
    for raw in text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.strip(" \r")
        if line and (not line.startswith("#") or line.startswith(_HTTP_ONLY)) and line.count("\t") != 6:
            parts = line.split()
            if len(parts) == 7:  # pasted: spaces instead of tabs
                line = "\t".join(parts)
        lines.append(line)
    while lines and not lines[0].strip():
        lines.pop(0)
    if not (lines and _MAGIC.match(lines[0])):
        lines.insert(0, HEADER)
    return "\n".join(lines).rstrip("\n") + "\n"


def parse(text: str) -> dict:
    """What the jar holds: {ok, error, total, youtube, login, expires_at}.
    Rows that are not 7 tab-separated fields are skipped, not fatal. Login
    cookies and their earliest expiry count on YouTube/Google domains."""
    total = youtube = login = 0
    expiries: list[int] = []
    for raw in text.splitlines():
        line = raw.strip(" \r")
        if line.startswith(_HTTP_ONLY):
            line = line[len(_HTTP_ONLY):]
        elif not line or line.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) != 7:
            continue
        domain, _, _, _, expiry, name, _ = fields
        total += 1
        if "youtube.com" in domain or "google.com" in domain:
            youtube += 1
            if name in LOGIN_NAMES:
                login += 1
                try:
                    if (moment := int(expiry)) > 0:
                        expiries.append(moment)
                except ValueError:
                    pass
    if not total:
        return {"ok": False, "error": NO_COOKIES, "total": 0, "youtube": 0, "login": 0, "expires_at": None}
    return {"ok": True, "error": "", "total": total, "youtube": youtube, "login": login,
            "expires_at": min(expiries) if expiries else None}


def days_left(expires_at: float | None, now: float | None = None) -> int | None:
    if not expires_at:
        return None
    return math.floor((expires_at - (time.time() if now is None else now)) / 86400)


# ── what yt-dlp needs for YouTube ──────────────────────────────────
def _version(name: str) -> str:
    try:
        return version(name)
    except PackageNotFoundError:
        return ""


def _deno() -> bool:
    """Where yt-dlp looks: next to this Python's scripts first (a venv that
    is not on PATH), then PATH."""
    scripts = sysconfig.get_path("scripts") or ""
    exe = sysconfig.get_config_var("EXE") or ""
    candidate = os.path.join(scripts, "deno" + exe)
    if scripts and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
        return True
    return shutil.which("deno") is not None


@functools.cache
def tools() -> dict:
    """yt-dlp's version and whether it can solve YouTube's JavaScript
    challenges: yt-dlp-ejs (the solver scripts) and deno (the runtime), the
    pip extras "default,deno". Without them YouTube gives only some formats
    or none, with cookies or without. Once per process; the first call looks
    at the disk, so make it in a thread (App.start does)."""
    return {"yt_dlp": _version("yt-dlp"), "ejs": _version("yt-dlp-ejs"), "deno": _deno()}


def tools_missing(found: dict) -> bool:
    return not (found.get("ejs") and found.get("deno"))


def tools_line(found: dict) -> str:
    """For the boot log."""
    line = (f"YouTube: yt-dlp {found.get('yt_dlp') or 'MISSING'}, challenge solver "
            f"{'yt-dlp-ejs ' + found['ejs'] if found.get('ejs') else 'yt-dlp-ejs MISSING'}, "
            f"JS runtime {'deno' if found.get('deno') else 'deno MISSING'}")
    if tools_missing(found):
        line += ' (some or all formats missing; pip install "yt-dlp[default,deno]")'
    return line


def tools_text(found: dict) -> str:
    """One line for people (plain text)."""
    line = (f"yt-dlp {found.get('yt_dlp') or 'missing'} · challenge solver "
            f"{'yt-dlp-ejs ' + found['ejs'] if found.get('ejs') else 'missing'} · "
            f"JS runtime {'deno' if found.get('deno') else 'missing'}")
    return line + (f" — {TOOLS_MISSING}" if tools_missing(found) else "")


# ── the service ─────────────────────────────────────────────────────
@dataclass
class CookieGrant:
    """A job's private copy of the jar, and how to report it refused."""
    path: Path
    generation: int
    jar: CookieJar

    def rejected(self) -> None:
        self.jar.mark_rejected(self.generation)


class CookieJar:
    def __init__(self, store, now: Callable[[], float] = time.time):
        self.store = store
        self._now = now
        self._generation = 0
        self._rejected_at: float | None = None
        self._summary: tuple[str, dict] | None = None  # (text, parse(text))

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def rejected_at(self) -> float | None:
        return self._rejected_at

    def _accepted(self) -> None:
        """A new jar (or none): what YouTube said about the old one is over."""
        self._rejected_at = None
        self._generation += 1

    def mark_rejected(self, generation: int) -> bool:
        """YouTube refused the jar of that generation. A run that got an OLD
        jar and fails after a new one was saved must not mark the new one."""
        if generation != self._generation:
            return False
        if self._rejected_at is None:  # once, not for every link that finds out
            LOG.warning("YouTube rejected the cookies (no longer valid): export them again and upload them")
        self._rejected_at = self._now()
        return True

    async def text(self) -> str | None:
        text = await self.store.get(KEY)
        return text if isinstance(text, str) and text else None

    async def save(self, text) -> dict:
        """Clean, check, store. CookieError (status 400/413/503) when not."""
        if not isinstance(text, str) or not text.strip():
            raise CookieError(NOT_SENT)
        if len(text.encode("utf-8", "replace")) > MAX_BYTES:
            error = CookieError(TOO_BIG)
            error.status = 413
            raise error
        jar = await asyncio.to_thread(clean, text)
        info = await asyncio.to_thread(parse, jar)
        if not info["ok"]:
            raise CookieError(info["error"])
        try:
            await self.store.set(KEY, jar)
        except Exception as e:
            LOG.error("Saving the cookies failed: %s", type(e).__name__)  # never the content
            error = CookieError(DOWN)
            error.status = 503
            raise error from None
        self._summary = (jar, info)
        self._accepted()
        LOG.info("Cookies updated (%d bytes, %d cookies)", len(jar.encode()), info["total"])
        return await self.describe()

    async def clear(self) -> bool:
        """False if there was nothing to remove."""
        try:
            had = await self.text() is not None
            await self.store.unset(KEY)
        except Exception as e:
            LOG.error("Removing the cookies failed: %s", type(e).__name__)
            error = CookieError(DOWN)
            error.status = 503
            raise error from None
        self._summary = None
        self._accepted()
        if had:
            LOG.info("Cookies removed")
        return had

    async def copy_for(self, work_dir: Path) -> CookieGrant | None:
        """A private copy for one job, in its own folder (removed with it)."""
        generation = self._generation  # BEFORE any await: a race can only under-report
        text = await self.text()
        if not text:
            return None
        path = work_dir / ".cookies.txt"

        def write() -> None:
            path.write_text(clean(text), encoding="utf-8", newline="\n")
        await in_thread(write)
        return CookieGrant(path, generation, self)

    async def _info(self, text: str) -> dict:
        if self._summary and self._summary[0] == text:
            return self._summary[1]
        info = await asyncio.to_thread(parse, text)
        self._summary = (text, info)
        return info

    async def describe(self) -> dict:
        """For the dashboard and the API: counts and times (Unix seconds),
        never a cookie's name or value."""
        text = await self.text()
        state = {"set": bool(text), "valid": False, "total": 0, "youtube": 0, "login": 0,
                 "expires_at": None, "days_left": None, "rejected_at": None, "tools": tools()}
        if not text:
            return state
        info = await self._info(text)
        if info["ok"]:
            state.update(valid=True, total=info["total"], youtube=info["youtube"], login=info["login"],
                         expires_at=info["expires_at"], days_left=days_left(info["expires_at"], self._now()))
        state["rejected_at"] = self._rejected_at
        return state

    async def status_text(self) -> str:
        """/cookies: the state in a few lines (Telegram HTML)."""
        state = await self.describe()
        if not state["set"]:
            lines = ["🍪 Cookies: <b>not set</b>",
                     "YouTube downloads go without cookies; from server IPs YouTube often answers "
                     "“Sign in to confirm you're not a bot”."]
        elif not state["valid"]:
            lines = ["🍪 Cookies: ⚠️ <b>file present but invalid</b> — upload it again."]
        else:
            lines = [f"🍪 Cookies: <b>{state['total']}</b> cookie{'' if state['total'] == 1 else 's'} "
                     f"({state['youtube']} YouTube/Google, {state['login']} login)"]
            exp, days = state["expires_at"], state["days_left"]
            when = escape(clock.fmt(exp, "%d %b %Y")) if exp else ""
            if not state["login"]:
                lines.append("⚠️ No YouTube login cookies — export while signed in")
            elif exp and days < 0:
                lines.append(f"⛔ Login cookies expired on {when} — upload fresh ones")
            elif exp and days < 7:
                lines.append(f"⚠️ Login cookies expire soon: {when} ({days} days)")
            elif exp:
                lines.append(f"📅 Login cookies valid until {when}")
            if state["rejected_at"]:
                lines.append(f"⛔ Rejected by YouTube at {escape(clock.stamp(state['rejected_at']))} — export them again")
        lines.append(f"🧩 {escape(tools_text(state['tools']))}")
        return "\n".join(lines)


def howto_html() -> str:
    """The export how-to for Telegram."""
    steps = "\n".join(f"{n}. {escape(step)}" for n, step in enumerate(HOWTO, start=1))
    return (f"<b>Cookies that keep working</b>\n{steps}\n<i>{escape(HOWTO_WHY)}</i>\n\n"
            "Then send the file here with the caption /cookies (or reply to it with /cookies). "
            "<code>/cookies clear</code> removes them.")
