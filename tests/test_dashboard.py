"""What the dashboard shows and keeps: failure kinds, the Failed page summary
counted in the zone's days, clearing per user, shared pages in the database,
the bot's work folder, the platform restart clock and the share page itself."""
import asyncio
import base64
import gzip
import hashlib
import re
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

from telebatch.bot import handlers
from telebatch.core import failkinds
from telebatch.db import store as store_module
from telebatch.db.remote import MemoryRemote
from telebatch.db.store import ShareLimit, day_starts
from telebatch.sources import ytdlp
from telebatch.sources.base import OUT_OF_MEMORY
from telebatch.utils import clock, system
from telebatch.utils.masking import Masker, hide_links
from telebatch.web import sharepage as sp
from tests.helpers import CoreTest
from tests.test_database import job

# Every reason TeleBatch writes itself, and what kind it is.
REASONS = {
    "took longer than 180 minutes": "network",
    "no progress for 300s": "network",
    "the connection kept breaking": "network",
    "the server sent an empty file": "network",
    "could not connect to the server": "network",
    "the page could not be opened": "network",
    "timed out": "network",
    "cannot resolve example.invalid: Name or service not known": "network",
    "the server answered 503 Service Unavailable": "network",
    "the server answered 403 Forbidden": "blocked",
    "the server refused access (403)": "blocked",
    "the server answered 410 Gone": "blocked",
    "the server answered 404 Not Found": "missing",
    "the video does not exist (404)": "missing",
    "the video is unavailable": "missing",
    "no playable video was found": "missing",
    "that quality is not available": "missing",
    "the video is private": "signin",
    "the site wants a sign-in (the owner can set /cookies)": "signin",
    "this link is not supported": "unsupported",
    "no source can handle this link": "unsupported",
    "the link opens a web page, not a file": "unsupported",
    "not a valid link": "unsupported",
    "too many redirects": "unsupported",
    "links to private networks are not allowed": "unsupported",
    "unsupported link type: ftp": "unsupported",
    "the video is DRM-protected, which is not supported": "unsupported",
    "larger than the limit of 100 MB": "limits",
    "the server's disk is full": "limits",
    "interrupted by 3 crashes in a row": "restart",
    "finished, but produced no file": "other",
    "yt-dlp failed": "other",
    "ffmpeg is missing on the server": "other",
    # written by the YouTube and missing-pieces code (sources/ytdlp.py, sources/base.py)
    ytdlp.MISSING: "missing",
    "too many pieces missing on the server (30 of 100)": "missing",
    f"{ytdlp.MISSING}; looking up the pieces took longer than 10 minutes": "missing",
    "could not look up the missing pieces": "other",
    ytdlp.REFUSED_REASON: "blocked",
    "YouTube: HTTP 403: it blocks the server's IP": "blocked",
    ytdlp.SIGN_IN_REASON: "signin",
    ytdlp.REJECTED_REASON: "signin",
    OUT_OF_MEMORY: "restart",
    "the bot is restarting; try again in a minute": "restart",
}


class KindsTest(unittest.TestCase):
    def test_every_reason_of_the_bot(self):
        for reason, kind in REASONS.items():
            self.assertEqual(failkinds.kind(reason), kind, reason)

    def test_upload_stage_wins_and_odd_input(self):
        self.assertEqual(failkinds.kind("timed out", "upload"), "upload")
        self.assertEqual(failkinds.kind("Telegram did not confirm the upload", "upload"), "upload")
        for odd in (None, "", 5, b"x"):
            self.assertEqual(failkinds.kind(odd), "other")
        self.assertIs(failkinds.failure_kind, failkinds.kind)

    def test_colours_belong_to_kinds(self):
        self.assertLessEqual(len(failkinds.KINDS), 9)
        self.assertEqual(failkinds.KINDS[-1], "other")
        self.assertEqual(failkinds.colour("other"), 0)
        self.assertEqual(failkinds.colour("nonsense"), 0)
        self.assertEqual([failkinds.colour(k) for k in failkinds.KINDS[:-1]], list(range(1, len(failkinds.KINDS))))
        self.assertTrue(all(failkinds.label(k) for k in failkinds.KINDS))


