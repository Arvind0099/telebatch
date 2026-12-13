"""Puts the pieces together and runs them, from start to clean stop."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from html import escape
from pathlib import Path

from telebatch import __version__, cookies
from telebatch.bot.access import Access
from telebatch.config import SLOT_KEYS, Settings, live_specs
from telebatch.core.apibatches import ApiBatches
from telebatch.core.live import KV_PREFIX, LiveSettings, Runtime
from telebatch.core.models import Run
from telebatch.core.scheduler import Scheduler
from telebatch.core.variables import Variables
from telebatch.db.apitables import ApiTables
from telebatch.db.integrity import RepairFailed, RepairSkipped, has_library
from telebatch.db.sqlite import Database
from telebatch.db.store import Store, StoreError, restore_library
from telebatch.db.sync import SyncEngine
from telebatch.log import LogSystem
from telebatch.postprocess import Pipeline, options, pdfmark
from telebatch.sources import Registry
from telebatch.storage import thumbs
from telebatch.storage.local import LocalStorage
from telebatch.storage.telegram import TelegramStorage
from telebatch.utils import clock, host, jsruntime, masking, winjob
from telebatch.utils.aio import in_thread
from telebatch.utils.cache import TTLCache
from telebatch.utils.net import make_session
from telebatch.utils.system import dyno_clock, platform_started, snapshot
from telebatch.utils.text import clip
from telebatch.web.apikeys import ApiKeys

LOG = logging.getLogger("telebatch")

DEFAULT_OPTIONS = {"quality": "720", "force": False, "caption": ""}
LOOP_NOTE = ""  # why uvloop is not used, set by main()
CHILDREN_NOTE = ""  # Windows: why child programs could outlive a hard stop, set by main()
RESTART_EXIT = 3  # Windows, under deploy/windows/start.ps1: "start me again now"


class App:
    def __init__(self, settings: Settings, remote=None):
        clock.set_zone(settings.timezone)  # first: every log line uses it
        self.env = settings                                   # the environment (frozen)
        self.live = LiveSettings(live_specs(settings))        # /control and the Settings page
        self.settings = Runtime(settings, self.live)          # what the code reads: live over env
        # One masker for log lines, job commands, failures and API answers.
        masking.mask.set_secrets(settings.secrets())
        self.logs = LogSystem(settings.data_dir, settings.log_level, masking.mask)
        self.db = Database(settings.db_path)
        if remote is None and settings.mongo_uri:
            from telebatch.db.remote import MongoRemote
            remote = MongoRemote(settings.mongo_uri, settings.mongo_db)
        self.sync = SyncEngine(self.db, remote)
        self.store = Store(self.db, self.sync)
        self.cookies = cookies.CookieJar(self.store, js_runtimes=settings.js_runtimes)
        self.access = Access(settings, self.store)
        # Changed settings are kv rows: MongoDB and the backups carry them.
        self.live.attach_store(lambda: self.store.items(KV_PREFIX, strip=True),
                               lambda key, value: self.store.set(KV_PREFIX + key, value),
                               lambda key: self.store.unset(KV_PREFIX + key))
        self.sync.on_merged.append(self.live.reload)  # a pull or /restore brought rows in
        self.live.on_change(SLOT_KEYS, lambda _: self.scheduler and self.scheduler.wake())
        self.live.on_change("log_level", lambda level: logging.getLogger().setLevel(level))
        self.live.on_change("timezone", clock.set_zone)
        self.api_tables = ApiTables(self.store)
        self.apikeys = ApiKeys(settings, self.api_tables, self.access)
        self.apibatches: ApiBatches | None = None
        # Set once the saved queue was resumed (or that was skipped): the
        # batch API waits for it, see _open_api.
        self.resumed = asyncio.Event()
        self.sources = Registry.discover(settings.plugins_dir)
        self.variables = Variables(self.store)
        self.variables.declare(self.sources.declared())
        masking.mask.add_redactor(self.variables.redact)
        # From the plugin files the sources loaded: each runs once.
        self.processors = Pipeline.discover(self.sources.plugin_modules, self.postprocess_options)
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
        self._alerted: set[str] = set()  # owner alerts, once per kind per process
        self.db.on_damage.append(self._on_damage)
        self.store.on_rescue.append(self._on_rescue)

    # ── start ───────────────────────────────────────────────────────
    async def start(self) -> None:
        LOG.info("TeleBatch %s starting%s", __version__, " (demo: no Telegram)" if self.settings.demo else "")
        loop = type(asyncio.get_running_loop())
        LOG.info("Event loop: %s.%s%s", loop.__module__, loop.__qualname__, f" ({LOOP_NOTE})" if LOOP_NOTE else "")
        if CHILDREN_NOTE:
            LOG.warning("Programs started by TeleBatch may outlive a hard stop: %s", CHILDREN_NOTE)
        for tool in ("ffmpeg", "ffprobe"):
            if not shutil.which(tool):
                LOG.warning("%s is not installed: merging, thumbnails and splitting will not work", tool)
        # The web server first: hosting platforms want an open port quickly.
        from telebatch.web.server import WebServer
        self.web = WebServer(self)
        await self.web.start()
        for hint in host.hints(self.settings):
            if hint.serious:
                LOG.warning("%s", hint.text)
        await self._log_youtube_tools()

        if self.settings.demo:
            self.storage = LocalStorage(self.settings.data_dir / "storage")
        else:
            from telebatch.bot import client
            self.client = client.make_client(self.settings)
            await self.client.start()
            # Handlers at once: until `ready`, every dispatcher answers "starting"
            # instead of Telegram's updates of a long boot (restore, repair) being lost.
            client.register(self)
            await client.check_storage(self)
            self.storage = TelegramStorage(self.client, self.settings, self.user_options)

        # Nothing has the library open yet (Database refuses until open()):
        # check it, or restore a fresh disk, then open it.
        remember = await self._prepare_library()
        await self.db.open()
        await self.live.load()  # before anything reads a limit
        for note in self.live.overridden(self.env.explicit):
            LOG.warning(note)
        LOG.info("Times are shown in %s (%s, %s)", clock.name(), clock.label(), clock.offset())
        for key, value in remember.items():
            await self.store.meta_set(key, value)
        await self.sync.start()
        if "restore_pending" not in remember and await self.store.meta_get("restore_pending"):
            await self._retry_restore()
        await self.store.replay_rescue()  # before anything is resumed: no upload twice
        self._jobs.append(asyncio.create_task(self.variables.load(), name="variables"))

        self._http = make_session(self.settings.allow_private_urls)
        self.scheduler = Scheduler(self.settings, self.store, self.sources, self.storage, self._http, self.cookies_for,
                                   variables=self.variables, processors=self.processors)
        self.scheduler.on_hold.append(self.tell_hold)
        self._check_watermark()
        await self.scheduler.start()
        self.apibatches = ApiBatches(self)
        self.scheduler.on_finished.append(self.apibatches.finished)
        if self.client:
            from telebatch.bot import client
            from telebatch.bot.reporter import Reporter
            self.reporter = Reporter(self)
            self.scheduler.on_finished.append(self.reporter.finished)
            self.reporter.start()
            await client.publish_commands(self)
        self.ready = True
        LOG.info("Ready")
        self._jobs.append(asyncio.create_task(self._daily(), name="daily"))
        if self.settings.auto_resume:
            self._jobs.append(asyncio.create_task(self._auto_resume(), name="resume"))
        else:
            self._jobs.append(asyncio.create_task(self._open_api(), name="api"))

    async def _auto_resume(self) -> None:
        try:
            await self.resume()
        except Exception:
            LOG.exception("Resuming failed; /resume tries again")
        await self._open_api()

    async def _open_api(self) -> None:
        """The batch API answers 503 until now: after the resume step and
        after the API batches that ended while the bot was down are settled.
        A program asking right after a restart then sees its batch running
        again, never "paused" for a moment or wrongly "interrupted"."""
        try:
            await self.apibatches.reconcile()
        except Exception:
            LOG.exception("Checking the API batches after the start failed")
        self.resumed.set()

    async def resume(self) -> int:
        """Continue what earlier processes left. Works while batches of this
        one run: the queue rows know which process they belong to."""
        runs = await self.scheduler.resume()
        for run in runs:
            await self.announce(run, f"▶️ Continuing <b>{escape(run.name)}</b>: {run.open} file(s) left…")
        return len(runs)

    async def announce(self, run: Run, text: str) -> None:
        if self.reporter:
            await self.reporter.announce(run, text)

    async def _log_youtube_tools(self) -> None:
        """What yt-dlp has for YouTube's challenges: the solver scripts and a
        JavaScript runtime (utils/jsruntime.py, asked once for its version).
        Only a hint: never a reason not to start."""
        setting = self.settings.js_runtimes
        try:
            runtimes = await jsruntime.probe()
            found = await asyncio.to_thread(cookies.tools, setting)  # reads the disk
        except Exception as e:
            LOG.warning("yt-dlp's tools for YouTube not checked: %s", type(e).__name__)
            return
        LOG.log(logging.WARNING if cookies.tools_missing(found) else logging.INFO, "%s", cookies.tools_line(found))
        ok, text = jsruntime.summary(setting, runtimes)
        if not ok:  # why: none installed, too old, JS_RUNTIMES=none, an old yt-dlp
            LOG.warning("%s", text)

    # ── the library file ────────────────────────────────────────────
    async def _prepare_library(self) -> dict[str, str]:
        """Before the database is opened: check (and repair) an existing
        file, or restore a fresh disk from the newest backup. Never stops the
        boot. → meta values to write once the database is open."""
        path, remember = self.settings.db_path, {}
        incoming = self.settings.data_dir / "restore.db.gz"
        exists = await in_thread(has_library, path)
        if exists and self.settings.db_check:
            try:
                note = await self.db.repair()
            except RepairSkipped as e:
                LOG.error("%s. Free some disk, then /restart", e)
                self.db.damaged = str(e)
                await self.alert_owners("repair", f"⚠️ <b>Library file damaged</b>\n\n{escape(_sentence(e))} "
                                                  "Free some disk space, then /restart.")
            except RepairFailed as e:
                LOG.error("%s; starting from the newest backup", e)
                await self.alert_owners("repair", f"⚠️ <b>Library file damaged</b>\n\n{escape(_sentence(e))} "
                                                  "The bot starts from the newest backup instead.")
                exists = False
            except Exception as e:
                LOG.warning("The library file could not be checked (%s: %s); it is used as it is", type(e).__name__, e)
            else:
                if note:
                    LOG.warning("The library file %s", note)
                    remember["last_repair"] = json.dumps({"ts": time.time(), "note": f"The library file {note}."})
                    await self.alert_owners("repair", f"🛠 <b>Library file repaired at start</b>\n\nIt {escape(note)}.")
        if not exists:
            result = await restore_library(self.db, lambda: self.storage.newest_backup(incoming))
            if result.state == "restored":
                LOG.info("New disk: the library was restored from the newest backup (%s)", result.note)
            elif result.state == "salvaged":
                LOG.warning("New disk: the newest backup %s", result.note)
                remember["last_repair"] = json.dumps({"ts": time.time(), "note": f"The restored backup {result.note}."})
                await self.alert_owners("restore", f"🛠 <b>The newest backup was damaged</b>\n\nIt {escape(result.note)}.")
            elif result.state == "failed":
                LOG.error("The backup could not be restored (%s); starting with an empty library%s. Automatic "
                          "backups are paused until a /restore works", result.reason,
                          f", the file is kept as {result.kept}" if result.kept else "")
                remember["restore_pending"] = result.reason
                refill = " MongoDB fills it again." if self.sync.enabled else ""
                await self.alert_owners("restore", f"⚠️ <b>The backup could not be restored</b> "
                                                   f"({escape(result.reason)}).\n\nThe bot started with an empty "
                                                   f"library.{refill} Automatic backups are paused, so the good backup "
                                                   f"stays pinned: reply to it with /restore, or /backup force.")
        await in_thread(incoming.unlink, True)
        return remember

    async def _retry_restore(self) -> None:
        """A restore failed at an earlier start and the disk was kept: try the
        newest backup again. Merging only adds; success ends the pause."""
        incoming = self.settings.data_dir / "restore.db.gz"
        try:
            found = await self.storage.newest_backup(incoming)
            if not found:
                await self.store.meta_set("restore_pending", None)
                LOG.info("A restore was pending, but no backup is pinned any more: backups go on")
                return
            counts = await self.store.merge_backup(found)
            LOG.info("The pending restore worked: %s",
                     ", ".join(f"{n:,} {t}" for t, n in counts.items() if n) or "nothing new")
        except Exception as e:
            LOG.warning("The pending restore failed again: %s: %s", type(e).__name__, e)
        finally:
            await in_thread(incoming.unlink, True)

    async def alert_owners(self, key: str, text: str) -> None:
        """A message to the owners, once per kind per process. Never raises."""
        if key in self._alerted:
            return
        self._alerted.add(key)
        if not self.client:
            return
        for user_id in self.settings.owner_ids:
            try:
                async with asyncio.timeout(15):
                    await self.client.send_message(user_id, text)
            except Exception as e:  # e.g. an owner who never opened the bot
                LOG.info("Could not alert %s: %s", user_id, type(e).__name__)

    def _alert_later(self, key: str, text: str) -> None:
        if key not in self._alerted:
            self._jobs.append(asyncio.create_task(self.alert_owners(key, text), name=f"alert-{key}"))

    def _on_damage(self, reason: str) -> None:
        self._alert_later("damaged", f"⚠️ <b>The library file is damaged</b> ({escape(clip(reason, 200))}).\n\n"
                                     "Uploads are kept in a rescue journal meanwhile. /restart repairs the file; "
                                     "don't /backup before.")

    def _on_rescue(self, where: str) -> None:
        self._alert_later("rescue", f"⚠️ <b>An upload could not be written to the library.</b>\n\nIt is kept in "
                                    f"{escape(where)} and written into the library at the next start. The details "
                                    "are in the log.")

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
        if self.web:
            self.web.closing.set()  # end the event streams before the database closes under them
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
        masking.mask.remove_redactor(self.variables.redact)

    # ── services used by the bot and the dashboard ──────────────────
    async def user_options(self, user_id: int) -> dict:
        options = {**DEFAULT_OPTIONS, **(await self.store.get(f"user:{user_id}", {})), "thumb": ""}
        options["default_thumbs"] = {kind: str(await self.default_thumb(kind) or "") for kind in thumbs.KINDS}
        path = self.thumb_path(user_id)
        if not await asyncio.to_thread(path.exists):
            stored = await self.store.get(f"thumb:{user_id}")
            if not stored:
                return options
            await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
            await asyncio.to_thread(path.write_bytes, base64.b64decode(stored))
        options["thumb"] = str(path)
        return options

    # ── batch files ─────────────────────────────────────────────────
    def file_key(self, url: str) -> str:
        """Which file a link is, as the scheduler will see it: two lines of
        a batch file with the same key are the same file."""
        source = self.sources.best(url)
        return source.file_id(url) if source else url

    def default_name(self) -> str:
        """The batch of pasted links without a name: today, in TIMEZONE."""
        return clock.fmt(None, "Links %Y-%m-%d")

    # ── default thumbnails (one per kind of file, for everybody) ────
    async def default_thumb(self, kind: str) -> Path | None:
        """The owner's thumbnail for this kind of file, or None. Stored in the
        database; the file on disk is only a copy, written again if missing."""
        record = await self.store.get(thumbs.key(kind))
        if not record or not record.get("jpg"):
            return None
        path = thumbs.cache_path(self.settings.data_dir, kind, record)
        if not await asyncio.to_thread(path.exists):
            await in_thread(thumbs.write_copy, path, base64.b64decode(record["jpg"]))
        return path

    async def set_default_thumb(self, kind: str, data: bytes) -> dict:
        record = await thumbs.convert(data, self.settings.data_dir / "thumbs")
        await self.store.set(thumbs.key(kind), record)  # first in the database, then the copies on disk
        await in_thread(thumbs.forget_copies, self.settings.data_dir, kind,
                        thumbs.cache_path(self.settings.data_dir, kind, record))
        LOG.info("Default %s thumbnail set (%dx%d, %d bytes)", kind, record["width"], record["height"], record["size"])
        return await self.thumbs_info()

    async def drop_default_thumb(self, kind: str) -> bool:
        if not await self.store.get(thumbs.key(kind)):
            return False
        await self.store.unset(thumbs.key(kind))
        await in_thread(thumbs.forget_copies, self.settings.data_dir, kind)
        LOG.info("Default %s thumbnail removed", kind)
        return True

    async def thumbs_info(self) -> dict:
        """What the dashboard shows: never the picture itself."""
        own = [k for k in await self.store.kv_ids("thumb:") if not k.startswith(thumbs.PREFIX)]
        owners = {f"thumb:{uid}" for uid in self.settings.owner_ids}
        return {"thumbs": {kind: thumbs.describe(await self.store.get(thumbs.key(kind))) for kind in thumbs.KINDS},
                "own": len(own), "owner_has_own": any(k in owners for k in own)}

    async def save_user_options(self, user_id: int, **changes) -> None:
        options = await self.store.get(f"user:{user_id}", {})
        if any(options.get(k) != v for k, v in changes.items()):
            await self.store.set(f"user:{user_id}", {**options, **changes})

    def thumb_path(self, user_id: int) -> Path:
        return self.settings.data_dir / "thumbs" / f"{user_id}.jpg"

    async def postprocess_options(self) -> dict:
        """The post-processing settings now (live settings: the environment's
        values unless /watermark, /control or the dashboard changed them)."""
        return options.current(self.settings)

    def _check_watermark(self) -> None:
        if self.settings.pdf_mark_enabled and not pdfmark.available():
            LOG.warning("The PDF watermark is on, but pikepdf is not installed: PDFs are uploaded without it. "
                        "Install it with: pip install -r requirements-pdf.txt")

    async def cookies_for(self, work_dir: Path) -> cookies.CookieGrant | None:
        """A private copy for one job: yt-dlp writes its cookie file back,
        and two downloads sharing one would corrupt it."""
        return await self.cookies.copy_for(work_dir)

    async def tell_hold(self, user_id: int, deferred, minutes: int) -> None:
        """Once per user and streak: a site refuses this server, its links wait."""
        if not self.client:
            return
        from telebatch.bot import views
        try:
            await self.client.send_message(user_id, views.hold_notice(deferred.site, deferred.reason, minutes))
        except Exception as e:
            LOG.warning("Could not tell %s about the wait: %s", user_id, type(e).__name__)

    async def system(self) -> dict:
        settings = self.settings

        def look() -> dict:
            info = snapshot(settings.data_dir, settings.db_path, settings.work_dir)
            # Only where the platform says it restarts daily (DYNO, Heroku).
            info["restart"] = dyno_clock(platform_started(), settings.dyno, settings.auto_resume) if settings.dyno else None
            return info
        return await self._system.get_or("s", lambda: asyncio.to_thread(look))

    async def backup_refusal(self, force: bool = False) -> str:
        """Why a backup must not be made now, or "". The pinned backup is what
        every fresh disk restores: never pin a damaged or a near-empty
        library over a good one."""
        if self.db.damaged:
            return (f"The library file is damaged ({clip(self.db.damaged, 160)}). Nothing was backed up. "
                    "/restart repairs it, then back up.")
        pending = await self.store.meta_get("restore_pending")
        if pending and not force:
            return (f"The last restore did not work ({clip(pending, 160)}): a backup now would replace the good "
                    "one in the pin. /restore that backup first, or /backup force.")
        return ""

    async def backup(self, force: bool = False) -> tuple[str, int]:
        refusal = await self.backup_refusal(force)
        if refusal:
            raise StoreError(refusal)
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
        if force and await self.store.meta_get("restore_pending"):
            # The pin is this library now: nothing is left to protect.
            await self.store.meta_set("restore_pending", None)
            LOG.info("Backup forced past a pending restore: automatic backups go on")
        LOG.info("Backup stored (%d bytes)", size)
        return link, size

    async def _daily(self) -> None:
        """Automatic backup and housekeeping. Checks often, so a bot that is
        restarted every day still backs up on time."""
        paused = ""
        cleaned = 0.0
        while True:
            await asyncio.sleep(600)
            try:
                if not self.db.damaged:  # a damaged file is repaired at the next start; no error every 10 min
                    expired, gone = await self.store.shares_housekeeping()
                    if expired or gone:
                        LOG.info("Shared links: %d expired, %d old ones forgotten", expired, gone)
            except Exception:
                LOG.exception("Housekeeping of shared links failed")
            try:
                # Its own clock, not the backup's: KEEP_EVENTS / KEEP_FAILURES / KEEP_API_BATCHES
                # must hold with backups off or paused too (requests aggregate over `failures`).
                if not self.db.damaged and time.time() - cleaned >= 24 * 3600:
                    await self.store.housekeeping()
                    cleaned = time.time()
            except Exception:
                LOG.exception("Housekeeping failed")
            try:
                last = (await self.store.get("backup:last", {})).get("ts", 0)
                hours = self.settings.backup_hours
                if hours and time.time() - last >= hours * 3600 and (await self.store.totals())["items"]:
                    refusal = await self.backup_refusal()
                    if refusal:
                        if refusal != paused:
                            LOG.warning("Automatic backup paused: %s", refusal)
                        paused = refusal
                        continue
                    paused = ""
                    await self.backup()
            except Exception:
                LOG.exception("Automatic backup failed")


def _sentence(error: BaseException) -> str:
    text = str(error).strip()
    return (text[:1].upper() + text[1:]).rstrip(".") + "." if text else type(error).__name__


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
    global LOOP_NOTE, CHILDREN_NOTE
    factory, LOOP_NOTE = loop_factory()
    if sys.platform == "win32":
        CHILDREN_NOTE = winjob.kill_children_with_me()

    async def run() -> bool:
        return await App(settings).run()
    try:
        with asyncio.Runner(loop_factory=factory) as runner:
            restart = runner.run(run())
    except KeyboardInterrupt:
        return
    if restart:
        restart_process([sys.executable, "-m", "telebatch", *sys.argv[1:]])


def restart_process(argv: list[str]) -> None:
    """Start again in place. Windows has no exec: os.execv there starts a
    detached copy and doesn't quote its arguments (a folder with a space
    breaks it). So on Windows start.ps1 is asked to start the new copy, and
    without it (NSSM, by hand) the new copy runs as a child that this process
    waits for: whatever watches it keeps following one process. Ctrl+C
    reaches both; the child stops cleanly, this one waits."""
    if sys.platform != "win32":
        os.execv(argv[0], argv)  # doesn't come back
        return
    if os.environ.get("TELEBATCH_SUPERVISOR") == "start.ps1":
        sys.exit(RESTART_EXIT)  # no process left waiting in between
    child = subprocess.Popen(argv)
    while True:
        try:
            sys.exit(child.wait())
        except KeyboardInterrupt:
            continue
