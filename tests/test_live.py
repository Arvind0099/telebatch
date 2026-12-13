"""Live settings: checked, stored as kv rows, synced, restored, applied while running."""
import asyncio
import dataclasses
import json
import logging
import unittest
from unittest import mock

from telebatch.bot import control
from telebatch.config import SLOT_KEYS, TUNABLES, UPLOAD_SLOTS_MAX, ConfigError, Settings, live_specs
from telebatch.core.live import KV_PREFIX, LiveSettings, Runtime, Setting
from telebatch.core.models import Lane, Outcome
from telebatch.db.remote import MemoryRemote
from telebatch.sources import FetchContext, Fetched
from tests.helpers import SETTINGS, CoreTest, FakeSource, FakeStorage, links


def specs():
    return [Setting("slots", "Slots", "Speed", "int", 2, lo=1, hi=8, step=2),
            Setting("minutes", "Limit", "Speed", "int", 3, lo=1, hi=60, unit="min", scale=60),
            Setting("size", "Size", "Limits", "int", 0, lo=0, hi=100, zero="no limit"),
            Setting("on", "Resume", "Limits", "bool", True),
            Setting("level", "Level", "Limits", "choice", "INFO", choices=("DEBUG", "INFO", "ERROR")),
            Setting("people", "People", "Limits", "ids", [], hi=3),
            Setting("name", "Name", "Limits", "text", "", hi=10, web=False)]


class Memory:
    """A pretend store: a dict, and a switch to make it fail."""

    def __init__(self, rows=None):
        self.rows, self.down = dict(rows or {}), False

    async def load(self):
        if self.down:
            raise ConnectionError("down")
        return dict(self.rows)

    async def save(self, key, value):
        if self.down:
            raise ConnectionError("down")
        self.rows[key] = value

    async def unset(self, key):
        if self.down:
            raise ConnectionError("down")
        self.rows.pop(key, None)


def attached(rows=None):
    live, memory = LiveSettings(specs()), Memory(rows)
    live.attach_store(memory.load, memory.save, memory.unset)
    return live, memory


class SettingTest(unittest.TestCase):
    def test_parsing(self):
        slots, _, size, on, level, people, name = specs()
        self.assertEqual([slots.parse(v) for v in (" 3 ", 4, 5.0, "8")], [3, 4, 5, 8])
        for bad in ("x", "", None, True, 2.5, "1e3", [3], 0, 9):
            with self.assertRaisesRegex(ValueError, "^Slots: ", msg=repr(bad)):
                slots.parse(bad)
        with self.assertRaisesRegex(ValueError, "allowed range is 1 to 8"):
            slots.parse(9)
        self.assertEqual([size.parse(v) for v in ("off", "No Limit", "0", 7)], [0, 0, 0, 7])
        self.assertEqual([on.parse(v) for v in (True, "on", "YES", 1, "0", "off", False)],
                         [True, True, True, True, False, False, False])
        for bad in ("maybe", None, 2, []):
            with self.assertRaises(ValueError):
                on.parse(bad)
        self.assertEqual(level.parse("ERROR"), "ERROR")
        for bad in ("error", "LOUD", 1, None, True):
            with self.assertRaises(ValueError):
                level.parse(bad)
        self.assertEqual(people.parse("5, 6 5"), [5, 6])
        self.assertEqual(people.parse([7, "8"]), [7, 8])
        for bad in ("abc", "-1", "0", "1 2 3 4", [True], {"a": 1}):
            with self.assertRaises(ValueError):
                people.parse(bad)
        self.assertEqual(name.parse("  hi "), "hi")
        for bad in ("x" * 11, "a\nb", "\x00", 5):
            with self.assertRaises(ValueError):
                name.parse(bad)

    def test_showing(self):
        slots, minutes, size, on, _, people, name = specs()
        self.assertEqual([minutes.show(3), size.show(0), size.show(5), on.show(False), people.show([]), name.show("")],
                         ["3 min", "no limit", "5", "Off", "nobody", "off"])

    def test_declarations_are_checked(self):
        for bad in (dict(key="Bad Key"), dict(key="x" * 41), dict(group="a:b"), dict(kind="float"),
                    dict(lo=5, hi=1), dict(lo=None)):
            fields = {"key": "k", "label": "K", "group": "G", "kind": "int", "default": 1, "lo": 0, "hi": 9, **bad}
            with self.assertRaises(ValueError, msg=bad):
                Setting(**fields)
        with self.assertRaises(ValueError):
            Setting("k", "K", "G", "choice", "a")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            LiveSettings([specs()[0], specs()[0]])

    def test_check_hook(self):
        upper = Setting("zone", "Zone", "G", "text", "", check=lambda v: v.upper() if v != "bad" else int("x"))
        self.assertEqual(upper.parse(" utc "), "UTC")
        with self.assertRaisesRegex(ValueError, "^Zone: "):
            upper.parse("bad")


