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

Nothing connects before `open()`. A connection creates the file, and a file made early
(a dashboard request while the bot boots) would keep the newest backup from being
restored onto a fresh disk. Until `open()` has run every migration, a unit of work
waits (`Database.OPEN_WAIT`, 25 s) and then raises `NotReady`: the dashboard answers
503, the bot "starting". `install_file()` and `repair()` work only before `open()`.

## Tables

| Table | What | Synced |
|---|---|---|
| `files` | one row per stored file (id = hash of the link's identity) | yes |
| `batches`, `batch_items` | batches and which files they list; a file can be in several | yes |
| `batch_stats` | number of files per batch, kept by triggers | – |
| `queue` | unfinished work; `owner` is the process that runs it | yes |
| `failures` | what failed and why, newest 3,000 | yes |
| `kv` | live settings (`setting:<key>`), users, thumbnails (`thumb:<user>`, defaults `thumb:default:video` / `:document`), cookies and variables (`secret:…`, never in a backup) | yes |
| `api_keys` | keys of the batch API: name, who it acts as, the key's SHA-256 (never the key) | yes, never in a backup |
| `api_batches` | batches sent through the API, their counts and state; open ones plus the newest 500 finished | yes, never in a backup |
| `events` | how every file ended, newest 5,000 | – |
| `shares` | shared links: the SHA-256 of the token, the page and its text (gzip), expiry. Expired and revoked ones are emptied at once and removed after 30 days | yes, but never in a backup |
| `items_fts` | full-text index of titles (if SQLite has FTS5) | – |
| `outbox`, `meta` | bookkeeping of the sync | – |

Triggers fill `batch_stats`, `items_fts` and `outbox`, so no code path can forget them.

`kv` keys that start with `secret:` (the cookie file, `secret:vars` with the shared
variables, `secret:vars:<user id>` with a user's own) are synced to MongoDB but never
go into a Telegram backup. On a new disk they come back only from MongoDB, so the
variables are loaded after its first pull (`SyncEngine.ready`).

A `queue` row's `payload` (JSON) holds what is needed to queue the job again, and `seq`:
its place in the file it came with. The batches of one file are saved in one go (the same
`updated_at`); after a restart they are resumed by their oldest row, then by `seq`, so a
file of several batches continues in file order.

A default thumbnail is `{"jpg": base64, "width", "height", "size", "updated"}`: a JPEG of
at most 320 px, so it travels with the library (MongoDB, backups). The file in
`data/thumbs/` is only a copy, written again when the disk was wiped.

### Live settings in `kv`

A setting changed with `/control` or the *Settings* page is one row,
`id = "setting:<key>"`, `value` = its JSON value in the unit shown (`job_timeout`
in minutes). No row means "the environment's value". *Back to default* marks the
row `deleted = 1` (a tombstone) instead of removing it, so an older copy in MongoDB
or in a backup can't bring the old value back. Rows that don't parse (an unknown
key, a value out of range) are skipped with a warning; the default applies.
`Store.items("setting:", strip=True)` reads them straight from SQLite (not the kv cache).
After a pull that brought kv rows, and after `/restore`, `SyncEngine.after_merge()`
lets the settings (and the kv cache) catch up, before `sync.ready` on the first pull.
No migration is needed to add a setting.

## Sync rules

1. Every change leaves one note per row in `outbox`. Notes survive restarts and
   outages.
2. Pushing sends the *current* row and never overwrites a newer one.
3. Pulling asks only for rows newer than the last pull.
4. **Merging is additive.** The newer row wins; nothing is removed because one side
   doesn't have it.
   `shares` is synced so a link outlives a restart, but it is in `PRIVATE`, so
   `make_backup` leaves it out: a backup goes to Telegram, a shared page is nobody's
   library, and an old backup must not bring a revoked link back.
5. A different MongoDB (or the first one) gets the complete library once.
6. A row deleted here whose delete is not pushed yet is not brought back by a pull
   (jobs that end during the start-up pull delete their queue rows). Rows that exist
   here keep "the newer one wins".

## The saved queue and restarts

Every process has its own `Store.boot_id`, and the queue rows it writes carry it in
`owner`. Resuming (automatic or `/resume`) charges a crash to, loads and claims only
rows of **earlier** processes, in one transaction. A batch sent while the bot boots is
never loaded a second time, its running file is never blamed for a crash, and two
resumes at once can't both take a row. A clean stop marks only its own running rows
as queued again.

Two processes on one MongoDB would resume each other's queue: run one at a time
(on Heroku keep *preboot* off).

## When the file is damaged

"Database disk image is malformed" happens: a full disk, a hard kill at the wrong
moment, a bad volume, a damaged backup. TeleBatch never uses such a file as it is,
and never lets it stop the start.

* **At start** (`DB_CHECK_ON_START`, on by default) an existing file is checked with
  `PRAGMA quick_check`, together with its `-wal` (committed data). A damaged one is
  **salvaged**: every row that can still be read is copied into a fresh file, and the
  damaged file (with its `-wal`/`-shm`) is kept as `telebatch.db.damaged-<UTC time>`.
  If nothing can be saved it is moved aside the same way and the bot starts as on a
  fresh disk.
* **A fresh disk** restores the newest (pinned) backup: fetched with retries, checked,
  salvaged if damaged. Stale `-wal`/`-shm` files next to the target are removed first:
  SQLite would replay them onto the restored file. If the backup can't be used, the
  bot starts with an empty library and remembers why (`restore_pending`); the
  download is kept as `restore-failed-<UTC time>.db.gz`. With MongoDB the first sync
  brings the library back anyway.
* **Salvage** (`db/integrity.py`) builds the new file with the bot's own migrations,
  never from the damaged file's table list (the full-text index has shadow tables,
  and triggers would be doubled). It reads every table by rowid ranges with
  `NOT INDEXED` (a damaged index can't hide rows) and goes row by row over a damaged
  stretch. `batch_stats` and the search index are rebuilt by their triggers. The new
  file has no outbox: it sends everything to MongoDB once and pulls everything back.
  A table that is neither synced nor filled by a trigger must be listed in
  `integrity.COPY_ORDER`, or a salvage leaves it empty.
* **Backups are checked** before they are packed. Nothing is backed up (and nothing
  pinned) while the file is damaged, or while a restore is pending: an automatic
  backup would otherwise pin a nearly empty library over the good one. `/restore`
  (a reply to that backup) ends the wait; `/backup force` (or "Back up anyway" on the
  dashboard) pins the current library instead.
* **An upload Telegram accepted is never lost.** When its record can't be written
  (damage, or three failed attempts) it goes to `rescue.jsonl` next to the database
  and, with MongoDB, straight to it (the outbox is inside the file that failed). The
  next start writes the journal into the library before anything is resumed, so the
  file is not uploaded again.
* The owners get one Telegram message per kind of trouble; the *System* page shows the
  state of the library file. `/restart` repairs a file that was damaged while running.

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
  it back. Tables that only matter while the bot runs stay out;
* or its name in `PRIVATE` if the start-up pull should bring it back but a backup must
  never carry it (`api_keys`: a backup made before a key was deleted would revive it;
  `shares` the same for a revoked link).
  `make_backup` empties these tables in its copy.

A new column of a synced table: `ALTER TABLE` in a new migration, the column in
`SYNCED`, and a `_DEFAULTS` value if needed. Old backups still merge, because only the
columns both sides have are copied.

A new table that is not synced holds data a salvage must copy? Add it to
`integrity.COPY_ORDER` (synced tables are copied anyway; tables kept by triggers, like
`batch_stats`, must not be).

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
