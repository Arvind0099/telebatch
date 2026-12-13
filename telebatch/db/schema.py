"""The SQLite schema, its triggers and its migrations.

Two things are done by triggers so that no code path can forget them:

* `batch_stats`  one summary row per batch. Lists and totals read this table
                 only, so they stay instant with millions of entries.
* `outbox`       every change to a synced table leaves a note here. The sync
                 engine reads the notes and copies the rows to MongoDB.

Changing the schema: append ONE new script to `MIGRATIONS`, never edit or
reorder an old one (docs/DATABASE.md, "Changing the schema"). A new synced
table brings its own outbox triggers: `outbox_triggers("my_table")` at the
end of its script.
"""
from __future__ import annotations

import re
import sqlite3

# Synced tables and their columns. `id` is always the primary key and
# `updated_at` decides which version of a row is newer.
SYNCED: dict[str, tuple[str, ...]] = {
    "files": ("id", "url", "title", "kind", "source", "quality", "size", "parts",
              "created_at", "updated_at", "deleted"),
    "batches": ("id", "name", "locked", "note", "created_at", "updated_at", "deleted"),
    "batch_items": ("id", "batch_id", "file_id", "position", "title", "updated_at", "deleted"),
    "queue": ("id", "user_id", "batch_id", "batch_name", "position", "payload", "state",
              "crashes", "updated_at", "owner"),
    "failures": ("id", "ts", "user_id", "batch_id", "batch_name", "title", "url", "stage",
                 "reason", "detail", "command", "payload", "resolved", "updated_at"),
    "kv": ("id", "value", "updated_at", "deleted"),
    "api_keys": ("id", "user_id", "name", "hint", "digest", "created_at", "last_used_at",
                 "updated_at", "deleted"),
    "api_batches": ("id", "key_id", "key_name", "user_id", "name", "batch_id", "quality", "forced",
                    "total", "uploaded", "existing", "failed", "cancelled", "state", "note",
                    "client_ref", "created_at", "finished_at", "updated_at"),
    # Pages shared as links. Synced so they survive a lost disk, but never in
    # a backup (PRIVATE, not LIBRARY): `html` and `text` are gzip + base64.
    "shares": ("id", "kind", "title", "html", "text", "size", "created_at", "expires_at",
               "updated_at", "deleted"),
}

# The library: what a backup carries and what two databases can merge.
LIBRARY = ("files", "batches", "batch_items", "failures", "kv")

# Synced and pulled at start, but never in a backup: a backup is a file in a
# chat, and one made before a key was deleted (or a link revoked) would bring
# that key (or the shared page) back.
PRIVATE = ("api_keys", "api_batches", "shares")

_V1 = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT INTO meta VALUES ('mute', '1'), ('needs_full_push', '1');

CREATE TABLE files (
    id TEXT PRIMARY KEY, url TEXT NOT NULL, title TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'document', source TEXT NOT NULL DEFAULT '',
    quality TEXT NOT NULL DEFAULT '', size INTEGER NOT NULL DEFAULT 0,
    parts TEXT NOT NULL DEFAULT '[]', created_at REAL NOT NULL, updated_at REAL NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0);
CREATE INDEX files_created ON files(created_at);

CREATE TABLE batches (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, locked INTEGER NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0);
CREATE INDEX batches_name ON batches(name COLLATE NOCASE);

CREATE TABLE batch_items (
    id TEXT PRIMARY KEY, batch_id TEXT NOT NULL, file_id TEXT NOT NULL,
    position INTEGER NOT NULL DEFAULT 0, title TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL, deleted INTEGER NOT NULL DEFAULT 0);
CREATE INDEX items_batch ON batch_items(batch_id, deleted, position);
CREATE INDEX items_file ON batch_items(file_id);

CREATE TABLE batch_stats (batch_id TEXT PRIMARY KEY, items INTEGER NOT NULL DEFAULT 0);

CREATE TABLE queue (
    id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, batch_id TEXT NOT NULL,
    batch_name TEXT NOT NULL, position INTEGER NOT NULL, payload TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'queued', crashes INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL);
CREATE INDEX queue_order ON queue(user_id, batch_id, position);