class LiveSettingsTest(unittest.IsolatedAsyncioTestCase):
    async def test_set_reset_and_read(self):
        live, memory = attached()
        seen = []
        live.on_change(["slots", "minutes"], seen.append)
        self.assertFalse(live.is_changed("slots"))
        self.assertEqual(await live.set("slots", "6", by="test"), 6)
        self.assertEqual((live.get("slots"), memory.rows["slots"], seen), (6, 6, [6]))
        await live.set("slots", 6)
        self.assertEqual(seen, [6], "the same value again: nobody is told")
        await live.set("minutes", 10)
        self.assertEqual((live.get("minutes"), live.effective("minutes")), (10, 600))
        self.assertEqual(await live.reset("slots"), 2)
        self.assertEqual((live.is_changed("slots"), "slots" in memory.rows, seen), (False, False, [6, 10, 2]))
        self.assertEqual(await live.reset("slots"), 2, "resetting twice is harmless")
        await live.set("size", 0)
        self.assertTrue(live.is_changed("size"), "0 is a value: changed means stored, not truthy")
        with self.assertRaises(ValueError):
            await live.set("slots", 99)
        with self.assertRaises(KeyError):
            await live.set("nope", 1)
        self.assertEqual(live.changed(), ["minutes", "size"])

    async def test_steps_and_choices(self):
        live, _ = attached()
        self.assertEqual([await live.step("slots", 1) for _ in range(5)], [4, 6, 8, 8, 8])
        self.assertEqual(await live.step("slots", -1), 6)
        self.assertEqual(await live.next_choice("on"), False)
        self.assertEqual([await live.next_choice("level") for _ in range(3)], ["ERROR", "DEBUG", "INFO"])
        with self.assertRaises(ValueError):
            await live.step("on", 1)
        with self.assertRaises(ValueError):
            await live.next_choice("slots")
        # A default outside the range is kept, but "+" never lowers it.
        odd = LiveSettings([Setting("n", "N", "G", "int", 40, lo=1, hi=32)])
        memory = Memory()
        odd.attach_store(memory.load, memory.save, memory.unset)
        self.assertEqual(await odd.step("n", 1), 40)
        self.assertEqual(memory.rows, {})
        self.assertEqual(await odd.step("n", -1), 32)

    async def test_fast_taps_all_count(self):
        live, memory = attached()
        await live.set("minutes", 1)
        await asyncio.gather(*(live.step("minutes", 1) for _ in range(20)))
        self.assertEqual((live.get("minutes"), memory.rows["minutes"]), (21, 21))

    async def test_a_failed_save_changes_nothing(self):
        live, memory = attached()
        seen = []
        live.on_change("slots", seen.append)
        await live.set("slots", 4)
        memory.down = True
        for change in (live.set("slots", 6), live.step("slots", 1), live.reset("slots"), live.next_choice("on")):
            with self.assertRaises(ConnectionError):
                await change
        self.assertEqual((live.get("slots"), live.get("on"), seen), (4, True, [4]))

    async def test_callbacks(self):
        live, _ = attached()
        with self.assertRaises(KeyError):
            live.on_change("slot", print)  # a typo fails at once

        def broken(value):
            raise RuntimeError("boom")
        seen = []
        live.on_change("slots", broken)
        live.on_change("slots", seen.append)
        with self.assertLogs("telebatch.settings", logging.ERROR):
            await live.set("slots", 4)
        self.assertEqual((live.get("slots"), seen), (4, [4]), "one broken callback stops nothing")

    async def test_load_skips_junk(self):
        live, _ = attached({"slots": 6, "minutes": "x", "size": 500, "gone": 1, "level": "LOUD", "on": False})
        seen = []
        live.on_change("slots", seen.append)
        with self.assertLogs("telebatch.settings", logging.WARNING) as logs:
            self.assertTrue(await live.load())
        self.assertEqual(live.changed(), ["slots", "on"])
        self.assertEqual((live.get("minutes"), live.get("size"), seen), (3, 0, [6]))
        self.assertEqual(sum("ignored" in line for line in logs.output), 3)

        down, memory = attached({"slots": 6})
        memory.down = True
        with self.assertLogs("telebatch.settings", logging.ERROR):
            self.assertFalse(await down.load())
        self.assertEqual(down.get("slots"), 2)
        self.assertFalse(await LiveSettings(specs()).load(), "no store: defaults, no error")
        with self.assertRaises(RuntimeError):
            await LiveSettings(specs()).set("slots", 3)

    async def test_reload_follows_the_database(self):
        live, memory = attached({"slots": 4})
        await live.load()
        seen = []
        live.on_change(["slots", "size"], lambda v: seen.append(v))
        memory.rows = {"size": 9}  # another instance changed size and reset slots
        self.assertTrue(await live.reload())
        self.assertEqual((live.get("slots"), live.get("size"), sorted(seen)), (2, 9, [2, 9]))
        seen.clear()
        await live.reload()
        self.assertEqual(seen, [], "nothing moved: nobody is told")

    async def test_describe(self):
        live, _ = attached()
        await live.set("size", 0)
        everything = live.describe()
        web = live.describe(web_only=True)
        self.assertEqual([s["key"] for s in everything][-1], "name")
        self.assertNotIn("name", [s["key"] for s in web])
        item = live.item("size")
        self.assertEqual((item["shown"], item["changed"], item["shown_default"]), ("no limit", True, "no limit"))
        json.dumps(everything)  # plain data
        self.assertEqual(live.groups(), ["Speed", "Limits"])
        self.assertEqual([live.on_web(k) for k in ("size", "name", "nope", None, ["size"])],
                         [True, False, False, False, False])
        self.assertEqual([s.key for s in live.specs("Speed")], ["slots", "minutes"])

    async def test_overridden_is_explained(self):
        live = LiveSettings([dataclasses.replace(specs()[0], env="SLOTS")])
        memory = Memory({"slots": 4})
        live.attach_store(memory.load, memory.save, memory.unset)
        await live.load()
        self.assertEqual(live.overridden({"OTHER"}), [])
        self.assertIn("SLOTS=2 from the environment is overridden by 4", live.overridden({"SLOTS"})[0])


