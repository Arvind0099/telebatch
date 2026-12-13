"""A damaged library file or backup, a read before the library is open, an
upload the library can't record: nothing is lost and the boot never stops."""
import asyncio
import gzip
import shutil
import sqlite3
from pathlib import Path

from telebatch.db import integrity
from telebatch.db.integrity import (
    RepairFailed,
    RestoreFailed,
    SalvageError,
    SalvageTimeout,
    has_library,
    install,
    is_damage,
    quick_check,
    repair_in_place,
    salvage,
)
from telebatch.db.remote import MemoryRemote
from telebatch.db.sqlite import Database, NotReady
from telebatch.db.store import StoreError, restore_library, unpack_backup
from tests.helpers import Core, CoreTest, damage, fill, links

FILES = 6000


class IntegrityTest(CoreTest):
    async def backup_file(self, name="lib", count=FILES) -> Path:
        """A healthy library file, the way a backup carries it."""
        async with self.core(folder=self.folder / name) as core:
            await fill(core, count)
            packed = await core.store.make_backup(self.folder / f"{name}.db.gz")
        plain = self.folder / f"{name}.db"
        unpack_backup(packed, plain)
        return plain

    async def assert_stats(self, core):
        stats = await core.db.rows("SELECT batch_id, items FROM batch_stats WHERE items != 0 ORDER BY 1")
        real = await core.db.rows("SELECT batch_id, COUNT(*) AS items FROM batch_items WHERE deleted = 0 "
                                  "GROUP BY 1 ORDER BY 1")
        self.assertEqual(stats, real)

    # ── checking ────────────────────────────────────────────────────
    async def test_quick_check_and_what_counts_as_damage(self):
        plain = await self.backup_file()
        self.assertEqual(quick_check(plain), [])
        self.assertTrue(has_library(plain))
        damage(plain)
        self.assertTrue(quick_check(plain), "the damage was not noticed")
        garbage = self.folder / "garbage.db"
        garbage.write_bytes(b"x" * 8192)
        self.assertTrue(quick_check(garbage))
        with self.assertRaises(sqlite3.OperationalError):  # can't open: says nothing about a file
            quick_check(self.folder / "missing.db")
        self.assertFalse((self.folder / "missing.db").exists(), "a check never creates the file")
        empty = self.folder / "empty.db"
        empty.write_bytes(b"")
        self.assertFalse(has_library(empty) or has_library(self.folder / "missing.db"))
        self.assertTrue(is_damage(sqlite3.DatabaseError("database disk image is malformed")))
        self.assertTrue(is_damage(sqlite3.DatabaseError("file is not a database")))
        self.assertFalse(is_damage(sqlite3.OperationalError("database is locked")))
        self.assertFalse(is_damage(ValueError("malformed")))

    # ── salvage ─────────────────────────────────────────────────────
    async def test_salvage_keeps_what_can_be_read(self):
        plain = await self.backup_file()
        damage(plain)
        self.assertTrue(quick_check(plain))
        fresh = self.folder / "fresh" / "telebatch.db"
        fresh.parent.mkdir()
        report = salvage(plain, fresh)
        self.assertGreater(report.per_table["files"], 5000)
        self.assertGreater(report.unreadable, 0)
        self.assertEqual(report.per_table["batch_items"], FILES)
        self.assertEqual(quick_check(fresh), [])
        async with self.core(folder=fresh.parent) as again:
            self.assertGreater(await again.db.value("SELECT COUNT(*) FROM files"), 5000)
            await self.assert_stats(again)
            self.assertEqual((await again.store.totals())["items"], FILES)
            self.assertEqual([r["file_id"] for r in await again.store.search("Lecture 4321")][:1], ["f4321"])
            self.assertEqual(await again.db.value("SELECT value FROM meta WHERE key = 'needs_full_push'"), "1")
            # and it takes writes again: the thing that failed before
            await again.scheduler.submit(1, "Batch 0", links("new"))
            await again.idle()
            self.assertIn("http://x/new", again.storage.uploaded)
            self.assertEqual(await again.db.value("SELECT COUNT(*) FROM outbox"), 0, "no remote: nothing to send")

    async def test_salvage_refuses_what_it_can_not_use(self):
        plain = await self.backup_file(count=200)
        with self.assertRaises(SalvageTimeout):
            salvage(plain, self.folder / "slow.db", budget_s=0)
        self.assertFalse((self.folder / "slow.db").exists())
        future = self.folder / "future.db"
        shutil.copyfile(plain, future)
        conn = sqlite3.connect(future)
        conn.execute("PRAGMA user_version = 999")
        conn.close()
        with self.assertRaisesRegex(SalvageError, "newer"):
            salvage(future, self.folder / "x.db")
        header = self.folder / "header.db"
        shutil.copyfile(plain, header)
        data = bytearray(header.read_bytes())
        data[100:3100] = b"\xff" * 3000  # page 1: the table list itself
        header.write_bytes(bytes(data))
        with self.assertRaises(SalvageError):
            salvage(header, self.folder / "y.db")

    # ── installing a downloaded backup ──────────────────────────────
    async def test_install_checks_and_removes_stale_sidecars(self):
        plain = await self.backup_file(count=500)
        target = self.folder / "data" / "telebatch.db"
        target.parent.mkdir()
        for extra in integrity.sidecars(target):
            extra.write_bytes(b"from an older file")
        self.assertEqual(install(plain, target), "checked, no problem found")
        self.assertFalse(plain.exists())
        self.assertEqual([p.name for p in target.parent.iterdir()], ["telebatch.db"])
        async with self.core() as core:
            self.assertEqual(await core.db.value("SELECT COUNT(*) FROM files"), 500)
            with self.assertRaisesRegex(RuntimeError, "already open"):
                await core.db.install_file(plain)
            with self.assertRaisesRegex(RuntimeError, "already open"):
                await core.db.repair()

    async def test_install_salvages_a_damaged_backup(self):
        plain = await self.backup_file()
        damage(plain)
        target = self.folder / "data" / "telebatch.db"
        target.parent.mkdir()
        note = install(plain, target)
        self.assertTrue(note.startswith("was damaged:") and "rows copied" in note, note)
        self.assertEqual(quick_check(target), [])
        garbage = self.folder / "garbage.db"
        garbage.write_bytes(b"SQLite format 3\x00" + b"\xff" * 9000)
        with self.assertRaises(RestoreFailed):
            install(garbage, self.folder / "other.db")
        self.assertFalse((self.folder / "other.db").exists())

    # ── the gate ────────────────────────────────────────────────────
    async def test_nothing_connects_before_open(self):
        path = self.folder / "data" / "telebatch.db"
        db = Database(path)
        db.OPEN_WAIT = 0.2
        with self.assertRaisesRegex(NotReady, "still loading"):
            await db.value("SELECT 1")
        with self.assertRaisesRegex(RuntimeError, "before open"):
            db._connection(read_only=True)
        self.assertFalse(path.exists(), "an early read made the file: the restore would be skipped")
        db.OPEN_WAIT = 10
        early = asyncio.create_task(db.value("SELECT COUNT(*) FROM batch_stats"))
        await asyncio.sleep(0.05)
        self.assertFalse(early.done())
        await db.open()
        self.assertEqual(await early, 0, "the waiting read sees every table")
        await db.close()
        with self.assertRaisesRegex(NotReady, "stopping"):
            await db.value("SELECT 1")

    async def test_a_damaged_file_is_noticed_once(self):
        async with self.core() as core:
            await fill(core, 3000)
        damage(self.folder / "data" / "telebatch.db")
        calls = []
        async with self.core() as core:  # opens: the first page is fine
            core.db.on_damage.append(calls.append)
            self.assertEqual(core.db.damaged, "")
            for _ in range(2):
                with self.assertRaises(sqlite3.DatabaseError):
                    await core.db.rows("SELECT * FROM files")
            await asyncio.sleep(0.05)
            self.assertIn("malformed", core.db.damaged)
            self.assertEqual(len(calls), 1)
            state = await core.store.library_state()
            self.assertEqual(state["state"], "damaged")
            with self.assertRaisesRegex(StoreError, "damaged"):
                await core.store.make_backup(self.folder / "b.db.gz")
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), ["data"], "no .tmp or .gz left behind")

    # ── repairing the live file at start ────────────────────────────
    async def test_repair_in_place_keeps_the_damaged_files(self):
        async with self.core() as core:
            await fill(core, 3000)
            await core.store.housekeeping()  # checkpoint: the rows are in the main file
            await core.db.write(lambda c: c.execute("PRAGMA wal_autocheckpoint = 0") and None)
            await core.store.set("only-in-the-wal", 1)
            crashed = self.folder / "crashed"
            crashed.mkdir()
            for name in ("telebatch.db", "telebatch.db-wal", "telebatch.db-shm"):  # a copy as a crash leaves it
                shutil.copyfile(core.settings.data_dir / name, crashed / name)
        path = crashed / "telebatch.db"
        self.assertGreater((crashed / "telebatch.db-wal").stat().st_size, 0)
        self.assertIsNone(repair_in_place(path, "20261213-000000Z"), "a healthy file is left alone")
        self.assertTrue((crashed / "telebatch.db-wal").exists(), "the check never drops the -wal")
        damage(path)
        note = repair_in_place(path, "20261213-000000Z")
        self.assertIn("rows copied", note)
        names = sorted(p.name for p in crashed.iterdir())
        for kept in ("telebatch.db.damaged-20261213-000000Z", "telebatch.db.damaged-20261213-000000Z-wal"):
            self.assertIn(kept, names)
        self.assertEqual(quick_check(path), [])
        async with self.core(folder=crashed) as again:
            self.assertEqual(await again.store.get("only-in-the-wal"), 1, "committed data in the -wal is kept")
            self.assertGreater(await again.db.value("SELECT COUNT(*) FROM files"), 2500)

    async def test_repair_that_fails_moves_the_file_aside(self):
        path = self.folder / "data" / "telebatch.db"
        path.parent.mkdir()
        path.write_bytes(b"SQLite format 3\x00" + b"\xff" * 9000)
        with self.assertRaisesRegex(RepairFailed, "kept as telebatch.db.damaged-x"):
            repair_in_place(path, "x")
        self.assertFalse(path.exists())
        self.assertTrue((path.parent / "telebatch.db.damaged-x").exists())

    # ── restoring a fresh disk ──────────────────────────────────────
    async def test_restore_never_raises(self):
        async with self.core(folder=self.folder / "old") as old:
            await fill(old)
            packed = await old.store.make_backup(self.folder / "good.db.gz")
        plain = self.folder / "plain.db"
        unpack_backup(packed, plain)
        damage(plain)
        bad = self.folder / "bad.db.gz"
        bad.write_bytes(gzip.compress(plain.read_bytes()))
        garbage = self.folder / "garbage.db.gz"
        garbage.write_bytes(gzip.compress(b"SQLite format 3\x00" + b"x" * 5000))
        calls = []

        def serving(found):
            async def fetch():
                calls.append(1)
                if isinstance(found, Exception):
                    raise found
                if found is None:
                    return None
                download = self.folder / "download.db.gz"
                shutil.copyfile(found, download)
                return download
            return fetch

        def fresh(name):
            path = self.folder / name / "telebatch.db"
            path.parent.mkdir()
            (path.parent / "telebatch.db-wal").write_bytes(b"from an older file")
            return Database(path)

        result = await restore_library(fresh("a"), serving(bad))
        self.assertEqual(result.state, "salvaged")
        self.assertIn("rows copied", result.note)
        self.assertEqual(sorted(p.name for p in (self.folder / "a").iterdir()), ["telebatch.db"])
        result = await restore_library(fresh("b"), serving(garbage))
        self.assertEqual(result.state, "failed")
        self.assertTrue(result.kept.startswith("restore-failed-"), result.kept)
        self.assertFalse((self.folder / "b" / "telebatch.db").exists())
        calls.clear()
        result = await restore_library(fresh("c"), serving(ConnectionError("telegram is down")), pause=0.01)
        self.assertEqual((result.state, len(calls)), ("failed", 3))
        self.assertIn("could not be fetched", result.reason)
        self.assertEqual((await restore_library(fresh("d"), serving(None))).state, "none")
        self.assertEqual((await restore_library(Database(self.folder / "a" / "telebatch.db"), serving(packed))).state,
                         "none", "an existing library is never replaced")

    # ── backups ─────────────────────────────────────────────────────
    async def test_backup_is_checked_and_complete(self):
        remote = MemoryRemote()
        remote.fail = True  # the notes stay in the outbox
        async with self.core(remote=remote) as core:
            await core.scheduler.submit(1, "A", links("a"))
            await core.idle()
            await core.store.meta_set("restore_pending", "x")
            await core.store.meta_set("last_repair", "{}")
            self.assertGreater(await core.db.value("SELECT COUNT(*) FROM outbox"), 0)
            self.assertGreater((core.settings.data_dir / "telebatch.db-wal").stat().st_size, 0)
            (self.folder / "b.db.tmp").write_bytes(b"left by a crash")  # VACUUM INTO refuses an existing file
            packed = await core.store.make_backup(self.folder / "b.db.gz")
            self.assertEqual(await core.store.meta_get("restore_pending"), "x", "the live file keeps it")
        self.assertFalse((self.folder / "b.db.tmp").exists())
        plain = self.folder / "b.db"
        plain.write_bytes(gzip.decompress(packed.read_bytes()))
        conn = sqlite3.connect(plain)
        try:
            meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1, "the row in the -wal")
        finally:
            conn.close()
        self.assertEqual(meta["needs_full_push"], "1", "unsent notes were dropped: send everything once")
        self.assertNotIn("restore_pending", meta)
        self.assertNotIn("last_repair", meta)

    async def test_merge_salvages_a_damaged_backup(self):
        plain = await self.backup_file()
        damage(plain)
        async with self.core() as core:
            await core.store.meta_set("restore_pending", "the last one failed")
            counts = await core.store.merge_backup(plain)
            self.assertGreater(counts["files"], 5000)
            self.assertGreater(counts["unreadable"], 0)
            self.assertEqual(await core.store.meta_get("restore_pending"), "", "a restore that worked ends the pause")
            await self.assert_stats(core)
        self.assertEqual(sorted(p.name for p in self.folder.iterdir() if "restore" in p.name), [])

    # ── an upload the library can't record ──────────────────────────
    def refuse_uploads(self, core: Core, *, rescue_too: bool = True):
        """job_uploaded hits a damaged file (and, with `rescue_too`, so does
        the rescue's attempt to drop the queue row); everything else works."""
        real = core.db.write
        refused = ("job_uploaded", "rescue_upload") if rescue_too else ("job_uploaded",)

        async def write(fn):
            if any(name in getattr(fn, "__qualname__", "") for name in refused):
                raise sqlite3.DatabaseError("database disk image is malformed")
            return await real(fn)
        core.db.write = write

    async def test_rescue_journal_keeps_the_upload(self):
        async with self.core() as core:
            self.refuse_uploads(core)
            run = await core.scheduler.submit(1, "A", links("a", "b"))
            with self.assertLogs("telebatch.scheduler", "ERROR") as logs:
                await core.idle()
            self.assertFalse(any("attempt 2" in line for line in logs.output), "a damaged file is not retried")
            self.assertEqual(run.counts["uploaded"], 2)
            self.assertEqual(await core.db.value("SELECT COUNT(*) FROM files"), 0)
            self.assertEqual(await core.db.value("SELECT COUNT(*) FROM queue"), 2)
            self.assertEqual(core.store.rescued, 2)
            lines = core.store.rescue_path.read_text("utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            known = core.source.file_id("http://x/a")
            self.assertEqual(await core.store.known_files([known]), {known}, "another batch won't upload it again")
            uploaded = list(core.storage.uploaded)
        journal = core.store.rescue_path  # a crash in the middle of a line:
        journal.write_text(journal.read_text("utf-8") + '{"v": 1, "changes": [["files", "torn', "utf-8")
        async with self.core() as again:
            self.assertFalse(again.store.rescue_path.exists())
            self.assertEqual(await again.db.value("SELECT COUNT(*) FROM files"), 2)
            self.assertEqual(await again.db.value("SELECT COUNT(*) FROM queue"), 0)
            self.assertEqual((await again.store.totals())["items"], 2)
            self.assertEqual(await again.db.value("SELECT COUNT(*) FROM events WHERE outcome = 'uploaded'"), 2)
            self.assertEqual(await again.scheduler.resume(), [])
            self.assertEqual(again.storage.uploaded, [])
        self.assertEqual(sorted(uploaded), ["http://x/a", "http://x/b"])

    async def test_rescue_goes_straight_to_the_remote(self):
        remote = MemoryRemote()
        async with self.core(remote=remote) as core:
            await core.sync.ready.wait()
            self.refuse_uploads(core, rescue_too=False)
            core.store.rescue_path.mkdir()  # the journal can't be written either
            await core.scheduler.submit(1, "A", links("a"))
            with self.assertLogs("telebatch.db", "ERROR"):
                await core.idle()
            self.assertIn(core.source.file_id("http://x/a"), remote.tables["files"])
            self.assertEqual(len(remote.tables["batch_items"]), 1)
            self.assertEqual(core.store.rescued, 1)
            self.assertEqual(await core.db.value("SELECT COUNT(*) FROM queue"), 0, "the file took the delete")
            core.store.rescue_path.rmdir()
        self.assertEqual(remote.tables.get("queue", {}), {}, "a clean stop does not push the row back")
        async with self.core(remote=remote, folder=self.folder / "fresh") as again:
            await again.sync.ready.wait()
            self.assertEqual(await again.scheduler.resume(), [], "known through the remote: not uploaded again")

    async def test_recorded_nowhere_is_said_loudly(self):
        async with self.core() as core:
            self.refuse_uploads(core)
            core.store.rescue_path.mkdir()
            await core.scheduler.submit(1, "A", links("a"))
            with self.assertLogs("telebatch.scheduler", "ERROR") as logs:
                await core.idle()
            self.assertTrue(any("recorded NOWHERE" in line for line in logs.output))
            self.assertEqual(await core.db.value("SELECT COUNT(*) FROM queue"), 1, "the next start does it again")