CREATE TABLE failures (
    id TEXT PRIMARY KEY, ts REAL NOT NULL, user_id INTEGER NOT NULL DEFAULT 0,
    batch_id TEXT NOT NULL DEFAULT '', batch_name TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '', url TEXT NOT NULL DEFAULT '', stage TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '',
    command TEXT NOT NULL DEFAULT '', payload TEXT NOT NULL DEFAULT '{}',
    resolved INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL);
CREATE INDEX failures_ts ON failures(ts);
CREATE INDEX failures_user ON failures(user_id, resolved);

CREATE TABLE kv (
    id TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at REAL NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0);

CREATE TABLE events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, user_id INTEGER NOT NULL DEFAULT 0,
    batch_name TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '');

CREATE TABLE outbox (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, tbl TEXT NOT NULL, id TEXT NOT NULL,
    UNIQUE (tbl, id));

CREATE TRIGGER items_ins AFTER INSERT ON batch_items BEGIN
    INSERT INTO batch_stats (batch_id) SELECT NEW.batch_id
        WHERE NOT EXISTS (SELECT 1 FROM batch_stats WHERE batch_id = NEW.batch_id);
    UPDATE batch_stats SET items = items + (NEW.deleted = 0) WHERE batch_id = NEW.batch_id;
END;
CREATE TRIGGER items_upd AFTER UPDATE ON batch_items
    WHEN OLD.deleted != NEW.deleted OR OLD.batch_id != NEW.batch_id BEGIN
    UPDATE batch_stats SET items = items - (OLD.deleted = 0) WHERE batch_id = OLD.batch_id;
    INSERT INTO batch_stats (batch_id) SELECT NEW.batch_id
        WHERE NOT EXISTS (SELECT 1 FROM batch_stats WHERE batch_id = NEW.batch_id);
    UPDATE batch_stats SET items = items + (NEW.deleted = 0) WHERE batch_id = NEW.batch_id;
END;
CREATE TRIGGER items_del AFTER DELETE ON batch_items BEGIN
    UPDATE batch_stats SET items = items - (OLD.deleted = 0) WHERE batch_id = OLD.batch_id;
END;
"""


# The tables migration 1 created, frozen. Migration 1 must never change, so
# it can't follow SYNCED: a table added there later gets its triggers from
# its own migration instead.
_V1_SYNCED = ("files", "batches", "batch_items", "queue", "failures", "kv")


def outbox_triggers(*tables: str) -> str:
    """SQL for the outbox triggers of these synced tables, for the migration
    that creates them:

        _V2 = "CREATE TABLE notes (id TEXT PRIMARY KEY, ...);" + outbox_triggers("notes")

    Each insert, update and delete then leaves a note the sync engine sends
    to MongoDB (only while `meta.mute` is '0', so merges are not echoed)."""
    for table in tables:
        if not re.fullmatch(r"[a-z_][a-z0-9_]*", table):
            raise ValueError(f"not a table name: {table!r}")
    # DELETE + INSERT instead of INSERT OR REPLACE: inside a trigger the
    # conflict policy of the outer statement would win.
    out = []
    for table in tables:
        for event, row in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD")):
            out.append(f"""
CREATE TRIGGER outbox_{table}_{event.lower()} AFTER {event} ON {table}
    WHEN (SELECT value FROM meta WHERE key = 'mute') = '0' BEGIN
    DELETE FROM outbox WHERE tbl = '{table}' AND id = {row}.id;
    INSERT INTO outbox (tbl, id) VALUES ('{table}', {row}.id);
END;""")
    return "\n".join(out)


# Full-text search over item titles. Marks (Mn/Mc) count as letters, or words
# in Indic scripts would be cut at every vowel sign.
_V1_FTS = """
CREATE VIRTUAL TABLE items_fts USING fts5(
    title, content='batch_items', content_rowid='rowid',
    tokenize="unicode61 categories 'L* N* Co Mn Mc'");
CREATE TRIGGER fts_ins AFTER INSERT ON batch_items BEGIN
    INSERT INTO items_fts (rowid, title) VALUES (NEW.rowid, NEW.title);
END;
CREATE TRIGGER fts_del AFTER DELETE ON batch_items BEGIN
    INSERT INTO items_fts (items_fts, rowid, title) VALUES ('delete', OLD.rowid, OLD.title);
