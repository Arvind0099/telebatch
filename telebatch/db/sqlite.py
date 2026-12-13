"""SQLite without blocking the event loop.

One writer thread and a few reader threads, each with its own connection
(WAL mode: readers never wait for the writer). A unit of work is a plain
function that receives a connection and runs *entirely* on that thread:

    await db.write(lambda c: c.execute("UPDATE …"))

A write is one transaction: it commits if the function returns and rolls
back if it raises. Because nothing is awaited in the middle, transactions
can't interleave and a cancelled task can't leave one half open.

Nothing connects before `open()`. A connection creates the file, and a file
made early (a dashboard request during boot) would stop the newest backup
from being restored onto a fresh disk. Until open() is over, every unit of
work waits (OPEN_WAIT) and then raises NotReady; `install_file()` and
`repair()` work only before it.
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
from collections.abc import Callable
from concurrent.futures import Executor, ThreadPoolExecutor
from pathlib import Path
from typing import Any, TypeVar

from telebatch.core.failkinds import kind as failure_kind
from telebatch.db import integrity
from telebatch.db.schema import migrate
from telebatch.utils.aio import in_thread

T = TypeVar("T")
LOG = logging.getLogger("telebatch.db")

STARTING = "The library is still loading (the bot is starting). Try again in a minute."
STOPPING = "The bot is stopping."


class NotReady(RuntimeError):
    """The library can't be used yet (starting) or any more (stopping). The
    message is fit for people: the web answers 503 with it."""


class Database:
    OPEN_WAIT = 25.0  # seconds a request waits for open() before NotReady

    def __init__(self, path: Path, readers: int = 2):
        self.path = Path(path)
        self._writer = ThreadPoolExecutor(1, thread_name_prefix="db-write")
        self._readers = ThreadPoolExecutor(readers, thread_name_prefix="db-read")
        self._local = threading.local()
        self._open: list[sqlite3.Connection] = []
        self._open_lock = threading.Lock()
        self.opened = asyncio.Event()  # set when every table, trigger and index exists
        self._gate = asyncio.Event()   # opened, or closed before that: waiting is over
        self._may_connect = False
        self._closed = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self.damaged = ""  # SQLite's complaint once a unit of work found the file damaged
        self.on_damage: list[Callable[[str], Any]] = []  # called once, on the event loop

    # ── connections (one per thread) ────────────────────────────────
    def _connection(self, read_only: bool) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            if not self._may_connect:  # the backstop: no path may create the file early
                raise RuntimeError("database used before open()")
            conn = sqlite3.connect(self.path, timeout=30, isolation_level=None,
                                   check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA cache_size = -4000")  # 4 MB per connection
            conn.execute("PRAGMA temp_store = MEMORY")
            if read_only:
                conn.execute("PRAGMA query_only = ON")
            # failure_kind(reason, stage): the Failed page filters and counts by kind in SQL
            conn.create_function("failure_kind", 2, failure_kind, deterministic=True)
            self._local.conn = conn
            with self._open_lock:
                self._open.append(conn)
        return conn

    # ── the gate ────────────────────────────────────────────────────
    async def _ready(self) -> None:
        if not self.opened.is_set() and not self._closed:
            try:
                # asyncio.timeout, not wait_for (a cancel may be swallowed)
                async with asyncio.timeout(self.OPEN_WAIT):
                    await self._gate.wait()
            except TimeoutError:
                raise NotReady(STARTING) from None
        if self._closed:
            raise NotReady(STOPPING)

    def _before_open(self) -> None:
        with self._open_lock:
            if self._may_connect or self._open:
                raise RuntimeError("the library is already open")

    async def _run(self, executor: Executor, fn: Callable[[], T]) -> T:
        try:
            return await asyncio.get_running_loop().run_in_executor(executor, lambda: self._watch(fn))
        except RuntimeError as e:  # the executor is shut down
            if self._closed and "shutdown" in str(e):
                raise NotReady(STOPPING) from None
            raise

    def _watch(self, fn: Callable[[], T]) -> T:
        """On a database thread: notice a damaged file."""
        try:
            return fn()
        except sqlite3.DatabaseError as e:
            if integrity.is_damage(e):
                self._mark_damaged(e)
            raise

    def _mark_damaged(self, error: BaseException) -> None:
        """Any thread. The first complaint is kept; callbacks run once."""
        with self._open_lock:
            if self.damaged:
                return
            self.damaged = (str(error) or type(error).__name__)[:300]
        LOG.error("The library file is damaged: %s. Uploads are kept in the rescue journal; /restart repairs "
                  "the file; do not /backup before", self.damaged)
        loop = self._loop
        if loop is not None and not loop.is_closed():
            for callback in self.on_damage:
                loop.call_soon_threadsafe(callback, self.damaged)

    # ── before open ─────────────────────────────────────────────────
    async def install_file(self, src: Path) -> str:
        """Put a downloaded backup in place (checked, salvaged if damaged).
        Only before open()."""
        self._before_open()
        return await in_thread(integrity.install, Path(src), self.path)

    async def repair(self) -> str | None:
        """Check the existing file and repair it if it is damaged. None when
        it is healthy. Only before open()."""
        self._before_open()
        return await in_thread(integrity.repair_in_place, self.path, integrity.stamp())

    # ── units of work ───────────────────────────────────────────────
    async def open(self) -> None:
        if self._closed:
            raise NotReady(STOPPING)
        self._loop = asyncio.get_running_loop()

        def work() -> None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._may_connect = True
            conn = self._connection(read_only=False)
            conn.execute("PRAGMA journal_mode = WAL")
            migrate(conn)
        await self._run(self._writer, work)
        self.opened.set()  # only now: every table, trigger and FTS table exists
        self._gate.set()

    async def write(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        await self._ready()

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
        return await self._run(self._writer, work)

    async def read(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        await self._ready()
        return await self._run(self._readers, lambda: fn(self._connection(read_only=True)))

    async def outside(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """On the writer, but without a surrounding transaction (ATTACH,
        checkpoint)."""
        await self._ready()
        return await self._run(self._writer, lambda: fn(self._connection(read_only=False)))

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
        """A consistent copy made while the bot keeps working (WAL content
        included; a checkpoint can't tear it)."""
        await self._ready()

        def work() -> None:
            integrity.remove_with_sidecars(target)  # VACUUM INTO refuses an existing file
            conn = sqlite3.connect(self.path, timeout=30)
            try:
                conn.execute("VACUUM INTO ?", (str(target),))
            finally:
                conn.close()
        await in_thread(self._watch, work)

    async def close(self) -> None:
        self._closed = True
        self._gate.set()  # whoever still waits for open() hears "stopping"
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, lambda: (self._readers.shutdown(wait=True),
                                                  self._writer.shutdown(wait=True)))

        def work() -> None:
            with self._open_lock:
                for conn in self._open:
                    conn.close()
                self._open.clear()
        await loop.run_in_executor(None, work)
