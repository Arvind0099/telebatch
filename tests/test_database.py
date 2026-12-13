import asyncio
import gzip
import sqlite3
import time
from pathlib import Path

from telebatch.core.models import Job, Lane, Part
from telebatch.db.apitables import ApiTables
from telebatch.db.remote import MemoryRemote
from telebatch.db.sqlite import Database
from telebatch.db.store import StoreError, restore_library
from tests.helpers import Core, CoreTest, links


def job(n, batch_id="b", name="B", user=1, title=None):
    return Job(user_id=user, batch_id=batch_id, batch_name=name, position=n, title=title or f"Lecture {n}",
               url=f"http://x/{n}", file_id=f"f{n}", quality="720", lane=Lane.HEAVY)


async def upload(core: Core, n, batch="B", title=None):
    batch_id = await core.store.batch_for(batch)
    await core.store.job_uploaded(job(n, batch_id, batch, title=title), [Part(-1001, n, f"https://t.me/c/1/{n}", 10)],
                                  "video", "fake")
    return batch_id


async def api_batch(core: Core, batch_id: str, total: int = 5, state: str = "open", created: float = 1.0):
    await core.db.write(lambda c: c.execute(
        "INSERT INTO api_batches (id, key_id, key_name, user_id, name, total, state, created_at, updated_at) "
        "VALUES (?, 'k1', 'Script', 1, 'B', ?, ?, ?, ?)", (batch_id, total, state, created, created)) and None)


KEY_ROW = {"id": "a1b2c3d4e5f6", "user_id": 1, "name": "Nightly", "hint": "tbk_abcd…", "digest": "d" * 64}


