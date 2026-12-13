"""The two tables of the batch API: `api_keys` and `api_batches`.

Small tables (at most 20 live keys; open submissions plus the newest 500
finished ones), each query a single statement on an index. Their counters
are NOT written here: `store._event` adds every outcome in the transaction
that records it.
"""
from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from typing import Any

from telebatch.db.store import Store

OPEN = "open"
FINISHED = ("done", "cancelled", "interrupted")
# Columns a submission may change after it was made.
_SETTABLE = frozenset({"batch_id", "state", "note", "finished_at"})


class ApiTables:
    def __init__(self, store: Store):
        self.store = store
        self.db = store.db

    async def _write(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        result = await self.db.write(fn)
        self.store.sync.nudge()  # the tables are synced: push soon
        return result

    # ── keys ────────────────────────────────────────────────────────
    async def keys(self) -> list[dict]:
        """Live keys, oldest first, digest included (for the key check only)."""
        return await self.db.rows("SELECT id, user_id, name, hint, digest, created_at, last_used_at "
                                  "FROM api_keys WHERE deleted = 0 ORDER BY created_at")

    async def add_key(self, row: dict) -> None:
        now = time.time()
        await self._write(lambda c: c.execute(
            "INSERT INTO api_keys (id, user_id, name, hint, digest, created_at, last_used_at, updated_at, deleted) "
            "VALUES (?, ?, ?, ?, ?, ?, 0, ?, 0)",
            (row["id"], row["user_id"], row["name"], row["hint"], row["digest"], now, now)) and None)

    async def delete_key(self, key_id: str) -> bool:
        """A mark, so the deletion travels to MongoDB and can't come back.
        The digest goes too: nothing is left that could match a key."""
        return await self._write(lambda c: c.execute(
            "UPDATE api_keys SET deleted = 1, digest = '', updated_at = ? WHERE id = ? AND deleted = 0",
            (time.time(), key_id)).rowcount > 0)

    async def key_seen(self, key_id: str, ts: float) -> None:
        await self._write(lambda c: c.execute(
            "UPDATE api_keys SET last_used_at = ?, updated_at = ? WHERE id = ? AND deleted = 0",
            (ts, time.time(), key_id)) and None)

    # ── submissions ─────────────────────────────────────────────────
    async def add_batch(self, row: dict) -> None:
        columns = ("id", "key_id", "key_name", "user_id", "name", "batch_id", "quality", "forced", "total",
                   "client_ref", "created_at", "updated_at")
        values = tuple(row[c] for c in columns)
        await self._write(lambda c: c.execute(
            f"INSERT INTO api_batches ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})", values) and None)

    async def remove_batch(self, batch_id: str) -> None:
        await self._write(lambda c: c.execute("DELETE FROM api_batches WHERE id = ?", (batch_id,)) and None)

    async def set_batch(self, batch_id: str, **fields) -> None:
        wrong = set(fields) - _SETTABLE
        if wrong:
            raise ValueError(f"not settable: {sorted(wrong)}")
        sets = ", ".join(f"{k} = ?" for k in fields)
        await self._write(lambda c: c.execute(f"UPDATE api_batches SET {sets}, updated_at = ? WHERE id = ?",
                                              (*fields.values(), time.time(), batch_id)) and None)

    async def finish(self, batch_id: str, state: str, note: str = "") -> bool:
        """Only an open submission is finished, and only once."""
        now = time.time()
        return await self._write(lambda c: c.execute(
            "UPDATE api_batches SET state = ?, note = ?, finished_at = ?, updated_at = ? WHERE id = ? AND state = ?",
            (state, note, now, now, batch_id, OPEN)).rowcount > 0)

    async def batch(self, batch_id: str, key_id: str | None = None) -> dict | None:
        if key_id is None:
            return await self.db.row("SELECT * FROM api_batches WHERE id = ?", (batch_id,))
        return await self.db.row("SELECT * FROM api_batches WHERE id = ? AND key_id = ?", (batch_id, key_id))

    async def by_ref(self, key_id: str, ref: str, since: float) -> dict | None:
        """The submission a program already made with this Idempotency-Key."""
        return await self.db.row("SELECT * FROM api_batches WHERE key_id = ? AND client_ref = ? AND created_at > ? "
                                 "ORDER BY created_at DESC LIMIT 1", (key_id, ref, since))

    async def page(self, key_id: str | None, state: str = "all", offset: int = 0,
                   limit: int = 20) -> tuple[list[dict], int]:
        """Newest first. `key_id` None: every key's (the dashboard)."""
        clauses, args = [], []
        if key_id is not None:
            clauses.append("key_id = ?")
            args.append(key_id)
        if state == "open":
            clauses.append("state = 'open'")
        elif state == "finished":
            clauses.append("state != 'open'")
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""

        def work(c: sqlite3.Connection):
            total = c.execute(f"SELECT COUNT(*) FROM api_batches {where}", args).fetchone()[0]
            rows = c.execute(f"SELECT * FROM api_batches {where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                             (*args, limit, offset)).fetchall()
            return [dict(r) for r in rows], total
        return await self.db.read(work)

    async def open_count(self, key_id: str | None = None) -> int:
        if key_id is None:
            return await self.db.value("SELECT COUNT(*) FROM api_batches WHERE state = 'open'", default=0)
        return await self.db.value("SELECT COUNT(*) FROM api_batches WHERE key_id = ? AND state = 'open'",
                                   (key_id,), 0)

    async def open_rows(self) -> list[dict]:
        return await self.db.rows("SELECT * FROM api_batches WHERE state = 'open' ORDER BY created_at")

    async def queued(self, tag: str) -> bool:
        """Does the saved queue still hold a file of this API batch? Asked
        when its run ended short (a scan of the queue, never in a request)."""
        def work(c: sqlite3.Connection) -> bool:
            for (payload,) in c.execute("SELECT payload FROM queue WHERE payload LIKE ?", (f"%{tag}%",)):
                try:
                    if json.loads(payload).get("tag") == tag:
                        return True
                except (ValueError, AttributeError):
                    continue
            return False
        return bool(tag) and await self.db.read(work)

    async def queue_tags(self) -> set[str]:
        """The API batches that still have files in the saved queue. Read
        once at start (never while serving a request)."""
        def work(c: sqlite3.Connection) -> set[str]:
            try:
                return {r[0] for r in c.execute(
                    "SELECT DISTINCT json_extract(payload, '$.tag') FROM queue WHERE payload LIKE '%\"tag\"%'") if r[0]}
            except sqlite3.OperationalError:  # SQLite without JSON functions
                tags = set()
                for (payload,) in c.execute("SELECT payload FROM queue WHERE payload LIKE '%\"tag\"%'"):
                    try:
                        tags.add(str(json.loads(payload).get("tag") or ""))
                    except (ValueError, AttributeError):
                        continue
                tags.discard("")
                return tags
        return await self.db.read(work)
