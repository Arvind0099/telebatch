"""Puts the pieces together and runs them, from start to clean stop."""
from __future__ import annotations

import asyncio
import base64
import logging
import os
import shutil
import signal
import sys
import time
from collections.abc import Callable
from html import escape
from pathlib import Path

from telebatch import __version__
from telebatch.bot.access import Access
from telebatch.config import Settings
from telebatch.core.models import Run
from telebatch.core.scheduler import Scheduler
from telebatch.db.sqlite import Database
from telebatch.db.store import Store, restore_if_empty
from telebatch.db.sync import SyncEngine
from telebatch.log import LogSystem
from telebatch.sources import Registry
from telebatch.storage.local import LocalStorage
from telebatch.storage.telegram import TelegramStorage
from telebatch.utils import clock
from telebatch.utils.cache import TTLCache
from telebatch.utils.masking import Masker
from telebatch.utils.net import make_session
from telebatch.utils.system import snapshot

LOG = logging.getLogger("telebatch")

DEFAULT_OPTIONS = {"quality": "720", "force": False, "caption": ""}
LOOP_NOTE = ""  # why uvloop is not used, set by main()


class App:
    def __init__(self, settings: Settings, remote=None):
        clock.set_zone(settings.timezone)  # first: every log line uses it
        self.settings = settings
        self.logs = LogSystem(settings.data_dir, settings.log_level, Masker(settings.secrets()))
        self.db = Database(settings.db_path)
        if remote is None and settings.mongo_uri:
            from telebatch.db.remote import MongoRemote
            remote = MongoRemote(settings.mongo_uri, settings.mongo_db)
        self.sync = SyncEngine(self.db, remote)
        self.store = Store(self.db, self.sync)
        self.access = Access(settings, self.store)
        self.sources = Registry.discover(settings.plugins_dir)
        self.client = None
        self.reporter = None
        self.storage = None
        self.scheduler: Scheduler | None = None
        self.web = None
        self.ready = False

        self.pending = TTLCache(ttl=1800, size=200)      # batches waiting for "Start"
        self.last_query = TTLCache(ttl=3600, size=500)   # /files search per user
        self.deliveries: dict[int, asyncio.Task] = {}
        self._system = TTLCache(ttl=2.0)
        self._http = None
        self._stop = asyncio.Event()
        self._restart = False
        self._jobs: list[asyncio.Task] = []

    # ── start ───────────────────────────────────────────────────────
    async def start(self) -> None:
        LOG.info("TeleBatch %s starting%s", __version__, " (demo: no Telegram)" if self.settings.demo else "")
        loop = type(asyncio.get_running_loop())
        LOG.info("Event loop: %s.%s%s", loop.__module__, loop.__qualname__, f" ({LOOP_NOTE})" if LOOP_NOTE else "")
        LOG.info("Times are shown in %s (%s, %s)", clock.name(), clock.label(), clock.offset())
        for tool in ("ffmpeg", "ffprobe"):
            if not shutil.which(tool):
                LOG.warning("%s is not installed: merging, thumbnails and splitting will not work", tool)
        # The web server first: hosting platforms want an open port quickly.
        from telebatch.web.server import WebServer
        self.web = WebServer(self)
        await self.web.start()

        if self.settings.demo:
            self.storage = LocalStorage(self.settings.data_dir / "storage")
        else:
            from telebatch.bot import client
            self.client = client.make_client(self.settings)
            await self.client.start()
            await client.check_storage(self)
            self.storage = TelegramStorage(self.client, self.settings, self.user_options)

        incoming = self.settings.data_dir / "restore.db.gz"
        if await restore_if_empty(self.settings.db_path, lambda: self.storage.newest_backup(incoming)):
            LOG.info("New disk: the library was restored from the newest backup")
        await asyncio.to_thread(incoming.unlink, True)
        await self.db.open()
        await self.sync.start()

        self._http = make_session(self.settings.allow_private_urls)
        self.scheduler = Scheduler(self.settings, self.store, self.sources, self.storage, self._http, self.cookies_for)
        await self.scheduler.start()
        if self.client:
            from telebatch.bot import client
            from telebatch.bot.reporter import Reporter
            self.reporter = Reporter(self)
            self.scheduler.on_finished.append(self.reporter.finished)
            self.reporter.start()
            client.register(self)
            await client.publish_commands(self)
        self.ready = True
        LOG.info("Ready")
        self._jobs.append(asyncio.create_task(self._daily(), name="daily"))
        if self.settings.auto_resume:
            self._jobs.append(asyncio.create_task(self._auto_resume(), name="resume"))

    async def _auto_resume(self) -> None:
        try:
            await self.resume()
        except Exception:
            LOG.exception("Resuming failed; /resume tries again")

    async def resume(self) -> int:
        if self.scheduler.runs:  # their jobs are in the same table
            return 0
        runs = await self.scheduler.resume()
        for run in runs:
            await self.announce(run, f"▶️ Continuing <b>{escape(run.name)}</b>: {run.open} file(s) left…")
        return len(runs)

    async def announce(self, run: Run, text: str) -> None:
        if self.reporter:
            await self.reporter.announce(run, text)

    # ── run until told to stop ──────────────────────────────────────
    def request_stop(self, restart: bool = False) -> None:
        self._restart = self._restart or restart
        self._stop.set()

    async def run(self) -> bool:
        """Returns True if a restart was asked for."""
        loop = asyncio.get_running_loop()
        for name in ("SIGTERM", "SIGINT"):
            try:
                loop.add_signal_handler(getattr(signal, name), self.request_stop)
            except (NotImplementedError, AttributeError):  # Windows: Ctrl+C raises instead
                pass
        try:
            await self.start()
            await self._stop.wait()
        finally:
            await self.stop()
        return self._restart

    async def stop(self) -> None:
        """Every step on its own: one that fails doesn't keep the rest."""
        self.ready = False
        LOG.info("Stopping")
        for task in [*self._jobs, *self.deliveries.values()]:
            task.cancel()
        await asyncio.gather(*self._jobs, *self.deliveries.values(), return_exceptions=True)
        steps = [("scheduler", self.scheduler and self.scheduler.stop), ("reporter", self.reporter and self.reporter.stop),
                 ("sync", self.sync.stop), ("database", self.db.close), ("http", self._http and self._http.close),
                 ("web", self.web and self.web.stop),
                 ("telegram", self.client and self.client.is_connected and self.client.stop)]
        for name, step in steps:
            if not step:
                continue
            try:
                async with asyncio.timeout(20):
                    await step()
            except Exception as e:
                LOG.warning("Stopping %s: %s: %s", name, type(e).__name__, e)
        LOG.info("Stopped")
        self.logs.stop()

    # ── services used by the bot and the dashboard ──────────────────
    async def user_options(self, user_id: int) -> dict:
        options = {**DEFAULT_OPTIONS, **(await self.store.get(f"user:{user_id}", {})), "thumb": ""}
        path = self.thumb_path(user_id)
        if not await asyncio.to_thread(path.exists):
            stored = await self.store.get(f"thumb:{user_id}")
            if not stored:
                return options
            await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
            await asyncio.to_thread(path.write_bytes, base64.b64decode(stored))
        options["thumb"] = str(path)
        return options

    async def save_user_options(self, user_id: int, **changes) -> None:
        options = await self.store.get(f"user:{user_id}", {})
        if any(options.get(k) != v for k, v in changes.items()):
            await self.store.set(f"user:{user_id}", {**options, **changes})

    def thumb_path(self, user_id: int) -> Path:
        return self.settings.data_dir / "thumbs" / f"{user_id}.jpg"

    async def cookies_for(self, work_dir: Path) -> Path | None:
        """A private copy for one job: yt-dlp writes its cookie file back,
        and two downloads sharing one would corrupt it."""
        text = await self.store.get("secret:cookies")
        if not text:
            return None
        path = work_dir / ".cookies.txt"
        await asyncio.to_thread(path.write_text, text, "utf-8")
        return path

    async def system(self) -> dict:
        return await self._system.get_or("s", lambda: asyncio.to_thread(
            snapshot, self.settings.data_dir, self.settings.db_path))

    async def backup(self) -> tuple[str, int]:
        name = f"telebatch-{clock.fmt(None, '%Y%m%d-%H%M%S')}.db.gz"
        path = self.settings.data_dir / name
        try:
            await self.store.make_backup(path)
            totals = await self.store.totals()
            size = (await asyncio.to_thread(path.stat)).st_size
            link = await self.storage.put_backup(path, f"{totals['batches']:,} batches, {totals['items']:,} files")
        finally:
            await asyncio.to_thread(path.unlink, True)
        await self.store.set("backup:last", {"ts": time.time(), "size": size, "link": link, "items": totals["items"]})
        LOG.info("Backup stored (%d bytes)", size)
        return link, size

    async def _daily(self) -> None:
        """Automatic backup and housekeeping. Checks often, so a bot that is
        restarted every day still backs up on time."""
        while True:
            await asyncio.sleep(600)
            try:
                last = (await self.store.get("backup:last", {})).get("ts", 0)
                hours = self.settings.backup_hours
                if hours and time.time() - last >= hours * 3600 and (await self.store.totals())["items"]:
                    await self.store.housekeeping()
                    await self.backup()
            except Exception:
                LOG.exception("Automatic backup failed")


def loop_factory() -> tuple[Callable[[], asyncio.AbstractEventLoop] | None, str]:
    """uvloop where it runs, else asyncio's own loop, and why. Through
    asyncio.Runner: the event-loop policy route (uvloop.install) is
    deprecated. The choice is logged at start, so a missing uvloop shows."""
    if sys.platform == "win32":
        return None, "uvloop does not run on Windows"
    try:
        import uvloop
    except ImportError as e:
        return None, f"uvloop not available: {e}"
    return uvloop.new_event_loop, ""


def main(settings: Settings) -> None:
    global LOOP_NOTE
    factory, LOOP_NOTE = loop_factory()

    async def run() -> bool:
        return await App(settings).run()
    try:
        with asyncio.Runner(loop_factory=factory) as runner:
            restart = runner.run(run())
    except KeyboardInterrupt:
        return
    if restart:
        os.execv(sys.executable, [sys.executable, "-m", "telebatch", *sys.argv[1:]])