class DatabaseTest(CoreTest):
    async def assert_stats(self, core):
        stats = await core.db.rows("SELECT batch_id, items FROM batch_stats WHERE items != 0 ORDER BY 1")
        real = await core.db.rows("SELECT batch_id, COUNT(*) AS items FROM batch_items WHERE deleted = 0 "
                                  "GROUP BY 1 ORDER BY 1")
        self.assertEqual(stats, real)

    async def test_transaction_is_all_or_nothing(self):
        async with self.core() as core:
            def bad(c):
                c.execute("INSERT INTO kv VALUES ('a', '1', 1, 0)")
                raise RuntimeError("boom")
            with self.assertRaises(RuntimeError):
                await core.db.write(bad)
            self.assertIsNone(await core.store.get("a"))
            await core.store.set("a", 1)  # the writer is usable again
            self.assertEqual(await core.store.get("a"), 1)

    async def test_cancelled_writer_does_not_break_the_next(self):
        async with self.core() as core:
            tasks = [asyncio.create_task(core.store.set(f"k{i}", i)) for i in range(50)]
            await asyncio.sleep(0)
            for task in tasks[::2]:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await core.store.set("after", True)
            self.assertTrue(await core.store.get("after"))

    async def test_loop_is_never_held(self):
        async with self.core() as core:
            now = time.time()
            await core.db.write(lambda c: c.executemany(
                "INSERT INTO files (id, url, created_at, updated_at) VALUES (?, 'u', ?, ?)",
                [(f"f{i}", now, now) for i in range(60_000)]) and None)
            worst, stop = 0.0, False

            async def heartbeat():
                nonlocal worst
                while not stop:
                    t = time.perf_counter()
                    await asyncio.sleep(0)
                    worst = max(worst, time.perf_counter() - t)
            beat = asyncio.create_task(heartbeat())
            await core.db.write(lambda c: c.execute("UPDATE files SET title = id || 'x'") and None)
            await core.db.rows("SELECT COUNT(*) FROM files WHERE title LIKE '%9x'")
            stop = True
            await beat
            self.assertLess(worst, 0.25)

    async def test_library_operations(self):
        async with self.core() as core:
            a = await upload(core, 1, "Physics (Core) 100%")
            await upload(core, 2, "physics (core) 100%")  # names compare without case
            b = await upload(core, 1, "Chemistry")
            self.assertNotEqual(a, b)
            page, total = await core.store.batches_page("100%")
            self.assertEqual((total, page[0]["items"]), (1, 2))
            self.assertEqual((await core.store.batches_page("1_0%"))[1], 0)  # % and _ are literal
            with self.assertRaises(StoreError):
                await core.store.rename_batch(a, "chemistry")
            with self.assertRaises(StoreError):
                await core.store.rename_batch(a, "   ")
            self.assertEqual(await core.store.rename_batch(a, "  New   name "), "New name")
            # file 1 is in both batches: removing it from one keeps it known
            self.assertEqual(await core.store.remove_items(a, ["f1"]), 1)
            self.assertEqual(await core.store.known_files(["f1", "f2"]), {"f1", "f2"})
            self.assertEqual(await core.store.delete_batch(b), 1)
            self.assertEqual(await core.store.known_files(["f1", "f2"]), {"f2"})
            await self.assert_stats(core)
            # and it can come back
            await upload(core, 1, "Chemistry")
            self.assertEqual(await core.store.known_files(["f1"]), {"f1"})
            await self.assert_stats(core)

    async def test_search_handles_indic_words_and_odd_input(self):
        async with self.core() as core:
            await upload(core, 1, title="भारत का इतिहास (हिंदी माध्यम)")
            await upload(core, 2, title='Optics "part" 2 - 100%')
            self.assertEqual([r["file_id"] for r in await core.store.search("हिंदी")], ["f1"])
            self.assertEqual([r["file_id"] for r in await core.store.search("opt part")], ["f2"])
            for odd in ('"', "AND OR", "a* ^b", "%", "-x", "()", ""):
                await core.store.search(odd)

    async def test_fast_at_half_a_million_entries(self):
        async with self.core() as core:
            now, batches, per = time.time(), 1700, 290

            def fill(c):
                c.executemany("INSERT INTO batches (id, name, created_at, updated_at) VALUES (?,?,?,?)",
                              [(f"b{b}", f"Batch {b:04d} कोर्स", now, now) for b in range(batches)])
                for b in range(batches):
                    c.executemany("INSERT INTO batch_items (id, batch_id, file_id, position, title, updated_at) "
                                  "VALUES (?,?,?,?,?,?)",
                                  [(f"b{b}:f{b}-{i}", f"b{b}", f"f{b}-{i}", i, f"Lecture {i}", now) for i in range(per)])
            await core.db.write(fill)
            worst = 0.0
            for call in (lambda: core.store.batches_page("", 600, 30), lambda: core.store.batches_page("12", 0, 30),
                         lambda: core.store.batches_page("", 0, 30, "size"),
                         lambda: core.store.totals(), lambda: core.store.items_page("b900", "", 250, 50),
                         lambda: core.store.known_files([f"f{i}-1" for i in range(400)])):
                t = time.perf_counter()
                await call()
                worst = max(worst, time.perf_counter() - t)
            self.assertLess(worst, 0.5)
            self.assertEqual((await core.store.totals())["items"], batches * per)

    async def test_backup_round_trip(self):
        async with self.core() as core:
            await upload(core, 1)
            await core.store.set("secret:cookies", "session=1")
            await core.store.set("user:1", {"quality": "480"})
            await core.store.queue_add([job(9)])
            backup = await core.store.make_backup(self.folder / "backup.db.gz")
        raw = gzip.decompress(backup.read_bytes())
        self.assertNotIn(b"session=1", raw)

        async def fetch():
            return backup
        target = self.folder / "fresh" / "telebatch.db"
        result = await restore_library(Database(target), fetch)
        self.assertEqual((result.state, result.note), ("restored", "checked, no problem found"))
        result = await restore_library(Database(target), fetch)
        self.assertEqual(result.state, "none", "never replaces an existing database")
        async with self.core(folder=self.folder / "fresh") as again:
            self.assertEqual(await again.store.known_files(["f1"]), {"f1"})
            self.assertEqual((await again.store.get("user:1"))["quality"], "480")
            self.assertEqual(await again.db.value("SELECT COUNT(*) FROM queue"), 0)

    async def test_merge_backup_only_adds(self):
        async with self.core(folder=self.folder / "old") as old:
            for n in range(1, 6):
                await upload(old, n, "Old")
            backup = await old.store.make_backup(self.folder / "old.db.gz")
        async with self.core() as core:
            await upload(core, 3, "New", title="newer title")
            counts = await core.store.merge_backup(backup)
            self.assertEqual(counts["files"], 4)
            self.assertEqual((await core.store.file("f3"))["title"], "newer title")
            self.assertEqual((await core.store.totals()), {"batches": 2, "items": 6, "locked": 0})
            again = await core.store.merge_backup(backup)
            self.assertEqual(sum(again.values()), 0)
            await self.assert_stats(core)
            junk = self.folder / "junk.db.gz"
            for content in (b"hello", gzip.compress(b"not a database"), gzip.compress(b"SQLite format 3\x00" + b"x" * 500)):
                junk.write_bytes(content)
                with self.assertRaises(StoreError):
                    await core.store.merge_backup(junk)
            other = sqlite3.connect(self.folder / "other.db")
            other.execute("CREATE TABLE t (x)")
            other.close()
            with self.assertRaisesRegex(StoreError, "not a TeleBatch"):
                await core.store.merge_backup(self.folder / "other.db")
            self.assertEqual((await core.store.totals())["items"], 6)

    async def test_kv_returns_copies_and_remembers_absence(self):
        async with self.core() as core:
            await core.store.set("list", [1])
            (await core.store.get("list")).append(2)
            self.assertEqual(await core.store.get("list"), [1])
            self.assertEqual(await core.store.get("none", "x"), "x")
            await core.store.set("none", 0)
            self.assertEqual(await core.store.get("none", "x"), 0)
            await core.store.unset("none")
            self.assertEqual(await core.store.get("none", "x"), "x")

    async def test_kv_ids_match_the_prefix_exactly(self):
        async with self.core() as core:
            for key in ("thumb:5", "thumb:default:video", "thumb;next", "thumbs", "THUMB:6", "thumb:7"):
                await core.store.set(key, {"jpg": "x"})
            await core.store.unset("thumb:7")
            self.assertEqual(await core.store.kv_ids("thumb:"), ["thumb:5", "thumb:default:video"])
            self.assertEqual(await core.store.kv_ids("thumb:", limit=1), ["thumb:5"])
            with self.assertRaises(ValueError):
                await core.store.kv_ids("")

    async def test_housekeeping(self):
        async with self.core() as core:
            await core.db.write(lambda c: c.executemany(
                "INSERT INTO events (ts, outcome) VALUES (?, 'uploaded')", [(i,) for i in range(5200)]) and None)
            for n in range(520):
                await api_batch(core, f"done{n:04}", state="done", created=1000 + n)
            for n in range(3):
                await api_batch(core, f"open{n}", created=n)  # older than all of them, but open
            await core.store.housekeeping()
            self.assertEqual(await core.db.value("SELECT COUNT(*) FROM events"), 5000)
            self.assertEqual(await core.db.value("SELECT COUNT(*) FROM api_batches WHERE state = 'open'"), 3)
            kept = [r["id"] for r in await core.db.rows("SELECT id FROM api_batches WHERE state = 'done' ORDER BY id")]
            self.assertEqual((len(kept), kept[0]), (500, "done0020"), "the newest 500 finished ones")

    async def test_api_counts_are_part_of_each_outcome(self):
        """Counted in the transaction that records the outcome, so a crash
        can't make them disagree; files without a tag touch nothing."""
        async with self.core() as core:
            await api_batch(core, "t1")
            await api_batch(core, "t2")
            tagged = [job(n) for n in range(1, 6)]
            for j in tagged:
                j.tag = "t1"
            plain = job(9)
            await core.store.job_uploaded(tagged[0], [Part(-1001, 1, "", 10)], "video", "fake")
            await core.store.jobs_existing([tagged[1], tagged[2]])
            tagged[3].reason = "gone"
            await core.store.job_failed(tagged[3])
            await core.store.jobs_cancelled([tagged[4], plain])
            await core.store.job_uploaded(plain, [Part(-1001, 2, "", 10)], "video", "fake")
            rows = {r["id"]: dict(r) for r in await core.db.rows(
                "SELECT id, uploaded, existing, failed, cancelled FROM api_batches")}
            self.assertEqual(rows["t1"], {"id": "t1", "uploaded": 1, "existing": 2, "failed": 1, "cancelled": 1})
            self.assertEqual(rows["t2"], {"id": "t2", "uploaded": 0, "existing": 0, "failed": 0, "cancelled": 0})
            failed = await core.db.value("SELECT payload FROM failures")
            self.assertIn('"tag": "t1"', failed)

    async def test_backups_never_carry_api_keys(self):
        """A backup made before a key was deleted must not bring it back."""
        async with self.core(remote=MemoryRemote()) as core:
            await upload(core, 1)
            tables = ApiTables(core.store)
            await tables.add_key(KEY_ROW)
            await api_batch(core, "t1")
            backup = await core.store.make_backup(self.folder / "backup.db.gz")
            self.assertEqual(len(await tables.keys()), 1, "the live database keeps them")
        raw = gzip.decompress(backup.read_bytes())
        self.assertNotIn(KEY_ROW["digest"].encode(), raw)
        plain = self.folder / "plain.db"
        plain.write_bytes(raw)
        conn = sqlite3.connect(plain)
        try:
            for table in ("api_keys", "api_batches", "outbox", "queue"):
                self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0, table)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1)
        finally:
            conn.close()