END;
CREATE TRIGGER fts_upd AFTER UPDATE OF title ON batch_items WHEN OLD.title != NEW.title BEGIN
    INSERT INTO items_fts (items_fts, rowid, title) VALUES ('delete', OLD.rowid, OLD.title);
    INSERT INTO items_fts (rowid, title) VALUES (NEW.rowid, NEW.title);
END;
"""

# Which process a saved queue row belongs to (Store.boot_id). A start resumes
# only rows of earlier processes: a batch sent while the bot boots is never
# loaded a second time, and its running file is never blamed for a crash.
_QUEUE_OWNER = "ALTER TABLE queue ADD COLUMN owner TEXT NOT NULL DEFAULT '';"

# The batch API (core/apibatches.py, web/apiv1.py). Keys are stored as their
# SHA-256 only. api_batches counts every outcome of a submission in the
# transaction that records it (store._event), so its numbers survive crashes.
_API = """
CREATE TABLE api_keys (
    id TEXT PRIMARY KEY, user_id INTEGER NOT NULL DEFAULT 0, name TEXT NOT NULL DEFAULT '',
    hint TEXT NOT NULL DEFAULT '', digest TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL,
    last_used_at REAL NOT NULL DEFAULT 0, updated_at REAL NOT NULL, deleted INTEGER NOT NULL DEFAULT 0);

CREATE TABLE api_batches (
    id TEXT PRIMARY KEY, key_id TEXT NOT NULL DEFAULT '', key_name TEXT NOT NULL DEFAULT '',
    user_id INTEGER NOT NULL DEFAULT 0, name TEXT NOT NULL DEFAULT '', batch_id TEXT NOT NULL DEFAULT '',
    quality TEXT NOT NULL DEFAULT '', forced INTEGER NOT NULL DEFAULT 0, total INTEGER NOT NULL DEFAULT 0,
    uploaded INTEGER NOT NULL DEFAULT 0, existing INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0, cancelled INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'open', note TEXT NOT NULL DEFAULT '', client_ref TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL, finished_at REAL NOT NULL DEFAULT 0, updated_at REAL NOT NULL);
CREATE INDEX api_batches_key ON api_batches(key_id, created_at);
CREATE INDEX api_batches_state ON api_batches(state, created_at);
""" + outbox_triggers("api_keys", "api_batches")

# Shared pages (web/share.py). `id` is the SHA-256 of the link's token: the
# token itself is never stored, so no copy of the database opens a link.
_SHARES = """
CREATE TABLE shares (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '',
    html TEXT NOT NULL DEFAULT '', text TEXT NOT NULL DEFAULT '', size INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL, expires_at REAL NOT NULL DEFAULT 0, updated_at REAL NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0);
CREATE INDEX shares_alive ON shares(deleted, expires_at);
""" + outbox_triggers("shares")

# Migration n brings a database to `PRAGMA user_version` n. Each script runs
# in its own transaction (no BEGIN/COMMIT inside) and must stand on its own:
# migrations are written in parallel, and a merge may put them in any order.
MIGRATIONS: list[str] = [
    _V1 + outbox_triggers(*_V1_SYNCED),  # 1: the first release (never edit)
    _QUEUE_OWNER,                         # queue.owner: rows of this process are not resumed
    _API,                                 # batch API: keys and submissions
    _SHARES,                              # shared pages (dashboard Share)
    # Append new scripts here, one per change.
]


def has_fts(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'items_fts'").fetchone() is not None


def migrate(conn: sqlite3.Connection) -> int:
    """Bring the database to the newest version, one transaction per step."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > len(MIGRATIONS):
        raise RuntimeError(f"The database was made by a newer TeleBatch (schema {version}, "
                           f"this build knows {len(MIGRATIONS)}). Update the bot.")
    for number, script in enumerate(MIGRATIONS[version:], start=version + 1):
        conn.executescript(f"BEGIN IMMEDIATE;\n{script}\nPRAGMA user_version = {number};\nCOMMIT;")
    if not has_fts(conn):
        try:
            conn.executescript(f"BEGIN IMMEDIATE;\n{_V1_FTS}\n"
                               "INSERT INTO items_fts (items_fts) VALUES ('rebuild');\nCOMMIT;")
        except sqlite3.OperationalError:  # SQLite built without FTS5: search falls back to LIKE
            if conn.in_transaction:
                conn.execute("ROLLBACK")
    return len(MIGRATIONS)
