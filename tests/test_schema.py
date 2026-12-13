"""Migrations: a fresh database and an upgraded old one must end up the same,
and the first migration must never change."""
import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from telebatch.db import schema
from telebatch.db.remote import MemoryRemote
from telebatch.db.sqlite import Database
from telebatch.db.store import Store
from telebatch.db.sync import SyncEngine

# sha256 of migration 1 as the first release shipped it. If this fails,
# migration 1 was edited: undo that and append a new migration instead.
V1_SHA256 = "b267745c2d6931942a6a91e59fee3065cc92b5481cc81783458cd0ea0c969608"
V1_TABLES = ("files", "batches", "batch_items", "queue", "failures", "kv")


def connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


def layout(conn: sqlite3.Connection) -> list[tuple]:
    """Every table, index and trigger with its SQL, spacing ignored."""
    rows = conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master "
                        "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name").fetchall()
    return [(r["type"], r["name"], r["tbl_name"], " ".join((r["sql"] or "").split())) for r in rows]


def build_v1(path: Path) -> sqlite3.Connection:
    """A database exactly as the first release made it, with some data."""
    conn = connect(path)
    with mock.patch.object(schema, "MIGRATIONS", schema.MIGRATIONS[:1]):
        schema.migrate(conn)
    conn.execute("INSERT INTO files (id, url, created_at, updated_at) VALUES ('f1', 'https://a/b', 1, 1)")
    conn.execute("INSERT INTO kv (id, value, updated_at) VALUES ('k', '1', 1)")
    return conn


class SchemaTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def open(self, name: str) -> sqlite3.Connection:
        conn = connect(self.folder / name)
        self.addCleanup(conn.close)
        return conn

    def test_migration_1_never_changes(self):
        self.assertEqual(hashlib.sha256(schema.MIGRATIONS[0].encode()).hexdigest(), V1_SHA256)
        with mock.patch.dict(schema.SYNCED, {"later": ("id", "updated_at")}):
            # a synced table added later must not leak into migration 1
            self.assertEqual(schema.outbox_triggers(*V1_TABLES), schema.MIGRATIONS[0][len(schema._V1):])

    def test_fresh_and_upgraded_databases_are_the_same(self):
        fresh = self.open("fresh.db")
        self.assertEqual(schema.migrate(fresh), len(schema.MIGRATIONS))
        old = build_v1(self.folder / "old.db")
        self.addCleanup(old.close)
        self.assertEqual(old.execute("PRAGMA user_version").fetchone()[0], 1)
        schema.migrate(old)
        for conn in (fresh, old):
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], len(schema.MIGRATIONS))
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(layout(old), layout(fresh))
        self.assertEqual(old.execute("SELECT url FROM files WHERE id = 'f1'").fetchone()[0], "https://a/b")
        self.assertEqual(schema.migrate(old), len(schema.MIGRATIONS), "running it again changes nothing")
        self.assertEqual(layout(old), layout(fresh))

    def test_every_synced_table_is_complete(self):
        conn = self.open("fresh.db")
        schema.migrate(conn)
        triggers = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")}
        for table, columns in schema.SYNCED.items():
            info = {r["name"]: r for r in conn.execute(f"PRAGMA table_info({table})")}
            self.assertTrue(set(columns) <= set(info), f"{table} lacks {set(columns) - set(info)}")
            self.assertEqual(info["id"]["pk"], 1, f"{table}.id must be the primary key")
            self.assertIn("updated_at", info, table)
            for event in ("insert", "update", "delete"):
                self.assertIn(f"outbox_{table}_{event}", triggers,
                              f"{table} has no outbox trigger: end its migration with outbox_triggers({table!r})")
        self.assertTrue(set(schema.LIBRARY) <= set(schema.SYNCED))

    def test_a_newer_database_is_refused(self):
        conn = self.open("future.db")
        schema.migrate(conn)
        conn.execute(f"PRAGMA user_version = {len(schema.MIGRATIONS) + 1}")
        with self.assertRaisesRegex(RuntimeError, "newer TeleBatch"):
            schema.migrate(conn)

    def test_helper_names_are_checked(self):
        for bad in ("", "a b", "x; DROP TABLE files", "Files", "1x"):
            with self.assertRaises(ValueError, msg=bad):
                schema.outbox_triggers(bad)


NOTES = ("id", "text", "updated_at", "deleted")
NOTES_MIGRATION = ("CREATE TABLE notes (id TEXT PRIMARY KEY, text TEXT NOT NULL DEFAULT '', "
                   "updated_at REAL NOT NULL, deleted INTEGER NOT NULL DEFAULT 0);" + schema.outbox_triggers("notes"))


class NewSyncedTableTest(unittest.IsolatedAsyncioTestCase):
    """How a later wave adds a synced table: one appended migration that ends
    with outbox_triggers(), plus its columns in SYNCED."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        for patcher in (mock.patch.object(schema, "MIGRATIONS", [*schema.MIGRATIONS, NOTES_MIGRATION]),
                        mock.patch.dict(schema.SYNCED, {"notes": NOTES})):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_upgrade_and_push(self):
        old = self.folder / "old.db"
        build_v1(old).close()  # made by the first release, before "notes" existed
        remote = MemoryRemote()
        db = Database(old)
        sync = SyncEngine(db, remote)
        store = Store(db, sync)
        await db.open()
        await sync.start()
        try:
            await store._write(lambda c: c.execute(
                "INSERT INTO notes (id, text, updated_at) VALUES ('n1', 'hello', 5)") and None)
            await sync.ready.wait()
            await sync.push_all()
            self.assertEqual(remote.tables["notes"]["n1"]["text"], "hello")
            self.assertEqual(remote.tables["files"]["f1"]["url"], "https://a/b")  # the first full sync
        finally:
            await sync.stop()
            await db.close()
        fresh = connect(self.folder / "fresh.db")
        schema.migrate(fresh)
        upgraded = connect(old)
        try:
            self.assertEqual(layout(upgraded), layout(fresh))
        finally:
            fresh.close()
            upgraded.close()