class SyncTest(CoreTest):
    async def settle(self, core):
        async with asyncio.timeout(10):
            while not core.sync.ready.is_set():
                await asyncio.sleep(0.01)
        await core.sync.push_all()

    def rows(self, remote, table):
        return remote.tables.get(table, {})

    async def test_everything_reaches_the_remote(self):
        remote = MemoryRemote()
        async with self.core(remote=remote) as core:
            await core.scheduler.submit(1, "A", links("a", "b", "gone"))
            await core.idle()
            await self.settle(core)
            self.assertEqual(len(self.rows(remote, "files")), 2)
            self.assertEqual(len(self.rows(remote, "queue")), 0)
            self.assertEqual(len(self.rows(remote, "failures")), 1)
            self.assertEqual(await core.db.value("SELECT COUNT(*) FROM outbox"), 0)

    async def test_fresh_disk_is_filled_from_the_remote(self):
        remote = MemoryRemote()
        async with self.core(remote=remote) as core:
            for n in range(1, 30):
                await upload(core, n, f"B{n % 3}")
            await core.store.set("user:1", {"q": 1})
            await core.store.queue_add([job(77)])
            await self.settle(core)
        async with self.core(remote=remote, folder=self.folder / "fresh") as again:
            self.assertEqual(len(await again.store.known_files([f"f{n}" for n in range(1, 30)])), 29)
            self.assertEqual((await again.store.totals())["items"], 29)
            self.assertEqual(await again.store.get("user:1"), {"q": 1})
            resume, _ = await again.store.queue_load(2)
            self.assertEqual([j.file_id for j in resume], ["f77"])

    async def test_api_tables_come_back_from_the_remote(self):
        remote = MemoryRemote()
        async with self.core(remote=remote) as core:
            tables = ApiTables(core.store)
            await tables.add_key(KEY_ROW)
            await tables.add_key({**KEY_ROW, "id": "000000000002", "name": "Old", "digest": "e" * 64})
            await api_batch(core, "t1", total=3)
            await core.db.write(lambda c: c.execute("UPDATE api_batches SET uploaded = 2, updated_at = 5 "
                                                    "WHERE id = 't1'") and None)
            self.assertTrue(await tables.delete_key("000000000002"))
            self.assertFalse(await tables.delete_key("000000000002"), "once")
            await self.settle(core)
            self.assertEqual(self.rows(remote, "api_keys")["000000000002"]["deleted"], 1)
        async with self.core(remote=remote, folder=self.folder / "fresh") as again:
            await self.settle(again)
            tables = ApiTables(again.store)
            self.assertEqual([k["name"] for k in await tables.keys()], ["Nightly"], "a deleted key stays deleted")
            self.assertEqual((await tables.keys())[0]["digest"], KEY_ROW["digest"])
            row = await tables.batch("t1")
            self.assertEqual((row["total"], row["uploaded"], row["failed"], row["state"]), (3, 2, 0, "open"))

    async def test_pull_does_not_echo(self):
        remote = MemoryRemote()
        async with self.core(remote=remote) as core:
            await upload(core, 1)
            await self.settle(core)
        async with self.core(remote=remote, folder=self.folder / "fresh") as again:
            await self.settle(again)
            pushes = remote.pushes
            await again.sync.push_all()
            self.assertEqual(remote.pushes, pushes)
            self.assertEqual(await again.db.value("SELECT value FROM meta WHERE key = 'mute'"), "0")

    async def test_remote_outage_is_invisible(self):
        remote = MemoryRemote()
        remote.fail = True
        async with self.core(remote=remote) as core:
            run = await core.scheduler.submit(1, "A", links("a", "b"))
            await core.idle()
            self.assertEqual(run.open, 0)
            self.assertGreater(await core.db.value("SELECT COUNT(*) FROM outbox"), 0)
            self.assertTrue(core.sync.last_error)
        remote.fail = False
        async with self.core(remote=remote) as again:  # the notes survived the restart
            await self.settle(again)
            self.assertEqual(len(self.rows(remote, "files")), 2)

    async def test_partial_remote_never_shrinks_the_library(self):
        remote = MemoryRemote()
        async with self.core() as core:  # built up without a remote
            for n in range(1, 101):
                await upload(core, n)
        for boot in range(3):
            async with self.core(remote=remote) as core:
                await self.settle(core)
                self.assertEqual((await core.store.totals())["items"], 100, f"boot {boot}")
                remote.tables["files"] = dict(list(remote.tables["files"].items())[:10])  # somebody lost data
        self.assertEqual(len(remote.tables["batches"]), 1)

    async def test_deletions_travel(self):
        remote = MemoryRemote()
        async with self.core() as core:
            batch_id = await upload(core, 1)
            backup = await core.store.make_backup(self.folder / "b.db.gz")
        async with self.core(remote=remote) as core:
            await core.store.delete_batch(batch_id)
            await self.settle(core)
        # A server restored from the OLD backup learns about the deletion.
        target = self.folder / "fresh" / "telebatch.db"

        async def fetch():
            return backup
        self.assertEqual((await restore_library(Database(target), fetch)).state, "restored")
        async with self.core(remote=remote, folder=self.folder / "fresh") as again:
            await self.settle(again)
            self.assertEqual(await again.store.known_files(["f1"]), set())
            self.assertEqual((await again.store.totals())["batches"], 0)

    async def test_newer_row_wins(self):
        remote = MemoryRemote()
        async with self.core(remote=remote) as core:
            batch_id = await upload(core, 1)
            await self.settle(core)
            remote.tables["batches"][batch_id].update(name="stale", updated_at=1.0)
            await core.sync.pull_all()
            self.assertEqual((await core.store.batch(batch_id))["name"], "B")
            remote.tables["batches"][batch_id].update(name="edited", updated_at=time.time() + 5)
            await core.sync.pull_all()
            self.assertEqual((await core.store.batch(batch_id))["name"], "edited")

    async def test_switching_to_another_remote_uploads_everything(self):
        first, second = MemoryRemote("one"), MemoryRemote("two")
        async with self.core(remote=first) as core:
            await upload(core, 1)
            await self.settle(core)
        async with self.core(remote=second) as core:
            await self.settle(core)
            self.assertIn("f1", self.rows(second, "files"))

    async def test_pull_does_not_resurrect_a_local_delete(self):
        remote = MemoryRemote()
        async with self.core(remote=remote) as core:
            await self.settle(core)
            queued, failed = job(5), job(6)
            failed.reason = "HTTP Error 404"
            await core.store.queue_add([queued])
            await core.store.job_failed(failed)
            await core.sync.push_all()
            self.assertEqual((len(self.rows(remote, "queue")), len(self.rows(remote, "failures"))), (1, 1))
            core.sync._task.cancel()  # the deletes below are not pushed yet when the pull comes
            await asyncio.gather(core.sync._task, return_exceptions=True)
            await core.store.queue_drop([queued.id])
            await core.store.clear_failures()
            await core.sync.pull_all()
            self.assertEqual(await core.db.value("SELECT COUNT(*) FROM queue"), 0, "the job came back")
            self.assertEqual(await core.db.value("SELECT COUNT(*) FROM failures"), 0, "the failure came back")
            await core.sync.push_all()
            self.assertEqual((self.rows(remote, "queue"), self.rows(remote, "failures")), ({}, {}))
            # a row that exists here still takes a newer version from the remote
            await core.store.queue_add([queued])
            await core.sync.push_all()
            remote.tables["queue"][queued.id].update(state="running", updated_at=time.time() + 5)
            await core.sync.pull_all()
            self.assertEqual(await core.db.value("SELECT state FROM queue"), "running")

    async def test_change_during_push_is_not_lost(self):
        remote = MemoryRemote()
        async with self.core(remote=remote) as core:
            batch_id = await upload(core, 1)
            original = remote.push

            async def slow_push(changes):
                await original(changes)
                if not getattr(remote, "poked", False):
                    remote.poked = True
                    await core.store.update_batch(batch_id, note="changed meanwhile")
            remote.push = slow_push
            await core.sync.push_all()
            self.assertEqual(remote.tables["batches"][batch_id]["note"], "changed meanwhile")


class PathTest(CoreTest):
    async def test_database_folder_is_created(self):
        async with self.core(folder=self.folder / "a" / "b" / "c") as core:
            self.assertTrue(Path(core.settings.db_path).exists())
