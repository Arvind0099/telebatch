"""Streams and video pages through yt-dlp (about 1,800 sites).

yt-dlp runs as a child process: an hour of merging can't freeze the bot,
its memory is given back when it ends, and a cancel kills it at once.

YouTube refusing the SERVER ("Unable to download API page: HTTP Error 403":
its player API blocks this IP address, not the link or the cookies) is no
failure. One more run at once with other player clients
(YOUTUBE_FALLBACK_CLIENTS); refused again, the job goes back to the queue
uncounted (Deferred) and YouTube links wait BLOCK_WAIT_MINUTES. Failing them
as an ordinary 403 once failed a whole batch within minutes, and the stream
of requests kept the address flagged.

When an HLS download stops at a piece the server no longer has (404/410),
the pieces that are gone are looked up and the video is downloaded once more
from a copy of the playlist without them (utils/hlsgaps.py).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import aiohttp

from telebatch.core.errors import Deferred, JobError, PermanentError, UnsupportedURL
from telebatch.sources.base import FetchContext, Fetched, Source, canonical_url, extension
from telebatch.utils import hlsgaps, jsruntime, proc
from telebatch.utils.aio import in_thread
from telebatch.utils.masking import mask
from telebatch.utils.net import BlockedURL, check_host, check_url

LOG = logging.getLogger("telebatch.sources.ytdlp")

_MARK = "tbprogress:"
_DESTINATION = "[download] Destination:"
_PROCESSING = ("[Merger]", "[ExtractAudio]", "[VideoConvertor]", "[Fixup")
_YOUTUBE = re.compile(r"(?:^|\.)(?:youtube\.com|youtu\.be|youtube-nocookie\.com)$", re.I)

HOLD_KEY = "youtube"
FALLBACK = "yt_fallback"  # job hint: this job runs with the fallback player clients
_REFUSED = "unable to download api page: http error 403"  # YouTube's player API refuses the server's IP
_REJECTED = "cookies are no longer valid"                 # YouTube refused the jar that was sent
REJECTED_REASON = ("YouTube rejected the cookies (rotated or signed out) — export them again from a private "
                   "window and upload them (/cookies or the dashboard)")
SIGN_IN_REASON = "YouTube wants a sign-in — the owner can upload cookies (/cookies or the dashboard)"
REFUSED_REASON = "YouTube refuses this server's IP (403) — a restart usually gets another one"

# Looked for before _REASONS, in this order, over all of the run's output.
# YouTube prints "Sign in to confirm" also when it refuses a jar that WAS
# sent: "no longer valid" first, or the owner is told to upload cookies just
# after uploading them. Both come before the plain 403.
_COOKIE_REASONS = (
    (_REJECTED, REJECTED_REASON),
    ("sign in to confirm", SIGN_IN_REASON),
)

# A piece of a stream the server answers 404/410 for. It must be looked for in
# EVERY line: with -N > 1 the final error is a meaningless "write to closed
# file", and the 404 shows only on the "Retrying fragment N" lines, which go
# to stdout (the failure tail holds stderr). A 403 or 5xx on a piece is not a
# missing piece: an expired signature, or the server having a bad moment.
_PIECE_GONE = re.compile(r"HTTP Error (?:404|410)\b.*(?:Retrying fragment \d+|Giving up after)", re.I)
MISSING = "a piece of the video is missing on the server"
CHECK_MINUTES = 10  # at most for looking up which pieces are gone

# yt-dlp error text → what to tell the user. First match wins: the missing
# piece comes before "HTTP Error 404" (its lines contain those words too).
# A needle is plain text, or a compiled pattern where words alone are too broad.
_REASONS = (
    (_PIECE_GONE, MISSING),
    ("Unsupported URL", "this link is not supported"),
    ("HTTP Error 403", "the server refused access (403)"),
    ("HTTP Error 404", "the video does not exist (404)"),
    ("Private video", "the video is private"),
    ("Video unavailable", "the video is unavailable"),
    ("This video is not available", "the video is unavailable"),
    ("Sign in to confirm", "the site wants a sign-in (the owner can set /cookies)"),
    ("login required", "the site wants a sign-in (the owner can set /cookies)"),
    (re.compile(r"DRM[- ]protect", re.I), "the video is DRM-protected, which is not supported"),
    ("No video formats found", "no playable video was found"),
    ("Requested format is not available", "that quality is not available"),
    ("No space left on device", "the server's disk is full"),
    ("Invalid data found when processing input", "the stream data is invalid or encrypted"),
    ("Unable to download webpage", "the page could not be opened"),
    ("ffmpeg is not installed", "ffmpeg is missing on the server"),
)


def is_youtube(url: str) -> bool:
    try:
        return bool(_YOUTUBE.search(urlsplit(url).hostname or ""))
    except ValueError:
        return False


def youtube_id(url: str) -> str:
    parts = urlsplit(url)
    if not _YOUTUBE.search(parts.hostname or ""):
        return ""
    if (parts.hostname or "").endswith("youtu.be"):
        found = parts.path.strip("/").split("/")[0]
    else:
        match = re.match(r"/(?:shorts|live|embed|v)/([^/]+)", parts.path)
        found = match.group(1) if match else (parse_qs(parts.query).get("v") or [""])[0]
    return found if re.fullmatch(r"[\w-]{11}", found) else ""


def format_selector(quality: str) -> str:
    if quality == "audio":
        return "ba/b"
    if quality == "best" or not quality.isdigit():
        return "bv*+ba/b"
    return f"bv*[height<={quality}]+ba/b[height<={quality}]/wv*+ba/w"


def _streams() -> dict:
    """What _on_line counts with over one yt-dlp run: the size of the streams
    before this one (picture, then sound) and the whole so far."""
    return {"before": 0, "total": 0}


class _Seen:
    """Whether any output line matched `pattern`; wraps an on_line reader."""

    def __init__(self, pattern: re.Pattern) -> None:
        self.pattern, self.hit = pattern, False

    def __bool__(self) -> bool:
        return self.hit

    def wrap(self, inner: Callable[[str], None]) -> Callable[[str], None]:
        def on_line(line: str) -> None:
            if not self.hit and self.pattern.search(line):
                self.hit = True
            inner(line)
        return on_line


class YtDlpSource(Source):
    name = "yt-dlp"

    def score(self, url: str) -> int:
        if extension(url) in ("m3u8", "mpd") or youtube_id(url):
            return 95
        return 50

    def identity(self, url: str) -> str:
        video = youtube_id(url)
        return f"youtube:{video}" if video else canonical_url(url)

    def hold_key(self, url: str) -> str:
        return HOLD_KEY if is_youtube(url) else ""

    def command(self, ctx: FetchContext, extra: Sequence[str] = (), *, url: str = "",
                folder: Path | None = None, local: bool = False) -> list[str]:
        """yt-dlp for `url` (default: the job's link) into `folder` (default:
        the job folder). `extra` goes just before the link (the variables'
        header config). `local` lets it read file:// addresses: only for our
        own playlist copy, whose every address was checked."""
        s = ctx.settings
        argv = [
            sys.executable, "-m", "yt_dlp",
            "--ignore-config", "--no-playlist", "--no-color", "--newline", "--no-mtime",
            "--progress-template", f"download:{_MARK}%(progress)j",
            "--socket-timeout", "30", "--retries", "4", "--fragment-retries", "8",
            "--retry-sleep", "exp=1:20", "--concurrent-fragments", str(s.fragment_connections),
            # Pieces wait too between their tries (the setting above is for
            # whole files): a CDN having a bad moment gets time to recover.
            "--retry-sleep", "fragment:exp=1:20",
            # Without this a missing fragment is skipped silently and the
            # result is a video with holes.
            "--abort-on-unavailable-fragments",
            "-f", format_selector(ctx.job.quality),
            "-P", str((folder or ctx.work_dir).resolve()), "-o", "media.%(ext)s",
        ]
        if ctx.job.quality == "audio":
            argv += ["--extract-audio", "--audio-format", "m4a"]
        else:
            argv += ["--merge-output-format", "mp4"]
        largest = s.max_file_mb  # live: read once
        if largest:
            argv += ["--max-filesize", f"{largest}M"]
        if ctx.cookies_file:
            argv += ["--cookies", str(ctx.cookies_file.resolve())]
        clients = s.youtube_fallback_clients  # live: read when used
        if clients and ctx.job.hints.get(FALLBACK) and is_youtube(ctx.url):
            argv += ["--extractor-args", f"youtube:player_client={clients}"]
        if local:
            argv.append("--enable-file-urls")
        argv += jsruntime.args(s.js_runtimes)  # YouTube's challenges need JavaScript: utils/jsruntime.py
        return [*argv, *extra, "--", url or ctx.url]  # "--": a link can never become an option

    @staticmethod
    def header_config(work_dir: Path, headers: dict[str, str]) -> list[str]:
        """Headers of variables (ctx.headers_for()) as a private config file:
        not in the command line, which every process can see and which is
        stored with the job. yt-dlp sends them with EVERY request of the
        download, to other hosts as well (extractor APIs, CDNs, redirects):
        list only sites you trust as a variable's domains."""
        if not headers:
            return []
        path = work_dir / ".vars.conf"
        # Values hold no quotes, backslashes or line breaks (core/variables.py).
        text = "".join(f'--add-header "{name}:{value}"\n' for name, value in headers.items())
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        return ["--config-locations", str(path.resolve())]

    async def fetch(self, ctx: FetchContext) -> Fetched:
        try:
            await check_host(ctx.url, ctx.settings.allow_private_urls)
        except BlockedURL as e:
            raise PermanentError(str(e)) from None
        ctx.progress.start("Starting", stage="preparing")
        extra = await in_thread(self.header_config, ctx.work_dir, ctx.headers_for())
        streams = _streams()  # per run: a retry starts the card afresh
        gone = _Seen(_PIECE_GONE)
        on_line = gone.wrap(lambda line: self._on_line(ctx, line, streams=streams))
        result = await ctx.run(self.command(ctx, extra), on_line=on_line)
        if not result.ok and _refused(ctx, result):
            result = await self._server_refused(ctx, result, extra, on_line, streams)
        if not result.ok:
            if problem := _cookie_error(ctx, result):
                raise problem
            if gone:
                return await self._repair(ctx, result, extra)
            raise self._error(result.tail(3000), ctx)
        return self._take(ctx, result, ctx.work_dir)

    def _take(self, ctx: FetchContext, result: proc.ProcResult, folder: Path) -> Fetched:
        found = self._result(folder)
        if not found:
            if "File is larger than max-filesize" in result.out:
                raise PermanentError(f"larger than the limit of {ctx.settings.max_file_mb} MB")
            raise JobError("finished, but produced no file", mask(result.tail()), ctx.job.command)
        target = ctx.target(found.suffix)
        found.replace(target)
        return Fetched(target)

    async def _server_refused(self, ctx: FetchContext, result: proc.ProcResult, extra: Sequence[str] = (),
                              on_line: Callable[[str], None] | None = None,
                              streams: dict | None = None) -> proc.ProcResult:
        """YouTube's player API refused this server's IP. Once more at once,
        in the same slot, with other player clients (they often still get
        the video); kept on the job, so a later retry of it uses them too.
        Refused again: Deferred (back to the queue, uncounted), or with
        BLOCK_WAIT_MINUTES=0 a clear failure. Returns the run that did not
        hit the refusal (it may still have failed otherwise)."""
        clients = ctx.settings.youtube_fallback_clients
        if clients and not ctx.job.hints.get(FALLBACK):
            ctx.job.hints[FALLBACK] = True
            LOG.warning("YouTube refused the player API for %s (403), once more with %s | %s",
                        ctx.job.title, clients, ctx.job.command)
            ctx.progress.start("Starting", stage="preparing")
            if streams is not None:  # on_line counts with it: the new run starts from 0
                streams.update(_streams())
            result = await ctx.run(self.command(ctx, extra),
                                   on_line=on_line or (lambda line: self._on_line(ctx, line)))
            if result.ok or not _refused(ctx, result):
                return result
        tail = mask(result.tail(600))
        if ctx.settings.block_wait_minutes <= 0:
            raise PermanentError(REFUSED_REASON, mask(result.tail(3000)), ctx.job.command)
        LOG.warning("%s goes back to the queue | %s", ctx.job.title, tail)
        reason = f"HTTP 403{' even with the cookies' if ctx.cookies_file else ''}: it blocks the server's IP, not your links"
        raise Deferred(HOLD_KEY, reason, tail, ctx.job.command, site="YouTube")

    # ── pieces the server no longer has ─────────────────────────────
    async def _repair(self, ctx: FetchContext, first: proc.ProcResult, extra: Sequence[str] = ()) -> Fetched:
        """The download stopped at a piece the server answered 404/410 for.
        Look up which pieces are gone and download once more, from a copy of
        the playlist without them, in a fresh folder. Never more than once."""
        s, command = ctx.settings, ctx.job.command
        detail = mask(first.tail(3000))
        most = s.missing_pieces_max_percent  # live: read once, so the check and the cap agree
        if most <= 0:
            raise PermanentError(MISSING, detail, command)
        ctx.progress.start("Checking for missing pieces", stage="preparing")
        plan = await self._find_gaps(ctx, detail)
        if worst := plan.too_many(most):
            raise PermanentError(f"too many pieces missing on the server ({len(worst.gone)} of {worst.total})",
                                 detail, command)
        for address in plan.hosts:  # yt-dlp connects by itself: the guard's DNS half, once per host
            try:
                await check_host(address, s.allow_private_urls)
            except BlockedURL as e:
                if str(e).startswith("cannot resolve"):  # a name server's bad moment
                    raise JobError("could not look up the missing pieces", mask(str(e)), command) from None
                raise PermanentError(MISSING, f"{detail}\n\n{hlsgaps.UNSAFE}", command) from None

        folder = ctx.work_dir / "gapfree"
        await in_thread(_start_over, ctx.work_dir, folder, plan.playlists)
        if plan.playlists:
            url, local = (folder / plan.entry).resolve().as_uri(), True
        else:
            url, local = ctx.url, False  # the pieces are back: the link itself, once more
        phase = "Downloading without missing pieces"
        ctx.progress.start(phase, stage="preparing")
        again, streams = _Seen(_PIECE_GONE), _streams()
        result = await ctx.run(self.command(ctx, extra, url=url, folder=folder, local=local),
                               on_line=again.wrap(lambda line: self._on_line(ctx, line, phase, streams)),
                               timeout=max(ctx.time_left(), 30))
        if not result.ok:
            if again:
                raise PermanentError(MISSING, mask(result.tail(3000)), ctx.job.command)
            raise _cookie_error(ctx, result) or self._error(result.tail(3000), ctx)
        fetched = self._take(ctx, result, folder)
        fetched.note = hlsgaps.note(plan)
        return fetched

    @staticmethod
    async def _find_gaps(ctx: FetchContext, detail: str) -> hlsgaps.Plan:
        s, command = ctx.settings, ctx.job.command

        def checked(done: int, total: int) -> None:
            ctx.progress.set(done / total * 100)

        limit = asyncio.timeout(max(min(ctx.time_left(), CHECK_MINUTES * 60), 1))
        try:
            async with limit:
                return await hlsgaps.find_gaps(ctx.http, ctx.url, ctx.job.quality,
                                               lambda url: check_url(url, s.allow_private_urls),
                                               headers=ctx.headers_for, on_checked=checked)
        except hlsgaps.RepairError as e:
            # Not HLS (a page, DASH), an unsafe address, or not cuttable: no
            # repair, but the right reason.
            raise PermanentError(MISSING, f"{detail}\n\n{e}", command) from None
        except TimeoutError as e:
            if limit.expired():
                if ctx.time_left() <= 1:
                    raise PermanentError(f"took longer than {s.job_timeout // 60} minutes", detail, command) from None
                raise PermanentError(f"{MISSING}; looking up the pieces took longer than {CHECK_MINUTES} minutes",
                                     detail, command) from None
            # One request timed out. Its own detail only: the first run's
            # "HTTP Error 404" would make this look permanent.
            raise JobError("could not look up the missing pieces", mask(f"{type(e).__name__}: {e}"),
                           command) from None
        except (aiohttp.ClientError, OSError) as e:
            raise JobError("could not look up the missing pieces", mask(f"{type(e).__name__}: {e}"),
                           command) from None

    # ── output ──────────────────────────────────────────────────────
    @staticmethod
    def _on_line(ctx: FetchContext, line: str, phase: str = "Downloading", streams: dict | None = None) -> None:
        """yt-dlp fetches picture and sound one after the other (bv*+ba), each
        counted from 0. The second is counted on from the first one's size,
        so the bar doesn't jump back and the size is the whole file's."""
        streams = streams if streams is not None else _streams()
        if not line.startswith(_MARK):
            if line.startswith(_DESTINATION) and streams["total"]:
                streams["before"] = streams["total"]  # the next stream: count on from here
            elif line.startswith(_PROCESSING):
                ctx.progress.hold("Merging" if line.startswith("[Merger]") else "Processing", "processing")
            return
        info = json.loads(line[len(_MARK):])
        before = streams["before"]
        done = info.get("downloaded_bytes") or 0
        size = info.get("total_bytes") or info.get("total_bytes_estimate") or 0
        fragments, index = info.get("fragment_count") or 0, info.get("fragment_index") or 0
        if not size and fragments and index and done:
            size = done * fragments / index  # an estimate from the pieces so far
        if size:
            streams["total"] = int(before + size)
            percent = (before + done) / (before + size) * 100
        else:
            percent = index / fragments * 100 if fragments and not before else ctx.progress.percent
        p = ctx.progress
        p.phase, p.stage = phase, "downloading"
        p.done, p.total = int(before + done), streams["total"] if size else 0
        p.set(percent, info.get("speed") or 0, info.get("eta") or 0)  # speed: only yt-dlp's own field

    @staticmethod
    def _result(work_dir: Path) -> Path | None:
        skip = {".part", ".ytdl", ".json", ".vtt", ".srt", ".jpg", ".webp", ".png", ".txt"}
        files = [p for p in work_dir.glob("media*") if p.is_file() and p.suffix.lower() not in skip]
        return max(files, key=lambda p: p.stat().st_size, default=None)

    @staticmethod
    def _error(output: str, ctx: FetchContext) -> JobError:
        detail = mask(output)
        for needle, reason in _REASONS:
            if needle.search(output) if isinstance(needle, re.Pattern) else needle.lower() in output.lower():
                kind = (UnsupportedURL if needle == "Unsupported URL"
                        else PermanentError if needle is _PIECE_GONE else JobError)
                return kind(reason, detail, ctx.job.command)
        errors = [line for line in output.splitlines() if line.startswith("ERROR")]
        reason = re.sub(r"^ERROR:\s*(?:\[[^\]]+\]\s*)?", "", errors[-1]) if errors else "yt-dlp failed"
        return JobError(mask(reason)[:160], detail, ctx.job.command)


