"""SQLite without blocking the event loop.

One writer thread and a few reader threads, each with its own connection
(WAL mode: readers never wait for the writer). A unit of work is a plain
function that receives a connection and runs *entirely* on that thread:

    await db.write(lambda c: c.execute("UPDATE …"))

A write is one transaction: it commits if the function returns and rolls
back if it raises. Because nothing is awaited in the middle, transactions
can't interleave and a cancelled task can't leave one half open.
"""
from __future__ import annotations

import asyncio
import sqlite3
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, TypeVar

from telebatch.db.schema import migrate

T = TypeVar("T")


class Database:
    def __init__(self, path: Path, readers: int = 2):
        self.path = Path(path)
        self._writer = ThreadPoolExecutor(1, thread_name_prefix="db-write")
        self._readers = ThreadPoolExecutor(readers, thread_name_prefix="db-read")
        self._local = threading.local()
        self._open: list[sqlite3.Connection] = []
        self._open_lock = threading.Lock()

    # ── connections (one per thread) ────────────────────────────────
    def _connection(self, read_only: bool) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30, isolation_level=None,
                                   check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA cache_size = -4000")  # 4 MB per connection
            conn.execute("PRAGMA temp_store = MEMORY")
            if read_only:
                conn.execute("PRAGMA query_only = ON")
            self._local.conn = conn
            with self._open_lock:
                self._open.append(conn)
        return conn

    # ── units of work ───────────────────────────────────────────────
    async def open(self) -> None:
        def work() -> None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = self._connection(read_only=False)
            conn.execute("PRAGMA journal_mode = WAL")
            migrate(conn)
        await asyncio.get_running_loop().run_in_executor(self._writer, work)

    async def write(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        def work() -> T:
            conn = self._connection(read_only=False)
            conn.execute("BEGIN IMMEDIATE")
            try:
                result = fn(conn)
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            return result
        return await asyncio.get_running_loop().run_in_executor(self._writer, work)

    async def read(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        return await asyncio.get_running_loop().run_in_executor(
            self._readers, lambda: fn(self._connection(read_only=True)))

    async def outside(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """On the writer, but without a surrounding transaction (ATTACH,
        checkpoint)."""
        return await asyncio.get_running_loop().run_in_executor(
            self._writer, lambda: fn(self._connection(read_only=False)))

    # ── conveniences ────────────────────────────────────────────────
    async def rows(self, sql: str, args: Any = ()) -> list[dict]:
        return await self.read(lambda c: [dict(r) for r in c.execute(sql, args)])

    async def row(self, sql: str, args: Any = ()) -> dict | None:
        def work(c: sqlite3.Connection) -> dict | None:
            found = c.execute(sql, args).fetchone()
            return dict(found) if found else None
        return await self.read(work)

    async def value(self, sql: str, args: Any = (), default: Any = None) -> Any:
        def work(c: sqlite3.Connection) -> Any:
            found = c.execute(sql, args).fetchone()
            return default if found is None else found[0]
        return await self.read(work)

    async def copy_to(self, target: Path) -> None:
        """A consistent copy made while the bot keeps working."""
        def work() -> None:
            conn = sqlite3.connect(self.path, timeout=30)
            try:
                conn.execute("VACUUM INTO ?", (str(target),))
            finally:
                conn.close()
        await asyncio.to_thread(work)

    async def close(self) -> None:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, lambda: (self._readers.shutdown(wait=True),
                                                  self._writer.shutdown(wait=True)))

        def work() -> None:
            with self._open_lock:
                for conn in self._open:
                    conn.close()
                self._open.clear()
        await loop.run_in_executor(None, work)
