"""Keeps SQLite and the remote (MongoDB) in step, in the background.

    write → SQLite (instant) → outbox note (trigger) → pushed later, in bulk

The bot never waits for the remote. If it is down, notes pile up in the
outbox (one per changed row, so it stays small) and are sent when it is back,
also after a restart.

Pulling only asks for rows newer than the last pull, and merging is
additive: the newer version of a row wins and NOTHING is ever removed
because one side does not have it. Deletions travel as rows marked
`deleted`, so they are real information and not an absence.
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable

from telebatch.db.remote import Remote
from telebatch.db.schema import LIBRARY, PRIVATE, SYNCED
from telebatch.db.sqlite import Database

LOG = logging.getLogger("telebatch.sync")

PUSH_CHUNK = 500
PULL_CHUNK = 500
IDLE_SECONDS = 2.0       # let a burst of writes gather into one push
OVERLAP_SECONDS = 600.0  # re-read a little: clocks and late pushes


def chunks(items: list, size: int):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def merge_sql(table: str) -> str:
    """Upsert that only lets a NEWER row replace an existing one."""
    columns = SYNCED[table]
    updates = ", ".join(f"{c} = excluded.{c}" for c in columns if c != "id")
    return (f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))}) "
            f"ON CONFLICT (id) DO UPDATE SET {updates} "
            f"WHERE excluded.updated_at > {table}.updated_at")


_DEFAULTS = {"deleted": 0, "locked": 0, "resolved": 0, "size": 0, "position": 0, "crashes": 0,
             "user_id": 0, "parts": "[]", "payload": "{}", "state": "queued"}
_DEFAULTS.update(forced=0, total=0, uploaded=0, existing=0, failed=0, cancelled=0)  # api_batches


def row_values(table: str, row: dict) -> tuple:
    out = []
    for column in SYNCED[table]:
        value = row.get(column)
        if value is None:
            value = _DEFAULTS.get(column, 0.0 if column.endswith("_at") or column == "ts" else "")
        if not isinstance(value, (str, int, float)):
            value = str(value)
        out.append(value)
    return tuple(out)


class SyncEngine:
    def __init__(self, db: Database, remote: Remote | None):
        self.db, self.remote = db, remote
        self.ready = asyncio.Event()  # the first pull is over (or impossible)
        self._wake = asyncio.Event()
        self._pushing = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self.last_push = 0.0
        self.last_pull = 0.0
        self.last_error = ""
        # Called after foreign rows came in (a pull that brought kv rows, a
        # /restore), so memory that mirrors the database can catch up.
        self.on_merged: list[Callable[[], Awaitable[object]]] = []

    @property
    def enabled(self) -> bool:
        return self.remote is not None

    async def start(self) -> None:
        if not self.remote:
            # Without a remote the outbox is off; if one is added later,
            # needs_full_push makes the whole library go up once.
            await self.db.write(lambda c: (
                c.execute("UPDATE meta SET value = '1' WHERE key IN ('mute', 'needs_full_push')"),
                c.execute("DELETE FROM outbox")))
            self.ready.set()
            return

        def arm(c: sqlite3.Connection) -> bool:
            meta = dict(c.execute("SELECT key, value FROM meta").fetchall())
            full = meta["needs_full_push"] == "1" or meta.get("remote") != self.remote.fingerprint
            if full:
                c.execute("DELETE FROM meta WHERE key LIKE 'pulled:%'")
                c.execute("INSERT INTO meta VALUES ('remote', ?) ON CONFLICT (key) DO UPDATE SET "
                          "value = excluded.value", (self.remote.fingerprint,))
                for table in SYNCED:
                    c.execute(f"INSERT INTO outbox (tbl, id) SELECT '{table}', id FROM {table} AS t WHERE NOT EXISTS "
                              f"(SELECT 1 FROM outbox o WHERE o.tbl = '{table}' AND o.id = t.id)")
            c.execute("UPDATE meta SET value = '0' WHERE key IN ('mute', 'needs_full_push')")
            return full
        if await self.db.write(arm):
            LOG.info("First sync with this remote: the local library will be uploaded")
        self._task = asyncio.create_task(self._run(), name="sync")

    def nudge(self) -> None:
        """Something was written: push soon."""
        self._wake.set()

    async def _run(self) -> None:
        delay, pulled = 2.0, False
        while True:
            try:
                if not pulled:
                    await self.remote.prepare()
                    # Our own unsent changes first, so the pull can't hand
                    # back an older version of something we just changed.
                    await self.push_all()
                    await self.pull_all()
                    pulled = True
                    self.ready.set()
                await self.push_all()
                self.last_error, delay = "", 2.0
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.last_error = f"{type(e).__name__}: {e}"[:300]
                LOG.warning("Remote unavailable, retrying in %.0fs: %s", delay, self.last_error)
                self.ready.set()  # work with what we have; the outbox remembers
                await asyncio.sleep(delay)
                delay = min(delay * 2, 120)
                continue
            # asyncio.timeout, not wait_for: on Python 3.11 wait_for can
            # swallow a cancel that arrives in the same moment.
            try:
                async with asyncio.timeout(60):
                    await self._wake.wait()
            except TimeoutError:
                pass
            self._wake.clear()
            await asyncio.sleep(IDLE_SECONDS)

    # ── push ────────────────────────────────────────────────────────
    async def push_all(self) -> int:
        # One at a time: two pushes side by side could let an older copy of
        # a row arrive after a newer one.
        async with self._pushing:
            return await self._push_all()

    async def _push_all(self) -> int:
        sent = 0
        while True:
            notes, changes = await self.db.read(self._collect)
            if not notes:
                return sent
            await self.remote.push(changes)
            # Delete by sequence number: if a row changed again meanwhile its
            # note got a new number and survives.
            await self.db.write(lambda c, notes=notes: c.executemany(
                "DELETE FROM outbox WHERE seq = ?", [(n,) for n in notes]) and None)
            sent += len(notes)
            self.last_push = time.time()

    @staticmethod
    def _collect(c: sqlite3.Connection):
        notes = c.execute("SELECT seq, tbl, id FROM outbox ORDER BY seq LIMIT ?", (PUSH_CHUNK,)).fetchall()
        changes = []
        for _, table, key in notes:
            row = c.execute(f"SELECT {', '.join(SYNCED[table])} FROM {table} WHERE id = ?", (key,)).fetchone()
            changes.append((table, key, dict(row) if row else None))
        return [n["seq"] for n in notes], changes

    # ── pull ────────────────────────────────────────────────────────
    async def pull_all(self) -> dict[str, int]:
        counts = {}
        started = time.time()
        for table in (*LIBRARY, "queue", *PRIVATE):
            mark = f"pulled:{table}"
            since = float(await self.db.value("SELECT value FROM meta WHERE key = ?", (mark,), 0) or 0)
            since = 0.0 if table == "queue" else max(0.0, since - OVERLAP_SECONDS)
            counts[table] = 0
            async for rows in self.remote.pull(table, since, PULL_CHUNK):
                merged = await self.db.write(lambda c, rows=rows, t=table: merge_rows(c, t, rows))
                counts[table] += merged
                if merged and table == "kv":
                    # At once, before `ready` (the first pull's settings apply
                    # before work starts) and before a later table can fail:
                    # a retried pull finds these rows merged and counts 0.
                    await self.after_merge()
            await self.db.write(lambda c, m=mark: c.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (m, str(started))) and None)
        self.last_pull = time.time()
        LOG.info("Pulled from remote in %.1fs: %s", self.last_pull - started,
                 ", ".join(f"{n} {t}" for t, n in counts.items() if n) or "nothing new")
        return counts

    async def after_merge(self) -> None:
        """Tell everyone who mirrors database rows in memory. Never raises."""
        for callback in list(self.on_merged):
            try:
                await callback()
            except Exception:
                LOG.exception("After-merge callback %r failed", callback)

    async def status(self) -> dict:
        pending = await self.db.value("SELECT COUNT(*) FROM outbox", default=0)
        return {"enabled": self.enabled, "pending": pending, "last_push": self.last_push,
                "last_pull": self.last_pull, "error": self.last_error, "ready": self.ready.is_set()}

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            try:
                async with asyncio.timeout(8):
                    await self.push_all()
            except Exception as e:
                LOG.warning("Last push skipped (%s); it will be sent on the next start", type(e).__name__)
        if self.remote:
            await self.remote.close()


def merge_rows(c: sqlite3.Connection, table: str, rows: list[dict]) -> int:
    """Apply foreign rows without echoing them back through the outbox.

    A row deleted here whose delete is not pushed yet (its note is still in
    the outbox) is not brought back: jobs that end during the start-up pull
    delete their queue rows, and a resurrected row would be pushed again and
    resumed at the next start. Rows that exist here keep newer-wins."""
    muted = c.execute("SELECT value FROM meta WHERE key = 'mute'").fetchone()[0]
    c.execute("UPDATE meta SET value = '1' WHERE key = 'mute'")
    sql = merge_sql(table)
    pending = _pending_deletes(c, table, [str(row["id"]) for row in rows if row.get("id")])
    applied = 0
    for row in rows:
        if row.get("id") and str(row["id"]) not in pending:
            applied += c.execute(sql, row_values(table, row)).rowcount > 0
    c.execute("UPDATE meta SET value = ? WHERE key = 'mute'", (muted,))
    return applied


def _pending_deletes(c: sqlite3.Connection, table: str, ids: list[str]) -> set[str]:
    """Which of these ids were deleted here and not pushed yet. Asked for the
    pulled ids only: after a full-push arm every row has a note."""
    found: set[str] = set()
    for part in chunks(ids, 400):
        marks = ",".join("?" * len(part))
        found.update(r[0] for r in c.execute(
            f"SELECT o.id FROM outbox o WHERE o.tbl = ? AND o.id IN ({marks}) "
            f"AND NOT EXISTS (SELECT 1 FROM {table} t WHERE t.id = o.id)", (table, *part)))
    return found