class RuntimeTest(unittest.IsolatedAsyncioTestCase):
    async def test_live_over_env(self):
        live = LiveSettings(live_specs(SETTINGS))
        memory = Memory()
        live.attach_store(memory.load, memory.save, memory.unset)
        settings = Runtime(SETTINGS, live)
        self.assertEqual((settings.heavy_slots, settings.job_timeout), (2, 30), "unchanged: exactly the env value")
        await live.set("heavy_slots", 5)
        await live.set("job_timeout", 15)
        self.assertEqual((settings.heavy_slots, settings.job_timeout), (5, 900))
        self.assertEqual((settings.storage_chat, settings.db_path), (SETTINGS.storage_chat, SETTINGS.db_path))
        self.assertIs(settings.env, SETTINGS)
        with self.assertRaises(AttributeError):
            settings.heavy_slots = 3
        with self.assertRaises(AttributeError):
            del settings.heavy_slots
        with self.assertRaises(AttributeError):
            settings.nothing_like_this  # noqa: B018
        await live.reset("job_timeout")
        self.assertEqual(settings.job_timeout, 30)

    def test_fetch_context_sees_changes(self):
        live = LiveSettings(live_specs(SETTINGS))
        live._values["fragment_connections"] = 3  # what set() leaves behind
        ctx = FetchContext(None, None, Runtime(SETTINGS, live), None)
        self.assertEqual(ctx.settings.fragment_connections, 3)


