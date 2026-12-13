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
"""
from __future__ import annotations

import json
import logging
import os
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from telebatch.core.errors import Deferred, JobError, PermanentError, UnsupportedURL
from telebatch.sources.base import FetchContext, Fetched, Source, canonical_url, extension
from telebatch.utils import proc
from telebatch.utils.aio import in_thread
from telebatch.utils.masking import mask
from telebatch.utils.net import BlockedURL, check_host

LOG = logging.getLogger("telebatch.sources.ytdlp")

_MARK = "tbprogress:"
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

# yt-dlp error text → what to tell the user
_REASONS = (
    ("Unsupported URL", "this link is not supported"),
    ("HTTP Error 403", "the server refused access (403)"),
    ("HTTP Error 404", "the video does not exist (404)"),
    ("Private video", "the video is private"),
    ("Video unavailable", "the video is unavailable"),
    ("Sign in to confirm", "the site wants a sign-in (the owner can set /cookies)"),
    ("login required", "the site wants a sign-in (the owner can set /cookies)"),
    ("DRM", "the video is DRM-protected, which is not supported"),
    ("No video formats found", "no playable video was found"),
    ("Requested format is not available", "that quality is not available"),
    ("No space left on device", "the server's disk is full"),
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

    def command(self, ctx: FetchContext, extra: Sequence[str] = ()) -> list[str]:
        s = ctx.settings
        argv = [
            sys.executable, "-m", "yt_dlp",
            "--ignore-config", "--no-playlist", "--no-color", "--newline", "--no-mtime",
            "--progress-template", f"download:{_MARK}%(progress)j",
            "--socket-timeout", "30", "--retries", "4", "--fragment-retries", "8",
            "--retry-sleep", "exp=1:20", "--concurrent-fragments", str(s.fragment_connections),
            # Without this a missing fragment is skipped silently and the
            # result is a video with holes.
            "--abort-on-unavailable-fragments",
            "-f", format_selector(ctx.job.quality),
            "-P", str(ctx.work_dir.resolve()), "-o", "media.%(ext)s",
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
        return [*argv, *extra, "--", ctx.url]  # "--": a link can never become an option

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
        ctx.progress.start("Downloading")
        extra = await in_thread(self.header_config, ctx.work_dir, ctx.headers_for())
        result = await ctx.run(self.command(ctx, extra), on_line=lambda line: self._on_line(ctx, line))
        if not result.ok and _refused(ctx, result):
            result = await self._server_refused(ctx, result, extra)
        if not result.ok:
            raise _cookie_error(ctx, result) or self._error(result.tail(3000), ctx)
        found = self._result(ctx.work_dir)
        if not found:
            if "File is larger than max-filesize" in result.out:
                raise PermanentError(f"larger than the limit of {ctx.settings.max_file_mb} MB")
            raise JobError("finished, but produced no file", mask(result.tail()), ctx.job.command)
        target = ctx.target(found.suffix)
        found.replace(target)
        return Fetched(target)

    async def _server_refused(self, ctx: FetchContext, result: proc.ProcResult,
                              extra: Sequence[str] = ()) -> proc.ProcResult:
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
            ctx.progress.start("Downloading")
            result = await ctx.run(self.command(ctx, extra), on_line=lambda line: self._on_line(ctx, line))
            if result.ok or not _refused(ctx, result):
                return result
        tail = mask(result.tail(600))
        if ctx.settings.block_wait_minutes <= 0:
            raise PermanentError(REFUSED_REASON, mask(result.tail(3000)), ctx.job.command)
        LOG.warning("%s goes back to the queue | %s", ctx.job.title, tail)
        reason = f"HTTP 403{' even with the cookies' if ctx.cookies_file else ''}: it blocks the server's IP, not your links"
        raise Deferred(HOLD_KEY, reason, tail, ctx.job.command, site="YouTube")

    @staticmethod
    def _on_line(ctx: FetchContext, line: str) -> None:
        if not line.startswith(_MARK):
            if line.startswith(("[Merger]", "[ExtractAudio]", "[VideoConvertor]", "[Fixup")):
                ctx.progress.phase = "Processing"
            return
        info = json.loads(line[len(_MARK):])
        done, total = info.get("downloaded_bytes") or 0, info.get("total_bytes") or info.get("total_bytes_estimate") or 0
        fragments, index = info.get("fragment_count") or 0, info.get("fragment_index") or 0
        percent = done / total * 100 if total else index / fragments * 100 if fragments else 0
        ctx.progress.phase = "Downloading"
        ctx.progress.done, ctx.progress.total = int(done), int(total)
        ctx.progress.set(percent, info.get("speed") or 0, info.get("eta") or 0)

    @staticmethod
    def _result(work_dir: Path) -> Path | None:
        skip = {".part", ".ytdl", ".json", ".vtt", ".srt", ".jpg", ".webp", ".png", ".txt"}
        files = [p for p in work_dir.glob("media*") if p.is_file() and p.suffix.lower() not in skip]
        return max(files, key=lambda p: p.stat().st_size, default=None)

    @staticmethod
    def _error(output: str, ctx: FetchContext) -> JobError:
        detail = mask(output)
        for needle, reason in _REASONS:
            if needle.lower() in output.lower():
                kind = UnsupportedURL if needle == "Unsupported URL" else JobError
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
