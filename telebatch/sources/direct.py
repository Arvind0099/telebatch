"""Plain file links, downloaded with aiohttp: streamed, resumable, bounded."""
from __future__ import annotations

import asyncio
import re
from pathlib import Path
from urllib.parse import unquote, urljoin

import aiohttp

from telebatch.core.errors import JobError, PermanentError
from telebatch.core.models import Lane
from telebatch.core.variables import merge_headers
from telebatch.sources.base import AUDIO_EXT, DOC_EXT, VIDEO_EXT, FetchContext, Fetched, Source, extension
from telebatch.utils.aio import in_thread
from telebatch.utils.net import BlockedURL, check_url

CHUNK = 256 * 1024
MB = 1024 * 1024
MAX_REDIRECTS = 8
RESUMES = 5
_PERMANENT_STATUS = {400, 401, 403, 404, 405, 410, 451}

_TYPES = {"application/pdf": "pdf", "application/zip": "zip", "application/epub+zip": "epub",
          "video/mp4": "mp4", "video/webm": "webm", "video/x-matroska": "mkv", "audio/mpeg": "mp3",
          "audio/mp4": "m4a", "image/jpeg": "jpg", "image/png": "png", "text/plain": "txt", "text/csv": "csv"}


class DirectSource(Source):
    name = "direct"

    def score(self, url: str) -> int:
        return 80 if extension(url) in (DOC_EXT | VIDEO_EXT | AUDIO_EXT) else 5

    def lane(self, url: str) -> Lane:
        return Lane.LIGHT if extension(url) in DOC_EXT else Lane.HEAVY

    async def fetch(self, ctx: FetchContext) -> Fetched:
        ctx.progress.start("Downloading", stage="downloading")
        ctx.job.command = ""
        part = ctx.work_dir / "download.part"
        limit = ctx.settings.max_file_mb * MB  # live: read once for this file
        suffix, validator = "", {}  # validator: the ETag of what we have so far
        for attempt in range(RESUMES + 1):
            have = part.stat().st_size if part.exists() else 0
            try:
                suffix, total = await self._stream(ctx, part, have, limit, validator)
                size = part.stat().st_size
                if total and size < total:
                    raise aiohttp.ClientPayloadError(f"got {size} of {total} bytes")
                break
            except (TimeoutError, aiohttp.ClientPayloadError, aiohttp.ServerDisconnectedError, ConnectionResetError) as e:
                # The connection broke half-way: continue where it stopped,
                # as long as each try gets a little further.
                now = part.stat().st_size if part.exists() else 0
                if attempt == RESUMES or now <= have:
                    raise JobError("the connection kept breaking", f"{type(e).__name__}: {e}") from e
                await asyncio.sleep(1 + attempt)
        if not part.exists() or part.stat().st_size == 0:
            raise JobError("the server sent an empty file")
        target = ctx.target(suffix or "bin")
        part.replace(target)
        return Fetched(target)

    async def _stream(self, ctx: FetchContext, part: Path, have: int, limit: int,
                      validator: dict) -> tuple[str, int]:
        headers = {"Accept-Encoding": "identity"}  # sizes must mean the file, not a compressed stream
        if have:
            headers["Range"] = f"bytes={have}-"
            if validator.get("etag"):
                headers["If-Range"] = validator["etag"]  # changed meanwhile? then from the start
        timeout = aiohttp.ClientTimeout(total=None, connect=30, sock_read=min(ctx.settings.stall_timeout, 120))
        response = await self._open(ctx, headers, timeout)
        async with response:
            if response.status == 416 and have:
                return self._suffix(response, ctx.url), have
            if response.status in _PERMANENT_STATUS:
                raise PermanentError(f"the server answered {response.status} {response.reason or ''}".strip())
            if response.status not in (200, 206):
                raise JobError(f"the server answered {response.status} {response.reason or ''}".strip())
            content_type = (response.content_type or "").lower()
            if content_type == "text/html" and extension(ctx.url) not in ("html", "htm"):
                raise PermanentError("the link opens a web page, not a file")
            resumed = response.status == 206 and have > 0
            etag = response.headers.get("ETag", "")
            validator["etag"] = "" if etag.startswith("W/") else etag
            start = have if resumed else 0
            length = response.content_length or 0
            total = start + length if length else 0
            if limit and total > limit:
                raise PermanentError(f"larger than the limit of {limit // MB} MB")
            done = start
            # Plain file writes in 256 KB steps, moved off the event loop.
            handle = await in_thread(open, part, "ab" if resumed else "wb")
            try:
                async for chunk in response.content.iter_chunked(CHUNK):
                    await in_thread(handle.write, chunk)
                    done += len(chunk)
                    if limit and done > limit:
                        raise PermanentError(f"larger than the limit of {limit // MB} MB")
                    ctx.progress.update(done, total)
            finally:
                await in_thread(handle.close)
            return self._suffix(response, ctx.url), total

    async def _open(self, ctx: FetchContext, headers: dict, timeout) -> aiohttp.ClientResponse:
        """Follow redirects by hand so that every hop passes the guard, and
        gets the headers of variables for its own host only: a redirect to a
        host no variable lists loses them. The source's own headers win."""
        url = ctx.url
        for _ in range(MAX_REDIRECTS):
            try:
                check_url(url, ctx.settings.allow_private_urls)
            except BlockedURL as e:
                raise PermanentError(str(e)) from None
            hop = merge_headers(ctx.headers_for(url), headers)
            try:
                response = await ctx.http.get(url, headers=hop, timeout=timeout, allow_redirects=False)
            except aiohttp.ClientConnectorError as e:
                cause = getattr(e, "os_error", None) or e.__cause__ or e
                blocked = "private network" in str(cause)  # GuardedResolver's refusal
                kind = PermanentError if blocked else JobError
                raise kind("links to private networks are not allowed" if blocked
                           else "could not connect to the server", str(e)[:300]) from e
            except aiohttp.InvalidURL:
                raise PermanentError("not a valid link") from None
            if response.status in (301, 302, 303, 307, 308) and response.headers.get("Location"):
                url = urljoin(url, response.headers["Location"])
                response.release()
                continue
            return response
        raise PermanentError("too many redirects")

    @staticmethod
    def _suffix(response: aiohttp.ClientResponse, url: str) -> str:
        """The extension: from the URL, the suggested name, or the type."""
        known = DOC_EXT | VIDEO_EXT | AUDIO_EXT
        if extension(url) in known:
            return extension(url)
        match = re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)", response.headers.get("Content-Disposition", ""), re.I)
        if match:
            found = unquote(match.group(1)).strip().rsplit(".", 1)
            if len(found) == 2 and re.fullmatch(r"[A-Za-z0-9]{1,5}", found[1]):
                return found[1].lower()
        return _TYPES.get((response.content_type or "").lower(), "")
