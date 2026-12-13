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

Append a script to `MIGRATIONS` in `db/schema.py`; never edit an old one. New synced
columns also go into `SYNCED`. Migrations run at start, one transaction each. A database
made by a newer version is refused instead of damaged.

## Another backend instead of MongoDB

Implement the four coroutines of `Remote` in `db/remote.py` (`prepare`, `push`, `pull`,
`close`) and a `fingerprint`. `MemoryRemote` shows how little that is.