class LinksTest(unittest.TestCase):
    def test_links_are_cut_to_their_host(self):
        cases = {
            "get https://cdn.example.com/v/1.m3u8?token=abc now": "get https://cdn.example.com/… now",
            "https://user:pw@host.example/a": "https://host.example/…",
            "https://<hidden>@host.example/a?sig=1": "https://host.example/…",
            "http://host.example": "http://host.example",
            "no link here": "no link here",
            "ws://h:8080/x ftp://f/y": "ws://h:8080/… ftp://f/…",
        }
        for text, want in cases.items():
            self.assertEqual(hide_links(text), want, text)
        self.assertEqual(hide_links(""), "")
        start = time.perf_counter()
        self.assertEqual(Masker()("y" * 50_000 + " 1https://u:p@h"), "y" * 50_000 + " 1https://<hidden>@h")
        self.assertLess(time.perf_counter() - start, 0.5, "a long line is masked in linear time")
        masked = Masker()("--cookies x https://user:pass@h.example/p?k=1")
        self.assertNotIn("pass", hide_links(masked))
        self.assertNotIn("k=1", hide_links(masked))


class ZoneDaysTest(unittest.TestCase):
    def tearDown(self):
        clock.set_zone("UTC")

    def test_days_follow_the_zone_across_dst(self):
        clock.set_zone("Europe/Berlin")
        now = datetime(2026, 4, 5, 12, 0, tzinfo=ZoneInfo("Europe/Berlin")).timestamp()
        starts = day_starts(14, now)
        self.assertEqual(len(starts), 14)
        self.assertTrue(all(clock.fmt(s, "%H:%M") == "00:00" for s in starts))
        self.assertEqual(clock.fmt(starts[-1], "%Y-%m-%d"), "2026-04-05")
        lengths = {clock.fmt(a, "%m-%d"): b - a for a, b in zip(starts, starts[1:], strict=False)}
        self.assertEqual(lengths["03-29"], 23 * 3600, "the day the clocks go forward")
        self.assertEqual(lengths["03-30"], 24 * 3600)

    def test_kolkata_days(self):
        clock.set_zone("Asia/Kolkata")
        now = datetime(2026, 12, 13, 0, 30, tzinfo=ZoneInfo("Asia/Kolkata")).timestamp()
        starts = day_starts(2, now)
        self.assertEqual([clock.fmt(s, "%Y-%m-%d %H:%M") for s in starts], ["2026-12-12 00:00", "2026-12-13 00:00"])
        self.assertEqual(starts[1] % 86400, 18.5 * 3600, "midnight in India is 18:30 UTC")


