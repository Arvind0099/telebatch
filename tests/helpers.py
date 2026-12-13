"""A complete bot core on fakes: real database, real scheduler, pretend
downloads and uploads."""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from collections import Counter
from dataclasses import replace
from pathlib import Path

from telebatch.config import Settings
from telebatch.core.errors import JobError, PermanentError
from telebatch.core.models import Item, Lane, Part
from telebatch.core.scheduler import Scheduler
from telebatch.db.sqlite import Database
from telebatch.db.store import Store
from telebatch.db.sync import SyncEngine
from telebatch.sources import FetchContext, Fetched, Registry, Source

SETTINGS = Settings(heavy_slots=2, light_slots=4, upload_slots=2, ready_limit=20, attempts=2,
                    job_timeout=30, stall_timeout=10, allow_private_urls=True)


class FakeSource(Source):
    """http://x/<name>[.pdf]  —  names with "fail" / "flaky" / "gone" misbehave."""
    name = "fake"

    def __init__(self, delay: float = 0.002):
        self.delay = delay
        self.started: list[str] = []
        self.calls: Counter = Counter()
        self.now = Counter()
        self.peak = Counter()

    def score(self, url: str) -> int:
        return 50

    def lane(self, url: str) -> Lane:
        return Lane.LIGHT if url.endswith(".pdf") else Lane.HEAVY

    async def fetch(self, ctx: FetchContext) -> Fetched:
        self.calls[ctx.url] += 1
        self.started.append(ctx.url)
        lane = ctx.job.lane
        self.now[lane] += 1
        self.peak[lane] = max(self.peak[lane], self.now[lane])
        ctx.progress.start("Downloading")
        try:
            await asyncio.sleep(self.delay if lane is Lane.HEAVY else min(self.delay, 0.002))
            if "gone" in ctx.url:
                raise PermanentError("HTTP Error 404")
            if "fail" in ctx.url or ("flaky" in ctx.url and self.calls[ctx.url] == 1):
                raise JobError("network hiccup", "detail --password hunter22")
            target = ctx.target("pdf" if lane is Lane.LIGHT else "mp4")
            target.write_bytes(ctx.url.encode())
            return Fetched(target)
        finally:
            self.now[lane] -= 1


class FakeStorage:
    name = "fake"

    def __init__(self, delay: float = 0.001):
        self.delay = delay
        self.uploaded: list[str] = []
        self.now = self.peak = 0
        self.fail = False

    async def upload(self, job, fetched, work_dir):
        assert fetched.path.exists() and work_dir in fetched.path.parents
        self.now += 1
        self.peak = max(self.peak, self.now)
        try:
            await asyncio.sleep(self.delay)
            if self.fail:
                raise JobError("Telegram said no")
            self.uploaded.append(job.url)
            return [Part(-1001, len(self.uploaded), f"https://t.me/c/1/{len(self.uploaded)}", fetched.path.stat().st_size)]
        finally:
            self.now -= 1


class Core:
    """One running process. Two of them on one folder = a restart."""

    def __init__(self, folder: Path, *, source=None, storage=None, remote=None, **changes):
        self.settings = replace(SETTINGS, data_dir=folder, **changes)
        self.db = Database(self.settings.db_path)
        self.sync = SyncEngine(self.db, remote)
        self.store = Store(self.db, self.sync)
        self.source, self.storage = source or FakeSource(), storage or FakeStorage()
        self.scheduler = Scheduler(self.settings, self.store, Registry([self.source]), self.storage, http=None)
        self.done = []

        async def finished(run):
            self.done.append(run)
        self.scheduler.on_finished.append(finished)

    async def __aenter__(self):
        await self.db.open()
        await self.sync.start()
        await self.scheduler.start()
        return self

    async def __aexit__(self, *exc):
        await self.scheduler.stop()
        await self.sync.stop()
        await self.db.close()

    async def kill(self):
        """The process dies: nothing is released, nothing is cleaned up."""
        s = self.scheduler
        s._stopping = True
        for task in [*s._tasks.values(), *s._admitting, *([s._loop_task] if s._loop_task else [])]:
            task.cancel()
        await asyncio.sleep(0.05)
        if self.sync._task:
            self.sync._task.cancel()
        await self.db.close()

    async def idle(self, timeout: float = 20):
        async with asyncio.timeout(timeout):
            while self.scheduler.runs or self.scheduler._background:
                await asyncio.sleep(0.005)


def links(*names: str) -> list[Item]:
    return [Item(i, f"Title {n}", f"http://x/{n}") for i, n in enumerate(names, start=1)]


class CoreTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)  # unittest turns it on; it is 20x slower

    def setUp(self):
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def core(self, **kwargs) -> Core:
        return Core(kwargs.pop("folder", self.folder / "data"), **kwargs)

    async def wait_for(self, condition, timeout: float = 10):
        async with asyncio.timeout(timeout):
            while not condition():
                await asyncio.sleep(0.002)
