"""What a source has to provide, and what it is given to work with."""
from __future__ import annotations

import hashlib
import re
import shlex
import sys
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import aiohttp

from telebatch.config import Settings
from telebatch.core.errors import JobError, PermanentError
from telebatch.core.live import Runtime
from telebatch.core.models import Job, Lane
from telebatch.core.variables import VarSpec
from telebatch.utils import proc
from telebatch.utils.masking import mask
from telebatch.utils.text import safe_name

VIDEO_EXT = frozenset("mp4 mkv webm mov m4v avi flv ts mpg mpeg 3gp wmv".split())
AUDIO_EXT = frozenset("mp3 m4a aac ogg opus flac wav".split())
DOC_EXT = frozenset("pdf doc docx ppt pptx xls xlsx odt ods odp txt csv md json xml epub mobi djvu "
                    "zip rar 7z tar gz tgz bz2 xz apk jpg jpeg png gif webp svg srt vtt".split())

# Query parameters that change on every visit but not what the link points to.
_VOLATILE = re.compile(r"^(?:utm_\w+|token|expires?|signature|sig|hmac|policy|key-pair-id|x-amz-\w[\w-]*|"
                       r"x-goog-\w[\w-]*|se|sp|sv|sr|st|fbclid|gclid)$", re.I)


def canonical_url(url: str) -> str:
    """The same file under a freshly signed link is still the same file."""
    parts = urlsplit(url)
    query = sorted((k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not _VOLATILE.match(k))
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path, urlencode(query), ""))


def extension(url: str) -> str:
    name = urlsplit(url).path.rsplit("/", 1)[-1].lower()
    return name.rsplit(".", 1)[-1] if "." in name else ""


def kind_of(path: Path) -> str:
    suffix = path.suffix.lower().lstrip(".")
    return "video" if suffix in VIDEO_EXT else "audio" if suffix in AUDIO_EXT else "document"


OUT_OF_MEMORY = "killed: the server ran out of memory (try fewer HEAVY_SLOTS or a lower quality)"


def killed_by_system(code: int, timed_out: str = "", platform: str = sys.platform) -> bool:
    """SIGKILL that we did not send: the kernel's out-of-memory killer or a
    memory guard. Our own timeout sets `timed_out`, and a cancel never gets
    here. Trying again at once hits the same wall, and on a small server it
    can take the bot down with it."""
    return platform != "win32" and not timed_out and code in (-9, 137)


@dataclass
class Fetched:
    path: Path
    kind: str = ""  # "video" | "audio" | "document"; empty = by file extension
    note: str = ""  # something people should know about the file (pieces left out …)

    def __post_init__(self) -> None:
        self.kind = self.kind or kind_of(self.path)


@dataclass
class FetchContext:
    """Handed to Source.fetch(). Write only inside `work_dir`: it belongs to
    this job alone and is deleted afterwards, whatever happens."""
    job: Job
    work_dir: Path
    settings: Settings | Runtime  # live: read a value when you use it, never keep it
    http: aiohttp.ClientSession
    cookies_file: Path | None = None
    filled_url: str = ""          # job.url with its {{NAME}}s filled in (the scheduler does that)
    variables: Any = None         # the bot's Variables (core/variables.py), or None
    # Call when the site says the cookies were refused ("no longer valid"):
    # the dashboard and /cookies then say so. Only for the jar this job got.
    cookies_rejected: Callable[[], None] = field(default=lambda: None, repr=False)
    started: float = field(default_factory=time.monotonic)

    def time_left(self) -> float:
        """Seconds left of this attempt's JOB_TIMEOUT, for sources that run
        more than one program."""
        return self.settings.job_timeout - (time.monotonic() - self.started)

    @property
    def url(self) -> str:
        """The link to download. Unlike job.url (which keeps its {{NAME}}
        placeholders and is what is stored and shown) it may hold secret
        values: don't log it yourself; ctx.run() masks the command."""
        return self.filled_url or self.job.url

    def headers_for(self, url: str | None = None) -> dict[str, str]:
        """The headers variables add for this user's request to `url`
        (default: ctx.url). Empty for hosts no variable lists. Your own
        headers should win: merge them last (variables.merge_headers)."""
        if self.variables is None:
            return {}
        return self.variables.headers_for(self.job.user_id, url or self.url)

    def var(self, name: str) -> str:
        """A variable's value for this job's user (their own, else the shared
        one); "" when it is not set. Declare it in Source.variables."""
        return self.variables.get(self.job.user_id, name) if self.variables is not None else ""

    @property
    def progress(self):
        return self.job.progress

    def target(self, ext: str) -> Path:
        """A clean file name for the result."""
        return self.work_dir / f"{safe_name(self.job.title, limit=100)}.{ext.lstrip('.')}"

    async def run(self, argv: Sequence[str], on_line: Callable[[str], None] | None = None,
                  timeout: float | None = None) -> proc.ProcResult:
        """Run a program for this job: timeouts, live output and a clean kill
        on cancel are taken care of. The (masked) command and, on failure,
        the last output end up in the failure log. `timeout` shortens the
        limit of this one run; JOB_TIMEOUT is always the most."""
        self.job.command = mask(shlex.join(argv))
        # Live settings: read once, so the limit and its message agree.
        job_timeout, stall = self.settings.job_timeout, self.settings.stall_timeout
        limit = min(timeout, job_timeout) if timeout else job_timeout
        result = await proc.run(argv, on_line=on_line, timeout=limit, stall=stall, cwd=str(self.work_dir))
        if result.timed_out == "total":
            # The whole attempt's time is used up: name JOB_TIMEOUT, not what was left of it.
            spent = timeout is None or self.time_left() <= 1
            minutes = max(1, round((job_timeout if spent else limit) / 60))
            raise PermanentError(f"took longer than {minutes} minutes", mask(result.tail()), self.job.command)
        if result.timed_out == "stall":
            raise JobError(f"no progress for {stall}s", mask(result.tail()), self.job.command)
        if killed_by_system(result.code, result.timed_out):
            raise PermanentError(OUT_OF_MEMORY, mask(result.tail()), self.job.command)
        return result


class Source(ABC):
    """Subclass, set `name`, implement `score` and `fetch`."""

    name: str = ""
    # Values this source needs (a site token, an API key), set by the owner on
    # the dashboard or with /sharedvar and read with ctx.var(NAME).
    variables: tuple[VarSpec, ...] = ()

    @abstractmethod
    def score(self, url: str) -> int:
        """0 = not mine. Otherwise the best score gets the link: 90+ for "made
        for this site", about 50 for "generic", 1-10 for "last resort"."""

    @abstractmethod
    async def fetch(self, ctx: FetchContext) -> Fetched:
        """Download into ctx.work_dir. Raise JobError / PermanentError with a
        reason people understand, or UnsupportedURL to let the next source try."""

    def lane(self, url: str) -> Lane:
        return Lane.HEAVY

    def identity(self, url: str) -> str:
        """Two links with the same identity are the same file. Override when
        the site has a stable id (a video id, for example)."""
        return canonical_url(url)

    def hold_key(self, url: str) -> str:
        """Links with the same key wait together while their site refuses
        this server (fetch raised Deferred with that key). "" = never held."""
        return ""

    def file_id(self, url: str) -> str:
        return hashlib.sha256(self.identity(url).encode()).hexdigest()[:40]