class CatalogTest(unittest.TestCase):
    def test_catalog_matches_settings(self):
        fields = {f.name for f in dataclasses.fields(Settings)}
        keys = [t.key for t in TUNABLES]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertTrue(set(keys) <= fields, set(keys) - fields)
        self.assertEqual(len({t.env for t in TUNABLES}), len(TUNABLES))
        self.assertTrue(set(SLOT_KEYS) <= set(keys))
        self.assertEqual(UPLOAD_SLOTS_MAX, 32)
        for env_only in ("api_id", "bot_token", "owner_ids", "storage_chat", "data_dir", "mongo_uri", "host", "port",
                         "admin_password", "secret_key", "trust_proxy", "allow_private_urls", "sudo_ids"):
            self.assertNotIn(env_only, keys)
        defaults = Settings()
        for t in TUNABLES:  # every default the code ships is one /control accepts
            value = getattr(defaults, t.key)
            t.parse(value // t.scale if t.kind == "int" else value)

    def test_environment_uses_the_same_rules(self):
        s = Settings.from_env({"HEAVY_SLOTS": "4", "JOB_TIMEOUT_MINUTES": "90", "LOG_LEVEL": "debug",
                               "AUTO_RESUME": "off", "BACKUP_HOURS": "off", "FRAGMENT_CONNECTIONS": "16"}, demo=True)
        self.assertEqual((s.heavy_slots, s.job_timeout, s.log_level, s.auto_resume, s.backup_hours,
                          s.fragment_connections), (4, 5400, "DEBUG", False, 0, 16))
        self.assertEqual(s.explicit, {"HEAVY_SLOTS", "JOB_TIMEOUT_MINUTES", "LOG_LEVEL", "AUTO_RESUME",
                                      "BACKUP_HOURS", "FRAGMENT_CONNECTIONS"})
        self.assertEqual(Settings.from_env({}, demo=True).fragment_connections, 8)
        with self.assertRaises(ConfigError) as caught:
            Settings.from_env({"HEAVY_SLOTS": "0", "SPLIT_MB": "big", "FRAGMENT_CONNECTIONS": "99"}, demo=True)
        problems = caught.exception.problems
        self.assertEqual(len(problems), 3)
        self.assertIn("HEAVY_SLOTS: allowed range is 1 to 32 (got '0')", problems)
        specs = {s.key: s for s in live_specs(Settings.from_env({"JOB_TIMEOUT_MINUTES": "90"}, demo=True))}
        self.assertEqual(specs["job_timeout"].default, 90, "shown in minutes")

    def test_panel_escapes_and_reads_typed_values(self):
        odd = Setting("odd", "<b>Odd</b> & co", "G<1>", "int", 2, lo=1, hi=9, unit="<u>", help="a <i>b</i>")
        live = LiveSettings([odd, *specs()])
        text = control.home(live)[0] + control.group_view(live, "G<1>")[0] + control.describe_one(live, odd)
        self.assertNotIn("<b>Odd</b>", text)
        self.assertNotIn("<i>b</i>", text)
        self.assertIn("&lt;b&gt;Odd&lt;/b&gt; &amp; co", text)
        self.assertIn("G&lt;1&gt;", text)
        people, level, name = specs()[5], specs()[4], specs()[6]
        self.assertEqual((control._typed(people, "OFF"), control._typed(name, "off"), control._typed(level, "error"),
                          control._typed(level, "loud"), control._typed(specs()[2], "off")), ([], "", "ERROR", "loud", "off"))
        self.assertEqual(specs()[2].parse(control._typed(specs()[2], "off")), 0)

    def test_panel_buttons_fit_telegram(self):
        live = LiveSettings(live_specs(Settings()))
        texts, rows = control.home(live)
        data = [d for row in rows for _, d in row]
        for group in live.groups():
            data += [d for row in control.group_view(live, group)[1] for _, d in row]
        self.assertTrue(data)
        for d in data:
            self.assertLessEqual(len(d.encode()), 64, d)
            self.assertTrue(d.startswith("ctl:"), d)


class GatedSource(FakeSource):
    """Videos named "hold…" wait for the gate; `seen` notes how many were
    running when each one started."""

    def __init__(self):
        super().__init__(delay=0.01)
        self.gate = asyncio.Event()
        self.seen: list[int] = []

    async def fetch(self, ctx: FetchContext) -> Fetched:
        if "hold" not in ctx.url:
            return await super().fetch(ctx)
        self.now[ctx.job.lane] += 1
        self.seen.append(self.now[ctx.job.lane])
        self.started.append(ctx.url)
        try:
            await self.gate.wait()
        finally:
            self.now[ctx.job.lane] -= 1
        target = ctx.target("mp4")
        target.write_bytes(b"x")
        return Fetched(target)


class GatedStorage(FakeStorage):
    def __init__(self):
        super().__init__()
        self.gate = asyncio.Event()

    async def upload(self, job, fetched, work_dir):
        self.now += 1
        try:
            await self.gate.wait()
        finally:
            self.now -= 1
        return await super().upload(job, fetched, work_dir)


class SlotsTest(CoreTest):
    async def test_raising_applies_at_once_lowering_interrupts_nothing(self):
        async with self.core(source=GatedSource(), heavy_slots=1) as core:
            source, scheduler = core.source, core.scheduler
            run = await scheduler.submit(1, "Videos", links(*(f"hold{i}" for i in range(8))))
            await self.wait_for(lambda: source.now[Lane.HEAVY] == 1)
            await asyncio.sleep(0.05)
            self.assertEqual(source.now[Lane.HEAVY], 1)
            await core.live.set("heavy_slots", 4)
            await self.wait_for(lambda: source.now[Lane.HEAVY] == 4, 1)  # nothing ended: only the change woke it
            self.assertEqual(scheduler.slots()["heavy"]["limit"], 4)

            await core.live.set("heavy_slots", 2)
            await asyncio.sleep(0.05)
            self.assertEqual((source.now[Lane.HEAVY], len(scheduler._downloading)), (4, 4), "nothing was stopped")
            mark = len(source.seen)
            source.gate.set()
            await core.idle()
            self.assertEqual(run.counts[Outcome.UPLOADED], 8)
            self.assertEqual(sorted(source.started), sorted(f"http://x/hold{i}" for i in range(8)), "each started once")
            self.assertTrue(source.seen[mark:])
            self.assertLessEqual(max(source.seen[mark:]), 2, "new starts follow the lower limit")
            self.assertEqual(core.scheduler.slots()["heavy"]["limit"], 2)

    async def test_uploads_and_backlog_follow_their_settings(self):
        storage = GatedStorage()
        async with self.core(storage=storage, upload_slots=1, ready_limit=1, light_slots=1) as core:
            await core.scheduler.submit(1, "Docs", links(*(f"d{i}.pdf" for i in range(10))))
            await self.wait_for(lambda: storage.now == 1 and core.scheduler._ready_count == 1)
            await asyncio.sleep(0.05)
            started = len(core.source.started)
            self.assertEqual(started, 2, "one uploading, one waiting: the backlog limit holds the rest")
            await core.live.set("upload_slots", 3)
            await self.wait_for(lambda: storage.now == 3, 1)
            await core.live.set("ready_limit", 6)
            await self.wait_for(lambda: core.scheduler._ready_count == 6, 1)
            storage.gate.set()
            await core.idle()
            self.assertEqual(len(storage.uploaded), 10)

    async def test_attempts_follow_the_setting(self):
        with mock.patch("telebatch.core.scheduler.backoff", lambda attempt: 0.01):
            async with self.core() as core:
                await core.live.set("attempts", 3)
                run = await core.scheduler.submit(1, "A", links("fail1"))
                await core.idle()
                self.assertEqual((core.source.calls["http://x/fail1"], run.counts[Outcome.FAILED]), (3, 1))


class StoredTest(CoreTest):
    async def test_changes_survive_a_restart_and_resets_stay_reset(self):
        async with self.core() as core:
            await core.live.set("heavy_slots", 5)
            await core.live.set("max_file_mb", 0)
            await core.live.set("split_mb", 1000)
            await core.live.reset("split_mb")
            self.assertEqual(core.settings.heavy_slots, 5)
        async with self.core() as again:
            self.assertEqual((again.settings.heavy_slots, again.live.changed()), (5, ["heavy_slots", "max_file_mb"]))
            row = await again.db.row("SELECT value, deleted FROM kv WHERE id = ?", (KV_PREFIX + "split_mb",))
            self.assertEqual((row["value"], row["deleted"]), ("null", 1), "a reset is a tombstone, not a delete")
            self.assertEqual(again.settings.split_mb, SETTINGS.split_mb)

    async def test_prefix_reads_only_settings(self):
        async with self.core() as core:
            await core.store.set("setting:a", 1)
            await core.store.set("setting;b", 2)   # the next id after the prefix range
            await core.store.set("settingsx", 3)
            await core.store.set("setting:c", 4)
            await core.store.unset("setting:c")
            await core.db.write(lambda c: c.execute(
                "INSERT INTO kv (id, value, updated_at, deleted) VALUES ('setting:bad', '{nope', 1, 0)") and None)
            self.assertEqual(await core.store.items("setting:", strip=True), {"a": 1})
            with self.assertRaises(ValueError):
                await core.store.items("")

    async def test_restore_brings_settings_back(self):
        async with self.core(folder=self.folder / "old") as old:
            await old.live.set("heavy_slots", 7)
            await old.live.set("attempts", 4)
            backup = await old.store.make_backup(self.folder / "old.db.gz")
        async with self.core() as core:
            await core.live.set("attempts", 1)  # newer here: kept
            woke = []
            core.live.on_change("heavy_slots", woke.append)
            await core.store.merge_backup(backup)
            self.assertEqual((core.settings.heavy_slots, core.settings.attempts, woke), (7, 1, [7]))


class BrokenQueueRemote(MemoryRemote):
    """The pull of the queue table fails once, after the kv rows came in."""

    def __init__(self):
        super().__init__()
        self.broke = False

    async def pull(self, table, since, chunk):
        if table == "queue" and not self.broke:
            self.broke = True
            raise ConnectionError("gone in the middle")
        async for rows in super().pull(table, since, chunk):
            yield rows


class SyncedTest(CoreTest):
    async def ready(self, core):
        async with asyncio.timeout(10):
            await core.sync.ready.wait()
        await core.sync.push_all()

    async def test_settings_travel_through_the_remote(self):
        remote = MemoryRemote()
        async with self.core(remote=remote) as first:
            await self.ready(first)
            await first.live.set("heavy_slots", 6)
            await first.store.set("user:1", {"q": "480"})
            await first.sync.push_all()
            self.assertEqual(json.loads(remote.tables["kv"]["setting:heavy_slots"]["value"]), 6)
        async with self.core(remote=remote, folder=self.folder / "fresh") as second:
            await self.ready(second)
            self.assertEqual(second.settings.heavy_slots, 6, "applied before the first pull counted as done")

    async def test_a_pull_that_fails_later_still_applies_settings(self):
        remote = BrokenQueueRemote()
        remote.tables["kv"] = {"setting:heavy_slots": {"id": "setting:heavy_slots", "value": "5",
                                                        "updated_at": 2e9, "deleted": 0}}
        # Around the start too: the pull may fail before `core` is even returned.
        with self.assertLogs("telebatch.sync", logging.WARNING):
            async with self.core(remote=remote) as core:
                async with asyncio.timeout(10):
                    await core.sync.ready.wait()
                self.assertTrue(remote.broke)
                self.assertEqual(core.settings.heavy_slots, 5, "applied before `ready`, though the pull failed later")

    async def test_pull_applies_while_running_and_tombstones_win(self):
        remote = MemoryRemote()
        async with self.core(remote=remote) as core:
            await self.ready(core)
            await core.live.set("attempts", 3)
            self.assertEqual(await core.store.get("setting:attempts"), 3)
            await core.sync.push_all()
            await core.live.reset("attempts")
            stale = dict(remote.tables["kv"]["setting:attempts"])  # still the old value, older than the reset
            remote.tables["kv"]["setting:attempts"] = stale
            remote.tables["kv"]["setting:split_mb"] = {"id": "setting:split_mb", "value": "700",
                                                      "updated_at": stale["updated_at"] + 1, "deleted": 0}
            self.assertIsNone(await core.store.get("setting:split_mb"))  # remembered as absent
            await core.sync.pull_all()
            self.assertEqual((core.settings.attempts, core.settings.split_mb), (SETTINGS.attempts, 700))
            self.assertEqual(await core.store.get("setting:split_mb"), 700, "the kv cache follows a pull")
