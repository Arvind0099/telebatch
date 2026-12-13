"""Streams and video pages through yt-dlp (about 1,800 sites).

yt-dlp runs as a child process: an hour of merging can't freeze the bot,
its memory is given back when it ends, and a cancel kills it at once.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from telebatch.core.errors import JobError, PermanentError, UnsupportedURL
from telebatch.sources.base import Fetched, FetchContext, Source, canonical_url, extension
from telebatch.utils.masking import mask
from telebatch.utils.net import BlockedURL, check_host

_MARK = "tbprogress:"
_YOUTUBE = re.compile(r"(?:^|\.)(?:youtube\.com|youtu\.be|youtube-nocookie\.com)$", re.I)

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

    def command(self, ctx: FetchContext) -> list[str]:
        s = ctx.settings
        argv = [
            sys.executable, "-m", "yt_dlp",
            "--ignore-config", "--no-playlist", "--no-color", "--newline", "--no-mtime",
            "--progress-template", f"download:{_MARK}%(progress)j",
            "--socket-timeout", "30", "--retries", "4", "--fragment-retries", "8",
            "--retry-sleep", "exp=1:20", "--concurrent-fragments", "4",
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
        if s.max_file_mb:
            argv += ["--max-filesize", f"{s.max_file_mb}M"]
        if ctx.cookies_file:
            argv += ["--cookies", str(ctx.cookies_file.resolve())]
        return [*argv, "--", ctx.url]  # "--": a link can never become an option

    async def fetch(self, ctx: FetchContext) -> Fetched:
        try:
            await check_host(ctx.url, ctx.settings.allow_private_urls)
        except BlockedURL as e:
            raise PermanentError(str(e)) from None
        ctx.progress.start("Downloading")
        result = await ctx.run(self.command(ctx), on_line=lambda line: self._on_line(ctx, line))
        if not result.ok:
            raise self._error(result.tail(3000), ctx)
        found = self._result(ctx.work_dir)
        if not found:
            if "File is larger than max-filesize" in result.out:
                raise PermanentError(f"larger than the limit of {ctx.settings.max_file_mb} MB")
            raise JobError("finished, but produced no file", mask(result.tail()), ctx.job.command)
        target = ctx.target(found.suffix)
        found.replace(target)
        return Fetched(target)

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