def _everything(result: proc.ProcResult) -> str:
    """All the output that is kept, lower-cased: the warnings that matter
    come early on stdout, the error at the end of stderr (tail() would show
    only stderr)."""
    return f"{result.err}\n{result.out}".lower()


def _refused(ctx: FetchContext, result: proc.ProcResult) -> bool:
    """YouTube's player API refuses this server's IP: only this message, only
    for YouTube links. A 403 on the video data itself, "Sign in to confirm"
    and other sites keep their usual handling, and a jar YouTube called "no
    longer valid" is that problem, not the address."""
    text = _everything(result)
    return is_youtube(ctx.url) and _REFUSED in text and _REJECTED not in text


def _cookie_error(ctx: FetchContext, result: proc.ProcResult) -> PermanentError | None:
    """A rejected jar or a sign-in wall (see _COOKIE_REASONS). A rejected jar
    is marked on the dashboard and in /cookies — only the jar this run got."""
    text = _everything(result)
    for needle, reason in _COOKIE_REASONS:
        if needle in text:
            if needle == _REJECTED:
                ctx.cookies_rejected()
            return PermanentError(reason, mask(result.tail(3000)), ctx.job.command)
    return None


def _start_over(work_dir: Path, folder: Path, playlists: dict[str, str]) -> None:
    """The first run's pieces and state files are numbered against the old
    playlist: resumed, they would fill a gap with the wrong piece. So they go,
    and the second run gets a folder of its own. The playlist copies are
    written only now: they hold signed addresses that expire."""
    for leftover in work_dir.glob("media*"):
        if leftover.is_file():
            leftover.unlink(missing_ok=True)
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True)
    for name, text in playlists.items():
        (folder / name).write_text(text, encoding="utf-8", newline="\n")