class StoreTest(CoreTest):
    def tearDown(self):
        clock.set_zone("UTC")

    async def failure(self, core, n, reason, *, stage="download", user=1, batch="B", ts=None):
        j = job(n, name=batch, user=user)
        j.reason, j.stage = reason, stage
        await core.store.job_failed(j)
        if ts is not None:
            await core.db.write(lambda c: c.execute("UPDATE failures SET ts = ? WHERE title = ?", (ts, j.title)) and None)

    async def test_failure_summary(self):
        clock.set_zone("Asia/Kolkata")
        async with self.core() as core:
            today = clock.day_start()
            await self.failure(core, 1, "the server answered 404 Not Found", ts=today + 60)
            await self.failure(core, 2, "the server answered 404 Not Found", ts=today - 12 * 3600, batch="Other")
            await self.failure(core, 3, "timed out", stage="upload", ts=today - 20 * 86400)
            await self.failure(core, 4, "interrupted by 3 crashes in a row", stage="resume")
            core.store._summary.clear()
            s = await core.store.failure_summary()
            self.assertEqual((s["total"], s["unresolved"], s["batch_count"]), (4, 4, 2))
            kinds = {k["kind"]: k for k in s["kinds"]}
            self.assertEqual([k["kind"] for k in s["kinds"]], list(failkinds.KINDS))
            self.assertEqual((kinds["missing"]["count"], kinds["upload"]["count"], kinds["restart"]["count"]), (2, 1, 1))
            self.assertEqual(kinds["other"]["colour"], 0)
            self.assertEqual(s["reasons"][0], {"reason": "the server answered 404 Not Found", "count": 2, "kind": "missing"})
            self.assertIn({"reason": "timed out", "count": 1, "kind": "upload"}, s["reasons"])
            self.assertEqual(s["stages"], {"download": 2, "upload": 1, "resume": 1})
            self.assertEqual(s["batches"][0], {"batch": "B", "count": 3})
            self.assertEqual(len(s["days"]), store_module.SUMMARY_DAYS)
            self.assertEqual(s["days"][-1]["day"], clock.fmt(None, "%Y-%m-%d"))
            self.assertEqual((s["days"][-1]["count"], s["days"][-2]["count"]), (2, 1), "today: #1 and #4")
            self.assertEqual(sum(d["count"] for d in s["days"]), 3, "20 days ago is outside")
            # filter and page by kind in SQL
            rows, total = await core.store.failures_page(kind="missing")
            self.assertEqual((total, {r["title"] for r in rows}), (2, {"Lecture 1", "Lecture 2"}))
            self.assertEqual((await core.store.failures_page(kind="upload"))[1], 1)
            self.assertEqual((await core.store.failure(rows[0]["id"]))["reason"], "the server answered 404 Not Found")

    async def test_summary_is_cached_and_cleared_on_change(self):
        async with self.core() as core:
            await self.failure(core, 1, "timed out")
            self.assertEqual((await core.store.failure_summary())["total"], 1)
            await self.failure(core, 2, "timed out")
            self.assertEqual((await core.store.failure_summary())["total"], 2, "a new failure clears the cache")

    async def test_clear_per_user(self):
        async with self.core() as core:
            for n, user in ((1, 7), (2, 7), (3, 8)):
                await self.failure(core, n, "timed out", user=user)
            self.assertEqual(await core.store.counts_by_user("failures"), {7: 2, 8: 1})
            self.assertEqual(await core.store.counts_by_user("events"), {7: 2, 8: 1})
            self.assertEqual(await core.store.clear_failures(7), 2)
            self.assertEqual((await core.store.failure_summary())["total"], 1)
            self.assertEqual(await core.store.clear_events(8), 1)
            self.assertEqual(await core.store.counts_by_user("events"), {7: 2})
            self.assertEqual(await core.store.clear_failures(), 1)
            self.assertEqual(await core.store.clear_events(), 2)
            with self.assertRaises(ValueError):
                await core.store.counts_by_user("files")

    async def test_saved_queue_rows(self):
        async with self.core() as core:
            running, left_7, left_8 = job(1, user=7), job(2, user=7), job(3, user=8)
            await core.store.queue_add([running, left_7, left_8])
            # left by an earlier process: another boot id (queue.owner)
            await core.db.write(lambda c: c.execute("UPDATE queue SET owner = 'earlier1234'") and None)
            arriving = job(4, user=7)  # a batch that is being submitted right now
            await core.store.queue_add([arriving])
            self.assertEqual(sorted(await core.store.queue_saved()), sorted([(running.id, 7), (left_7.id, 7), (left_8.id, 8)]))
            self.assertEqual(await core.store.queue_drop_saved(7, {running.id}), (1, set()))
            self.assertEqual(await core.store.queue_drop_saved(None, {running.id}), (1, set()))
            left = {r["id"] for r in await core.db.rows("SELECT id FROM queue")}
            self.assertEqual(left, {running.id, arriving.id}, "the live row and the new batch stay")
            events = await core.db.rows("SELECT user_id, outcome FROM events ORDER BY seq")
            self.assertEqual([(e["user_id"], e["outcome"]) for e in events], [(7, "cancelled"), (8, "cancelled")],
                             "recorded as cancelled, the way /cancel does it")
            # A resume that is starting has claimed its rows: they are this process's now.
            resumed, _ = await core.store.queue_load(5)
            self.assertEqual([j.id for j in resumed], [running.id])
            self.assertEqual(await core.store.queue_saved(), [])
            self.assertEqual(await core.store.queue_drop_saved(None, set()), (0, set()))

    async def test_shares(self):
        async with self.core() as core:
            s = core.store
            now = time.time()
            await s.share_put("a" * 64, "logs", "Bot log", "aHRtbA==", "dGV4dA==", 9, now + 60)
            await s.share_put("b" * 64, "queue", "Queue", "eA==", "eQ==", 2, now - 1)  # already expired
            self.assertEqual((await s.share_get("a" * 64))["html"], "aHRtbA==")
            self.assertEqual([r["id"] for r in await s.shares_list()], ["a" * 64])
            self.assertNotIn("html", (await s.shares_list())[0])
            self.assertEqual(await s.shares_count(), 1)
            self.assertTrue(await s.share_revoke("a" * 64))
            self.assertFalse(await s.share_revoke("a" * 64))
            gone = await s.share_get("a" * 64)
            self.assertEqual((gone["deleted"], gone["html"], gone["text"]), (1, "", ""), "the content goes too")
            self.assertEqual(await s.shares_housekeeping(), (1, 0))
            self.assertEqual((await s.share_get("b" * 64))["html"], "")
            self.assertEqual(await s.shares_housekeeping(), (0, 0))
            await core.db.write(lambda c: c.execute("UPDATE shares SET updated_at = 1") and None)
            self.assertEqual(await s.shares_housekeeping(), (0, 2))
            self.assertIsNone(await s.share_get("a" * 64))

    async def test_share_limits(self):
        async with self.core() as core:
            with mock.patch.object(store_module, "MAX_SHARES", 2):
                for n in range(2):
                    await core.store.share_put(str(n) * 64, "logs", "x", "x", "x", 1, 0)
                with self.assertRaisesRegex(ShareLimit, "Revoke some"):
                    await core.store.share_put("9" * 64, "logs", "x", "x", "x", 1, 0)
            with mock.patch.object(store_module, "MAX_SHARES_BYTES", 10):
                with self.assertRaises(ShareLimit):
                    await core.store.share_put("8" * 64, "logs", "x", "x" * 20, "", 1, 0)

    async def test_shares_stay_out_of_backups_but_sync(self):
        remote = MemoryRemote()
        async with self.core(remote=remote) as core:
            await core.store.share_put("c" * 64, "logs", "Bot log", "c2VjcmV0cGFnZQ==", "dA==", 9, time.time() + 600)
            await core.sync.ready.wait()
            await core.sync.push_all()
            self.assertEqual(remote.tables["shares"]["c" * 64]["title"], "Bot log")
            backup = await core.store.make_backup(self.folder / "backup.db.gz")
        self.assertNotIn(b"c2VjcmV0cGFnZQ==", gzip.decompress(backup.read_bytes()))
        async with self.core(folder=self.folder / "fresh", remote=remote) as fresh:  # a wiped disk
            await fresh.sync.ready.wait()
            self.assertEqual((await fresh.store.share_get("c" * 64))["html"], "c2VjcmV0cGFnZQ==")
            await fresh.store.share_revoke("c" * 64)
            await fresh.sync.push_all()
        self.assertEqual(remote.tables["shares"]["c" * 64]["html"], "", "revoking empties MongoDB too")


class SystemTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        system._work.update(at=-system.WORK_EVERY, path="")

    def test_work_folder(self):
        work = self.folder / "work"
        (work / "job1" / "frag").mkdir(parents=True)
        (work / "job1" / "a.part").write_bytes(b"x" * 1000)
        for i in range(5):
            (work / "job1" / "frag" / f"{i}.ts").write_bytes(b"y" * 100)
        self.assertEqual(system.work_usage(work), (1500, 6))
        (work / "late.bin").write_bytes(b"z" * 10)
        self.assertEqual(system.work_usage(work), (1500, 6), "walked at most every WORK_EVERY seconds")
        system._work["at"] = -system.WORK_EVERY
        self.assertEqual(system.work_usage(work), (1510, 7))
        self.assertEqual(system.work_usage(self.folder / "missing"), (0, 0))
        snap = system.snapshot(self.folder, self.folder / "x.db", work)
        self.assertEqual((snap["work_mb"], snap["work_files"]), (0.0, 7))

    def test_restart_clock(self):
        self.assertIsNone(system.dyno_clock(1000.0, ""))
        r = system.dyno_clock(1000.0, "web.1", resumes=False)
        self.assertEqual((r["earliest"], r["latest"], r["resumes"]), (1000.0 + 86400, 1000.0 + 86400 + 216 * 60, False))
        self.assertEqual(system.restart_text(r, 1000.0 + 86400 - 3 * 3600), "in 3h to 6h 36m")
        self.assertEqual(system.restart_text(r, 1000.0 + 86400 + 216 * 60 - 40 * 60), "any time now, at the latest in 40m")
        self.assertEqual(system.restart_text(r, 1000.0 + 90000 + 216 * 60), "overdue")

    def test_restart_counts_from_pid_1_when_plausible(self):
        now = 10_000_000.0
        for pid1, want in ((now - 3600, now - 3600), (now - 2 * 86400, system._STARTED), (now + 60, system._STARTED)):
            with mock.patch.object(system.psutil, "Process", return_value=SimpleNamespace(create_time=lambda v=pid1: v)):
                self.assertEqual(system.platform_started(now), want, pid1)
        with mock.patch.object(system.psutil, "Process", side_effect=system.psutil.NoSuchProcess(1)):
            self.assertEqual(system.platform_started(now), system._STARTED)


class StatsTest(unittest.IsolatedAsyncioTestCase):
    async def test_restart_and_work_folder_lines(self):
        replies = []

        async def info():
            return {"memory_mb": 100, "memory_limit_mb": 512, "disk_free_gb": 5, "uptime": 60, "cpu": 1.0, "db_size": 1,
                    "work_mb": 12.5, "work_files": 3, "restart": system.dyno_clock(time.time() - 3600, "web.1", True)}

        async def value(*_):
            return {"batches": 1, "items": 2, "locked": 0}

        async def sync():
            return {"enabled": False}
        app = SimpleNamespace(system=info, store=SimpleNamespace(totals=value, cache_stats=lambda: {"size": 1, "hit_rate": 50}),
                              sync=SimpleNamespace(status=sync))
        message = SimpleNamespace(reply_text=lambda text: replies.append(text) or asyncio.sleep(0))
        await handlers.stats(app, message, "")
        text = replies[0]
        self.assertRegex(text, r"♻️ Next platform restart: in 2\dh[ \dm]* to 1d \dh,")
        self.assertIn("batches continue by themselves", text)
        self.assertIn("📁 Work folder: 12.5 MB in 3 file(s)", text)


