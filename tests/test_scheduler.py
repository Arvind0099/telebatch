import asyncio
import random
import time
from collections import Counter
from types import SimpleNamespace

from telebatch.app import App
from telebatch.core.batchfile import parse_batch
from telebatch.core.models import Item, Job, Lane, Outcome, State
from tests.helpers import CoreTest, FakeSource, FakeStorage, links


class SchedulerTest(CoreTest):
    async def outcomes(self, core):
        rows = await core.db.rows("SELECT outcome, COUNT(*) AS n FROM events GROUP BY outcome")
        return {r["outcome"]: r["n"] for r in rows}

    async def assert_nothing_left(self, core):
        self.assertEqual(await core.db.value("SELECT COUNT(*) FROM queue"), 0)
        self.assertFalse(core.scheduler._tasks or core.scheduler._active_files or core.scheduler._parked)
        self.assertEqual(list(core.settings.work_dir.iterdir()), [])
        self.assertEqual(core.scheduler._ready_count, 0)

    async def test_batch_runs_to_the_end(self):
        async with self.core() as core:
            run = await core.scheduler.submit(7, "Physics", links(*[f"v{i}" for i in range(20)], "gone", "fail"))
            self.assertEqual(run.total, 22)
            await core.idle()
            self.assertEqual(run.counts[Outcome.UPLOADED], 20)
            self.assertEqual(run.counts[Outcome.FAILED], 2)
            self.assertEqual((run.open, run.settled, run.total), (0, 22, 22))
            self.assertEqual(await self.outcomes(core), {"uploaded": 20, "failed": 2})
            self.assertEqual(core.source.calls["http://x/gone"], 1, "permanent errors are not retried")
            self.assertEqual(core.done, [run])
            await self.assert_nothing_left(core)
            page, total = await core.store.batches_page()
            self.assertEqual((total, page[0]["items"]), (1, 20))

    async def test_retry_policy(self):
        import telebatch.core.scheduler as module
        original, module.backoff = module.backoff, lambda attempt: 0.01
        try:
            async with self.core() as core:
                run = await core.scheduler.submit(7, "B", links("flaky", "fail"))
                await core.idle()
                self.assertEqual(core.source.calls["http://x/flaky"], 2)
                self.assertEqual(core.source.calls["http://x/fail"], 2)
                self.assertEqual(dict(run.counts), {Outcome.UPLOADED: 1, Outcome.FAILED: 1})
                failures, _ = await core.store.failures_page()
                self.assertNotIn("hunter22", failures[0]["detail"])
        finally:
            module.backoff = original

    async def test_known_files_never_take_a_slot(self):
        async with self.core(source=FakeSource(delay=0.4), heavy_slots=1) as core:
            names = [f"v{i}" for i in range(3000)]
            first = await core.scheduler.submit(7, "Old", links(*names[:1]))
            await core.idle()
            self.assertEqual(first.counts[Outcome.UPLOADED], 1)
            now = time.time()
            items = links(*names)
            fid = core.source.file_id
            await core.db.write(lambda c: c.executemany(
                "INSERT INTO files (id, url, created_at, updated_at) VALUES (?,?,?,?) ON CONFLICT (id) DO NOTHING",
                [(fid(i.url), i.url, now, now) for i in items[:2900]]) and None)
            await core.scheduler.submit(8, "Busy", [Item(1, "long", "http://x/long")])
            await self.wait_for(lambda: core.scheduler._downloading)
            started = time.perf_counter()
            run = await core.scheduler.submit(7, "Big", items[:2900])
            await self.wait_for(lambda: run.counts[Outcome.EXISTING] == 2900)
            self.assertLess(time.perf_counter() - started, 3.0)
            await core.idle()
            self.assertEqual(core.source.started.count("http://x/v5"), 0)
            page, _ = await core.store.batches_page("Big")
            self.assertEqual(page[0]["items"], 2900)

    async def test_documents_do_not_wait_for_videos(self):
        async with self.core(source=FakeSource(delay=3), heavy_slots=1) as core:
            run = await core.scheduler.submit(7, "Mix", links("a", "b", *[f"n{i}.pdf" for i in range(40)]))
            await self.wait_for(lambda: run.counts[Outcome.UPLOADED] == 40, 5)
            self.assertEqual(core.source.now[Lane.HEAVY], 1)
            await core.scheduler.cancel_run(run.id)
            self.assertEqual(core.source.peak[Lane.HEAVY], 1)
            self.assertTrue(1 < core.source.peak[Lane.LIGHT] <= 4)

    async def test_fair_between_users(self):
        async with self.core(source=FakeSource(delay=0.01), heavy_slots=1) as core:
            await core.scheduler.submit(1, "Huge", links(*[f"a{i}" for i in range(200)]))
            await self.wait_for(lambda: len(core.source.started) >= 3)
            await core.scheduler.submit(2, "Small", [Item(1, "b", "http://x/b0"), Item(2, "b", "http://x/b1")])
            await self.wait_for(lambda: "http://x/b1" in core.source.started)
            self.assertLess(core.source.started.index("http://x/b1"), 14)

    async def test_backlog_is_bounded(self):
        async with self.core(storage=FakeStorage(delay=0.01), upload_slots=1, ready_limit=5) as core:
            run = await core.scheduler.submit(7, "Docs", links(*[f"d{i}.pdf" for i in range(60)]))
            worst = 0
            while core.scheduler.runs:
                worst = max(worst, core.scheduler._ready_count)
                await asyncio.sleep(0.001)
            self.assertLessEqual(worst, 5 + core.settings.light_slots)
            self.assertEqual(run.counts[Outcome.UPLOADED], 60)

    async def test_same_file_twice_is_fetched_once(self):
        async with self.core(source=FakeSource(delay=0.05)) as core:
            a = await core.scheduler.submit(1, "A", links("same", "x1"))
            b = await core.scheduler.submit(2, "B", links("same"))
            await core.idle()
            self.assertEqual(core.source.calls["http://x/same"], 1)
            # Either batch may be first in line; together it is one upload.
            self.assertEqual(a.counts + b.counts, {Outcome.UPLOADED: 2, Outcome.EXISTING: 1})
            page, _ = await core.store.batches_page(order="name")
            self.assertEqual([p["items"] for p in page], [2, 1])

    async def test_force_downloads_again(self):
        async with self.core() as core:
            await core.scheduler.submit(1, "A", links("v"))
            await core.idle()
            run = await core.scheduler.submit(1, "A", links("v"), force=True)
            await core.idle()
            self.assertEqual((core.source.calls["http://x/v"], run.counts[Outcome.UPLOADED]), (2, 1))
            self.assertEqual((await core.store.batches_page())[0][0]["items"], 1)

    async def test_cancel_batch(self):
        async with self.core(source=FakeSource(delay=0.05), storage=FakeStorage(delay=0.05)) as core:
            run = await core.scheduler.submit(1, "A", links(*[f"v{i}" for i in range(300)]))
            other = await core.scheduler.submit(2, "B", links("keep1", "keep2"))
            await self.wait_for(lambda: core.storage.uploaded)
            count = await core.scheduler.cancel_run(run.id)
            started = len(core.source.started)
            self.assertGreater(count, 250)
            self.assertEqual(run.open, 0)
            self.assertEqual(run.settled, 300)
            await core.idle()
            self.assertEqual(other.counts[Outcome.UPLOADED], 2)
            self.assertLessEqual(len(core.source.started) - started, 2, "nothing new may start after a cancel")
            totals = await self.outcomes(core)
            self.assertEqual(sum(totals.values()), 302)
            self.assertEqual(totals["uploaded"], len(core.storage.uploaded))
            await self.assert_nothing_left(core)

    async def test_cancel_one_job_in_each_state(self):
        async with self.core(source=FakeSource(delay=0.1), heavy_slots=1, upload_slots=1) as core:
            run = await core.scheduler.submit(1, "A", links("a", "b", "c"))
            await self.wait_for(lambda: core.scheduler._downloading)
            jobs = list(run.jobs.values())
            self.assertTrue(await core.scheduler.cancel_job(jobs[2].id))      # waiting
            self.assertTrue(await core.scheduler.cancel_job(jobs[0].id))      # downloading
            self.assertFalse(await core.scheduler.cancel_job(jobs[0].id))     # already over
            await core.idle()
            self.assertEqual(dict(run.counts), {Outcome.CANCELLED: 2, Outcome.UPLOADED: 1})
            await self.assert_nothing_left(core)

    async def test_random_cancels_never_double_count(self):
        rng = random.Random(5)
        async with self.core(source=FakeSource(delay=0.003), storage=FakeStorage(delay=0.002)) as core:
            runs = [await core.scheduler.submit(u, f"B{u}", links(*[f"{u}-{i}" + (".pdf" if i % 3 else "")
                                                                    for i in range(150)])) for u in (1, 2, 3)]
            while core.scheduler.runs:
                jobs = [j for r in core.scheduler.runs.values() for j in r.jobs.values()]
                for job in rng.sample(jobs, min(4, len(jobs))):
                    await core.scheduler.cancel_job(job.id)
                await asyncio.sleep(0.001)
            await core.idle()
            for run in runs:
                self.assertEqual((run.open, run.settled), (0, 150))
            totals = await self.outcomes(core)
            self.assertEqual(sum(totals.values()), 450)
            self.assertEqual(totals["uploaded"], len(core.storage.uploaded), "an accepted upload is always recorded")
            self.assertEqual(await core.db.value("SELECT COUNT(*) FROM files"), totals["uploaded"])
            await self.assert_nothing_left(core)

    async def test_clean_restart_loses_nothing(self):
        source = FakeSource(delay=0.03)
        async with self.core(source=source) as core:
            await core.scheduler.submit(1, "A", links(*[f"v{i}" for i in range(40)]))
            await self.wait_for(lambda: len(core.storage.uploaded) >= 5)
            await core.scheduler.stop()
            done = await core.db.value("SELECT COUNT(*) FROM files")
            self.assertEqual(await core.db.value("SELECT COUNT(*) FROM queue WHERE state = 'queued'"), 40 - done)
            self.assertEqual(await self.outcomes(core), {"uploaded": done}, "stopping records no failures")
        async with self.core() as again:
            runs = await again.scheduler.resume()
            self.assertEqual(runs[0].total, 40 - done)
            await again.idle()
            self.assertEqual(await again.db.value("SELECT COUNT(*) FROM files"), 40)
            self.assertEqual(await again.db.value("SELECT MAX(crashes) FROM queue"), None)

    async def test_api_batches_keep_their_tag_through_a_restart(self):
        """Two API batches into one library batch stay two runs after a
        restart (the API finds them by tag); a plain one stays untagged."""
        async with self.core(source=FakeSource(delay=30)) as core:
            first = await core.scheduler.submit(1, "Shared", links("a1", "a2"), tag="t1")
            second = await core.scheduler.submit(1, "shared", links("b1", "b2"), tag="t2")
            plain = await core.scheduler.submit(1, "Shared", links("c1"))
            self.assertEqual({first.batch_id, second.batch_id, plain.batch_id}, {first.batch_id})
            self.assertEqual((first.tag, second.tag, plain.tag), ("t1", "t2", ""))
            self.assertIs(core.scheduler.run_for_tag("t2"), second)
            self.assertIsNone(core.scheduler.run_for_tag(""))
            await self.wait_for(lambda: len(core.scheduler._downloading) == 2)
            await core.scheduler.stop()
        async with self.core() as again:
            runs = {run.tag: run for run in await again.scheduler.resume()}
            self.assertEqual(set(runs), {"t1", "t2", ""})
            self.assertEqual({t: sorted(j.title for j in r.jobs.values()) for t, r in runs.items()},
                             {"t1": ["Title a1", "Title a2"], "t2": ["Title b1", "Title b2"], "": ["Title c1"]})
            self.assertTrue(all(j.tag == t for t, r in runs.items() for j in r.jobs.values()))
            self.assertIs(again.scheduler.run_for_tag("t1"), runs["t1"])
            self.assertNotEqual(runs["t1"].id, first.id, "a new run id, the same tag")
            await again.idle()

    async def test_api_counts_survive_a_hard_kill(self):
        """Each outcome is counted in the transaction that records it: after
        a kill and a resume the counts add up to the batch, nothing twice."""
        core = self.core(source=FakeSource(delay=0.03))
        await core.__aenter__()
        await core.db.write(lambda c: c.execute(
            "INSERT INTO api_batches (id, name, total, created_at, updated_at) VALUES ('t1', 'A', 30, 1, 1)") and None)
        await core.scheduler.submit(1, "A", links(*[f"k{i}" for i in range(28)], "gone", "fail"), tag="t1")
        await self.wait_for(lambda: len(core.storage.uploaded) >= 6)
        await core.kill()
        async with self.core() as again:
            runs = await again.scheduler.resume()
            self.assertEqual([r.tag for r in runs], ["t1"])
            await again.idle()
            row = await again.db.row("SELECT uploaded, existing, failed, cancelled FROM api_batches WHERE id = 't1'")
            self.assertEqual(row["uploaded"] + row["existing"], 28)
            self.assertEqual((row["failed"], row["cancelled"]), (2, 0))
            self.assertEqual(await again.db.value("SELECT COUNT(*) FROM files"), 28)

    async def test_a_retry_does_not_count_toward_the_api_batch(self):
        async with self.core() as core:
            await core.db.write(lambda c: c.execute(
                "INSERT INTO api_batches (id, name, total, created_at, updated_at) VALUES ('t1', 'A', 2, 1, 1)") and None)
            core.storage.fail = True
            await core.scheduler.submit(1, "A", links("a", "b"), tag="t1")
            await core.idle()
            core.storage.fail = False
            runs = await core.scheduler.retry(user_id=1)
            self.assertEqual([r.tag for r in runs], [""])
            await core.idle()
            self.assertEqual(runs[0].counts[Outcome.UPLOADED], 2)
            row = await core.db.row("SELECT uploaded, failed FROM api_batches WHERE id = 't1'")
            self.assertEqual(dict(row), {"uploaded": 0, "failed": 2}, "the API batch ended with two failures")

    def test_the_tag_is_saved_only_when_set(self):
        plain = Job(user_id=1, batch_id="b", batch_name="B", position=1, title="t", url="http://x/1", file_id="f1",
                    quality="720", lane=Lane.HEAVY)
        self.assertNotIn("tag", plain.payload(), "rows without one stay as they were")
        plain.tag = "t1"
        back = Job.restore(user_id=1, batch_id="b", batch_name="B", payload=plain.payload())
        self.assertEqual(back.tag, "t1")
        self.assertEqual(Job.restore(user_id=1, batch_id="b", batch_name="B", payload={"url": "u", "file_id": "f"}).tag, "")

    async def test_only_the_running_file_is_blamed_for_a_crash(self):
        core = self.core(source=FakeSource(delay=30), heavy_slots=1)
        await core.__aenter__()
        await core.scheduler.submit(1, "A", links("killer", "innocent1", "innocent2"))
        await self.wait_for(lambda: core.source.started)
        await asyncio.sleep(0.05)
        await core.kill()
        for crash in (1, 2):
            again = self.core(source=FakeSource(delay=30), heavy_slots=1, max_crashes=2)
            await again.__aenter__()
            await again.scheduler.resume()
            await self.wait_for(lambda: "http://x/killer" in again.source.started)
            await asyncio.sleep(0.05)
            rows = await again.db.rows("SELECT crashes, position FROM queue ORDER BY position")
            self.assertEqual([r["crashes"] for r in rows], [crash, 0, 0])
            await again.kill()
        async with self.core(max_crashes=2) as last:
            await last.scheduler.resume()
            await last.idle()
            self.assertEqual(await self.outcomes(last), {"failed": 1, "uploaded": 2})
            failures, _ = await last.store.failures_page()
            self.assertIn("crashes", failures[0]["reason"])

    async def test_retry_failed(self):
        async with self.core() as core:
            core.storage.fail = True
            await core.scheduler.submit(1, "A", links("a", "b"))
            await core.idle()
            self.assertEqual(await core.store.count_failed(1), 2)
            core.storage.fail = False
            runs = await core.scheduler.retry(user_id=1)
            self.assertEqual(await core.store.count_failed(1), 0)
            await core.idle()
            self.assertEqual(runs[0].counts[Outcome.UPLOADED], 2)
            self.assertEqual(await core.scheduler.retry(user_id=1), [])

    async def test_stress_many_users(self):
        async with self.core(source=FakeSource(delay=0.001), storage=FakeStorage(delay=0.001)) as core:
            runs, started = [], time.perf_counter()
            for u in range(8):
                runs.append(await core.scheduler.submit(u, f"B{u}", links(
                    *[f"s{i % 120}" + (".pdf" if i % 2 else "") for i in range(u * 5, u * 5 + 120)])))
            await core.idle(60)
            for run in runs:
                self.assertEqual((run.open, run.settled), (0, 120))
            self.assertTrue(all(n == 1 for n in core.source.calls.values()), "every file is fetched exactly once")
            self.assertLessEqual(core.source.peak[Lane.HEAVY], 2)
            self.assertLessEqual(core.source.peak[Lane.LIGHT], 4)
            self.assertLessEqual(core.storage.peak, 2)
            self.assertLess(time.perf_counter() - started, 15)
            await self.assert_nothing_left(core)

    async def test_locked_batch_is_refused(self):
        async with self.core() as core:
            run = await core.scheduler.submit(1, "A", links("a"))
            await core.idle()
            await core.store.update_batch(run.batch_id, locked=True)
            with self.assertRaisesRegex(ValueError, "locked"):
                await core.scheduler.submit(1, "a", links("b"))

    # ── several batches from one file ───────────────────────────────
    async def test_one_file_several_batches_shared_file_fetched_once(self):
        async with self.core(source=FakeSource(delay=0.02)) as core:
            parsed = parse_batch("[[A]]\nA1: http://x/a1\nShared: http://x/s?token=1\n[[B]]\nShared too: http://x/s?token=2\n"
                                 "B2: http://x/b2\n[[C]]\nS: http://x/s\n", key=core.source.file_id)
            runs = await core.scheduler.submit_many(7, [*parsed.groups(), ("Empty", [])])
            self.assertEqual([(r.name, r.total) for r in runs], [("A", 2), ("B", 2), ("C", 1)], "no run for nothing")
            await core.idle()
            self.assertEqual(sum(n for url, n in core.source.calls.items() if "/s" in url), 1, "one download")
            together = sum((r.counts for r in runs), Counter())
            self.assertEqual(together, {Outcome.UPLOADED: 3, Outcome.EXISTING: 2})
            for run in runs:
                self.assertEqual(run.counts[Outcome.UPLOADED] + run.counts[Outcome.EXISTING], run.total)
            page, _ = await core.store.batches_page(order="name")
            self.assertEqual([(p["name"], p["items"]) for p in page], [("A", 2), ("B", 2), ("C", 1)])
            self.assertEqual((await core.store.batches_page("Empty"))[1], 0, "an empty group makes no batch")
            b = next(p for p in page if p["name"] == "B")
            items, _ = await core.store.items_page(b["id"])
            self.assertEqual([(i["position"], i["title"]) for i in items], [(1, "Shared too"), (2, "B2")])
            await self.assert_nothing_left(core)

    async def test_a_locked_batch_refuses_the_whole_file(self):
        async with self.core() as core:
            run = await core.scheduler.submit(1, "Locked", links("a"))
            await core.idle()
            await core.store.update_batch(run.batch_id, locked=True)
            groups = [("New one", links("b")), ("locked", links("c")), ("Another", links("d"))]
            with self.assertRaisesRegex(ValueError, "locked"):
                await core.scheduler.submit_many(1, groups)
            self.assertEqual(await core.db.value("SELECT COUNT(*) FROM batches"), 1, "no batch half made")
            self.assertEqual(await core.db.value("SELECT COUNT(*) FROM queue"), 0)
            self.assertEqual(core.scheduler.runs, {})
            self.assertEqual(await core.scheduler.submit_many(1, []), [])
            # Two spellings of one batch are one run, not two runs on one batch.
            runs = await core.scheduler.submit_many(1, [("Two", links("e")), ("two", [Item(2, "f", "http://x/f")])])
            self.assertEqual([(r.name, r.total) for r in runs], [("Two", 2)])
            await core.idle()

    async def test_batches_of_a_file_are_admitted_one_after_the_other(self):
        async with self.core(source=FakeSource(delay=30), heavy_slots=1) as core:
            groups = [(name, [Item(i, f"{name}{i}", f"http://x/{name}{i}") for i in range(1, 501)]) for name in "AB"]
            await core.scheduler.submit_many(1, groups)
            heavy = core.scheduler._waiting[Lane.HEAVY]
            await self.wait_for(lambda: len(heavy) + len(core.scheduler._downloading) == 1000)
            line = [job.title for job in heavy._lines[1]]
            self.assertEqual(line, [f"A{i}" for i in range(2, 501)] + [f"B{i}" for i in range(1, 501)],
                             "chunks of two batches must not interleave in the user's line")

    async def test_batches_of_a_file_resume_in_file_order(self):
        names = ("Zeta", "Alpha", "Mid")
        core = self.core(source=FakeSource(delay=30), heavy_slots=1)
        await core.__aenter__()
        first = [(n, [Item(i, f"{n}{i}", f"http://x/{n}{i}") for i in range(1, 4)]) for n in names]
        await core.scheduler.submit_many(1, first)
        await asyncio.sleep(0.01)  # a later file is saved later
        await core.scheduler.submit_many(1, [("Later", links("l1", "l2"))])
        await core.scheduler.submit_many(2, [("Other user", links("o1"))])
        await self.wait_for(lambda: core.source.started)
        await asyncio.sleep(0.05)
        await core.kill()  # the running file gets a crash; the order must survive anyway
        again = self.core(source=FakeSource(delay=30), heavy_slots=1)
        await again.__aenter__()
        try:
            # queue_load claims the rows it returns: resume() is the one reading.
            runs = await again.scheduler.resume()
            expected = [f"{n}{i}" for n in names for i in range(1, 4)] + ["Title l1", "Title l2"]
            self.assertEqual([j.title for r in runs if r.user_id == 1 for j in r.jobs.values()], expected)
            self.assertEqual([r.name for r in runs if r.user_id == 1], [*names, "Later"])
            heavy = again.scheduler._waiting[Lane.HEAVY]
            await self.wait_for(lambda: len(heavy) + len(again.scheduler._downloading) == 12)
            mine = [j.title for j in heavy._lines.get(1, [])]
            started = [j.title for j in again.scheduler._downloading.values() if j.user_id == 1]
            self.assertEqual(started + mine, expected)
        finally:
            await again.__aexit__()

    async def test_states_are_visible(self):
        async with self.core(source=FakeSource(delay=0.2)) as core:
            run = await core.scheduler.submit(1, "A", links("a", "b", "c"))
            await self.wait_for(lambda: len(core.scheduler._downloading) == 2)
            states = sorted(j.state.value for j in run.jobs.values())
            self.assertEqual(states, [State.DOWNLOADING.value] * 2 + [State.QUEUED.value])
            self.assertEqual(core.scheduler.slots()["heavy"], {"busy": 2, "limit": 2, "waiting": 1})

    async def leftover(self, *names):
        """A process that died with batch A running: its first file is
        marked running in the saved queue."""
        old = self.core(source=FakeSource(delay=30), heavy_slots=1)
        await old.__aenter__()
        await old.scheduler.submit(1, "A", links(*names))
        await self.wait_for(lambda: old.source.started)
        await asyncio.sleep(0.05)
        await old.kill()

    async def test_batch_sent_during_boot_runs_once(self):
        await self.leftover("a1", "a2")
        async with self.core(source=FakeSource(delay=0.3)) as core:
            core.sync.ready.clear()  # the first pull from the remote is still running
            resuming = asyncio.create_task(core.scheduler.resume())
            await asyncio.sleep(0.05)
            b = await core.scheduler.submit(2, "B", links("b1", "b2"), force=True)
            await core.store.queue_running(next(iter(b.jobs.values())))  # it has started meanwhile
            core.sync.ready.set()
            runs = await resuming
            crashes = {r["position"] * (1 if r["batch_name"] == "A" else -1): r["crashes"]
                       for r in await core.db.rows("SELECT batch_name, position, crashes FROM queue")}
            await core.idle()
            self.assertEqual([r.name for r in runs], ["A"], "only the earlier process's batch is resumed")
            self.assertEqual((crashes[1], crashes[2]), (1, 0), "the file that was running when it died")
            self.assertEqual((crashes[-1], crashes[-2]), (0, 0), "a batch of this process is never blamed")
            for name in ("a1", "a2", "b1", "b2"):
                self.assertEqual(core.source.calls[f"http://x/{name}"], 1, name)
                self.assertEqual(core.storage.uploaded.count(f"http://x/{name}"), 1, name)
            self.assertEqual(b.counts[Outcome.UPLOADED], 2)
            await self.assert_nothing_left(core)

    async def test_leftover_queue_resumed_even_if_a_batch_started_first(self):
        await self.leftover("a1", "a2")
        async with self.core() as core:
            await core.scheduler.submit(2, "B", links("b1"))  # sent before the resume ran
            app = SimpleNamespace(scheduler=core.scheduler, reporter=None)
            app.announce = App.announce.__get__(app)
            self.assertEqual(await App.resume(app), 1)
            await core.idle()
            self.assertEqual(sorted(core.storage.uploaded), ["http://x/a1", "http://x/a2", "http://x/b1"])
            self.assertEqual(await App.resume(app), 0, "nothing is left to resume")
            await self.assert_nothing_left(core)

    async def test_resume_twice_takes_each_job_once(self):
        await self.leftover("a1", "a2", "a3")
        async with self.core(source=FakeSource(delay=0.05)) as core:
            first, second = await asyncio.gather(core.scheduler.resume(), core.scheduler.resume())
            self.assertEqual(sorted(r.total for r in first + second), [3])
            await core.idle()
            self.assertEqual(sorted(core.storage.uploaded), [f"http://x/a{i}" for i in (1, 2, 3)])

    async def test_a_clean_stop_keeps_a_crash_it_did_not_resume(self):
        await self.leftover("a1", "a2")
        async with self.core():  # nothing resumed (AUTO_RESUME off), then a clean stop
            pass
        async with self.core(source=FakeSource(delay=0.3)) as core:
            [run] = await core.scheduler.resume()
            crashes = {r["position"]: r["crashes"] for r in await core.db.rows("SELECT position, crashes FROM queue")}
            self.assertEqual(crashes, {1: 1, 2: 0}, "the file that was running when the first process died")
            await core.idle()
            self.assertEqual(run.counts[Outcome.UPLOADED], 2)
