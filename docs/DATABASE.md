# Database

```
memory (LRU, TTL)   microseconds   what was asked recently
      ↓
SQLite (WAL)        < 1 ms         everything; the source for all reads
      ↓ outbox, in the background, in bulk
MongoDB (optional)                 a second home that survives a lost disk
      +
Telegram backup     daily          a third one, for free
```

## SQLite without blocking

`db/sqlite.py` has one writer thread and two reader threads. A unit of work is a plain
function that gets a connection and runs entirely on that thread:

```python
await db.write(lambda c: c.execute("UPDATE …"))   # one transaction: all or nothing
rows = await db.rows("SELECT …")                   # readers never wait for the writer
```

Transactions can't interleave and a cancelled task can't leave one half open.

## Tables

| Table | What | Synced |
|---|---|---|
| `files` | one row per stored file (id = hash of the link's identity) | yes |
| `batches`, `batch_items` | batches and which files they list; a file can be in several | yes |
| `batch_stats` | number of files per batch, kept by triggers | – |
| `queue` | unfinished work | yes |
| `failures` | what failed and why, newest 3,000 | yes |
| `kv` | settings, users, thumbnails, cookies | yes |
| `events` | how every file ended, newest 5,000 | – |
| `items_fts` | full-text index of titles (if SQLite has FTS5) | – |
| `outbox`, `meta` | bookkeeping of the sync | – |

Triggers fill `batch_stats`, `items_fts` and `outbox`, so no code path can forget them.

## Sync rules

1. Every change leaves one note per row in `outbox`. Notes survive restarts and
   outages.
2. Pushing sends the *current* row and never overwrites a newer one.
3. Pulling asks only for rows newer than the last pull.
4. **Merging is additive.** The newer row wins; nothing is removed because one side
   doesn't have it.
5. A different MongoDB (or the first one) gets the complete library once.

## Changing the schema

A migration is a SQL script in `MIGRATIONS` (`db/schema.py`). Its place in the list is
its number; a database remembers the last one it ran in `PRAGMA user_version`. At start
every missing one runs, each in its own transaction. A database made by a newer build
is refused instead of damaged.

To change the schema:

1. **Append one new script** at the end of `MIGRATIONS`. Never edit, reorder or remove
   an old one: databases out there already ran it. A test pins migration 1.
2. **Make it independent.** Migrations are written in parallel on separate branches,
   and a merge may put two of them in either order. Don't use a table or column that
   another unmerged migration adds. No `BEGIN`/`COMMIT` inside (each script already
   runs in one transaction).
3. **Only add**: tables, indexes, columns with a default
   (`ALTER TABLE t ADD COLUMN c TEXT NOT NULL DEFAULT ''`). Don't drop or rename what
   older code or an older backup may still use.
4. Run `python -m pytest tests/test_schema.py`. A fresh database and one upgraded from
   the first release must come out identical, and every synced table must have its
   outbox triggers.

A new **synced** table (copied to MongoDB) also needs:

* `id TEXT PRIMARY KEY` and `updated_at REAL NOT NULL` (the newer row wins), plus
  `deleted INTEGER NOT NULL DEFAULT 0` if rows can go away (deleting is marking);
* `outbox_triggers("my_table")` at the end of its own migration. Migration 1 creates
  the triggers of the first six tables only and never changes;
* its columns in `SYNCED` (MongoDB's `updated_at` index is made from that list);
* a value in `_DEFAULTS` (`db/sync.py`) for a NOT NULL column whose default is not `""`,
  or `0.0` for `*_at` / `ts`;
* its name in `LIBRARY` if backups should carry it and the start-up pull should bring
  it back. Tables that only matter while the bot runs stay out.

A new column of a synced table: `ALTER TABLE` in a new migration, the column in
`SYNCED`, and a `_DEFAULTS` value if needed. Old backups still merge, because only the
columns both sides have are copied.

```python
_NOTES = """
CREATE TABLE notes (
    id TEXT PRIMARY KEY, user_id INTEGER NOT NULL DEFAULT 0, text TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL, deleted INTEGER NOT NULL DEFAULT 0);
CREATE INDEX notes_user ON notes(user_id, deleted);
""" + outbox_triggers("notes")

SYNCED = {..., "notes": ("id", "user_id", "text", "updated_at", "deleted")}

MIGRATIONS: list[str] = [
    _V1 + outbox_triggers(*_V1_SYNCED),  # 1: the first release (never edit)
    _NOTES,                              # 2: notes
]
```

Two branches that both appended a migration conflict on that line when merged: keep
both, in either order, then run the tests. A database made by an unmerged branch may
have had the other numbering; start such a test database from scratch.

## Another backend instead of MongoDB

Implement the four coroutines of `Remote` in `db/remote.py` (`prepare`, `push`, `pull`,
`close`) and a `fingerprint`. `MemoryRemote` shows how little that is.