class StageTest(unittest.TestCase):
    def test_every_phase_the_bot_sets(self):
        from telebatch.core.models import State
        from telebatch.web.share import job_stage
        cases = [(State.QUEUED, "", 0, "queued"), (State.DOWNLOADING, "", 0, "preparing"),
                 (State.DOWNLOADING, "Downloading", 0, "preparing"), (State.DOWNLOADING, "Downloading", 10, "downloading"),
                 (State.DOWNLOADING, "Processing", 10, "processing"), (State.DOWNLOADING, "Retrying", 0, "retrying"),
                 (State.READY, "Waiting for upload", 0, "waiting"), (State.UPLOADING, "Splitting", 0, "processing"),
                 (State.UPLOADING, "Uploading part 1/2", 5, "uploading"), (State.UPLOADING, "Waiting 30s", 0, "retrying")]
        for state, phase, done, want in cases:
            j = job(1)
            j.state, j.progress.phase, j.progress.done = state, phase, done
            self.assertEqual(job_stage(j), want, (state, phase))
        js = (Path(__file__).parents[1] / "telebatch/web/static/js/core.js").read_text(encoding="utf-8")
        for stage in ("queued", "preparing", "downloading", "processing", "retrying", "waiting", "uploading"):
            self.assertIn(f"'{stage}'", js, "the dashboard knows every stage the shared pages use")


class SharePageTest(unittest.TestCase):
    def test_everything_is_escaped_and_masked(self):
        evil = '<script>alert(1)</script>"\''
        with sp.masking(Masker(["topsecret"])):
            html = sp.page(evil, evil, [
                sp.stats([(evil, 3, "bad"), ("x", evil, "ok", evil)]),
                sp.section(evil, sp.bars([(evil, 2, 3), ("y", 1, "bad")]), evil),
                sp.section("t", sp.table([("When", "time"), (evil, "text"), ("C", "chip"), ("L", "links")],
                                         [[sp.cell(1_700_000_000), f"{evil} topsecret", sp.cell(evil, tone=2),
                                           sp.cell("", href=[(evil, "javascript:alert(1)"), ("ok", "https://t.me/c/1/2")])],
                                          [0, "b", sp.cell("c", tone="downloading"), sp.cell("", href=[])]], facet=2)),
                sp.kv([(evil, sp.cell(evil, href="https://x.example/?a=<b>"))]), sp.pre(evil),
            ])
        self.assertNotIn("<script>alert", html)
        self.assertNotIn("topsecret", html)
        self.assertNotIn("javascript:", html)
        self.assertIn("https://t.me/c/1/2", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertEqual(html.count("<script>"), 1, "only the page's own script")
        script = re.search(r"<script>(.*?)</script>", html, re.S).group(1)
        self.assertEqual(sp.SCRIPT_HASH, "sha256-" + base64.b64encode(hashlib.sha256(script.encode()).digest()).decode())
        self.assertIn('data-stage="downloading"', html)
        self.assertIn('data-k="2"', html)

    def test_page_is_not_run_through_the_masker(self):
        # The masker's rules know "cookie:" and "Authorization="; the page's own CSS and script must survive.
        with sp.masking(Masker(["--k1"])):
            html = sp.page("t", blocks=[sp.section("s", sp.pre("cookie: abc"))])
        self.assertIn("--k1:", html)
        self.assertNotIn("cookie: abc", html)

    def test_same_colours_as_the_dashboard(self):
        css = (Path(__file__).parents[1] / "telebatch/web/static/app.css").read_text(encoding="utf-8")
        palette = re.compile(r"--k(\d):(#[0-9a-f]{6})")
        self.assertEqual(len(palette.findall(css)), 27, "dark, light and light by preference")
        self.assertEqual(palette.findall(css)[:18], palette.findall(sp._CSS)[:18])

    def test_text_report(self):
        text = sp.text_report("Title", ["a", "b\tc"], [("One", 1), ("Longer", "x")])
        self.assertIn(" One      1", text)
        self.assertTrue(text.endswith("b    c\n"))


if __name__ == "__main__":
    unittest.main()

