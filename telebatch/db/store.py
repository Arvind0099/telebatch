"""Everything the rest of the bot may ask of the database, in one place.

Three layers, fastest first:
    memory (LRU / TTL)  →  SQLite (this file)  →  MongoDB (sync.py, background)
"""
from __future__ import annotations

import asyncio
import bisect
import gzip
import json
import logging
import os
import shutil
import sqlite3
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from telebatch.core import failkinds
from telebatch.core.models import Job, Outcome, Part
from telebatch.db.integrity import (
    LibraryError,
    has_library,
    is_damage,
    quick_check,
    remove_sidecars,
    remove_with_sidecars,
    salvage,
    stamp,
)
from telebatch.db.schema import LIBRARY, PRIVATE, SYNCED, has_fts
from telebatch.db.sqlite import Database
from telebatch.db.sync import SyncEngine, chunks, merge_sql, row_values
from telebatch.utils import clock
from telebatch.utils.aio import in_thread
from telebatch.utils.cache import LRU, TTLCache
from telebatch.utils.text import clip

LOG = logging.getLogger("telebatch.db")

IN_CHUNK = 400          # SQLite limits the number of "?" per statement
RESCUED = ("files", "batch_items")  # what a rescue journal line may write (and delete a queue row)
KEEP_EVENTS = 5000
KEEP_FAILURES = 3000
KEEP_API_BATCHES = 500  # finished API submissions; open ones are always kept
MAX_BACKUP_BYTES = 4 * 1024**3
SUMMARY_DAYS = 14       # failures per day on the Failed page
MAX_SHARES = 200        # shared links that work at the same time
MAX_SHARES_BYTES = 32 * 1024**2  # what they store together (compressed); a push holds up to 500 rows in memory
KEEP_REVOKED = 30 * 86400        # blanked shares are forgotten after this


class StoreError(ValueError):
    """The request makes no sense; the message is fit for the user."""


def damaged_library(problem: str) -> StoreError:
    return StoreError(f"The library is damaged ({clip(problem, 160)}). Nothing was backed up. "
                      "/restart repairs it, then back up.")


class ShareLimit(StoreError):
    """Too many shared links (or too much in them) at the same time."""


def _like(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _prefix_range(prefix: str) -> tuple[str, str]:
    """The kv ids that start with `prefix` (exactly, case included), as an
    index range: not LIKE, where '_' is a wildcard and case is ignored."""
    if not prefix:
        raise ValueError("a prefix is needed")
    return prefix, prefix[:-1] + chr(ord(prefix[-1]) + 1)


def _fts_query(text: str) -> str:
    words = [w.replace('"', "") for w in text.split()]
    return " ".join(f'"{w}"*' for w in words if w)


def _item_id(batch_id: str, file_id: str) -> str:
    return f"{batch_id}:{file_id}"


def _put_file(c: sqlite3.Connection, job: Job, parts: list[Part], kind: str, source: str, now: float) -> None:
    c.execute(
        "INSERT INTO files (id, url, title, kind, source, quality, size, parts, created_at, updated_at, deleted) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0) ON CONFLICT (id) DO UPDATE SET url = excluded.url, "
        "title = excluded.title, kind = excluded.kind, source = excluded.source, quality = excluded.quality, "
        "size = excluded.size, parts = excluded.parts, updated_at = excluded.updated_at, deleted = 0",
        (job.file_id, job.url, job.title, kind, source, job.quality, sum(p.size for p in parts),
         json.dumps([p.as_dict() for p in parts]), now, now))


def _link(c: sqlite3.Connection, job: Job, now: float) -> None:
    c.execute(
        "INSERT INTO batch_items (id, batch_id, file_id, position, title, updated_at, deleted) "
        "VALUES (?, ?, ?, ?, ?, ?, 0) ON CONFLICT (id) DO UPDATE SET position = excluded.position, "
        "title = excluded.title, updated_at = excluded.updated_at, deleted = 0",
        (_item_id(job.batch_id, job.file_id), job.batch_id, job.file_id, job.position, job.title, now))


# Fixed names: the column of an outcome is never taken from data.
_API_COUNTERS = {Outcome.UPLOADED: "uploaded", Outcome.EXISTING: "existing",
                 Outcome.FAILED: "failed", Outcome.CANCELLED: "cancelled"}
_OUTCOMES = frozenset(o.value for o in Outcome)


def _in_file_order(rows: list[dict]) -> list[dict]:
    """Saved queue rows in the order they were submitted. The batches of one
    file are saved together (the same `since`): their jobs' `seq` keeps the
    order of the file. Rows whose payload can't be read are left out."""
    groups: dict[tuple, list[dict]] = {}
    for row in rows:
        try:
            row["data"] = json.loads(row["payload"])
            seq = int(row["data"].get("seq") or 0)
        except (ValueError, TypeError, AttributeError):
            continue
        row["seq"] = seq
        groups.setdefault((row["user_id"], row["batch_id"]), []).append(row)
    ordered = sorted(groups.values(), key=lambda g: (g[0]["since"], min(r["seq"] for r in g), g[0]["batch_id"]))
    return [row for group in ordered for row in sorted(group, key=lambda r: (r["seq"], r["position"]))]


def _event(c: sqlite3.Connection, job: Job, outcome: Outcome, reason: str, now: float) -> None:
    c.execute("INSERT INTO events (ts, user_id, batch_name, title, outcome, reason) VALUES (?, ?, ?, ?, ?, ?)",
              (now, job.user_id, job.batch_name, job.title, outcome.value, reason))
    _count_api(c, job.tag, outcome, now)


def _count_api(c: sqlite3.Connection, tag: str, outcome: Outcome, now: float) -> None:
    """One outcome of a file of an API batch (`tag`), counted in the same
    transaction that records it, so crashes can't skew the numbers. Every
    way of recording an outcome goes through here: `_event`, and the replay
    of the rescue journal."""
    column = _API_COUNTERS.get(outcome)
    if tag and column:
        c.execute(f"UPDATE api_batches SET {column} = {column} + 1, updated_at = ? WHERE id = ?", (now, tag))


def _upload_changes(job: Job, parts: list[Part], kind: str, source: str, now: float) -> list[list]:
    """The rows job_uploaded writes, as the sync sends them: [table, id, row]
    (row None = delete)."""
    file_row = {"id": job.file_id, "url": job.url, "title": job.title, "kind": kind, "source": source,
                "quality": job.quality, "size": sum(p.size for p in parts),
                "parts": json.dumps([p.as_dict() for p in parts]), "created_at": now, "updated_at": now,
                "deleted": 0}
    item_id = _item_id(job.batch_id, job.file_id)
    item_row = {"id": item_id, "batch_id": job.batch_id, "file_id": job.file_id, "position": job.position,
                "title": job.title, "updated_at": now, "deleted": 0}
    return [["files", job.file_id, file_row], ["batch_items", item_id, item_row], ["queue", job.id, None]]


def _append_line(path: Path, line: str) -> None:
    """One line that survives a crash right after: flushed and synced."""
    with open(path, "a", encoding="utf-8") as f:
        f.write(line + "\n")
        f.flush()
        os.fsync(f.fileno())


class Store:
    def __init__(self, db: Database, sync: SyncEngine):
        self.db, self.sync = db, sync
        self._known = LRU(50_000)        # file_id → True: "is it in the library?"
        self._kv = LRU(2_000)
        self._totals = TTLCache(ttl=15)
        self._summary = TTLCache(ttl=3)  # the Failed page asks on every keystroke
        # This process. Queue rows it writes carry it: a start resumes only
        # rows of earlier processes (never a batch sent while it boots).
        self.boot_id = uuid.uuid4().hex[:12]
        self.rescued = 0                                  # uploads kept in the rescue journal
        # API batches (tags) with an upload in the journal: counted when it is
        # replayed at the next start, so they stay open until then.
        self.rescued_tags: set[str] = set()
        self.on_rescue: list[Callable[[str], Any]] = []   # called with the reason, on the event loop
        sync.on_merged.append(self._forget_kv)  # pulled kv rows must not hide behind the cache

    @property
    def rescue_path(self) -> Path:
        """Uploads Telegram accepted that the library could not record."""
        return self.db.path.with_name("rescue.jsonl")

    async def _forget_kv(self) -> None:
        self._kv.clear()

    async def _write(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        result = await self.db.write(fn)
        self.sync.nudge()
        return result

    # ── files ───────────────────────────────────────────────────────
    async def known_files(self, ids: Iterable[str]) -> set[str]:
        """Which of these are in the library? Memory first, then one query
        per few hundred. Only "yes" is cached: a "no" can change any moment."""
        await self.sync.ready.wait()  # a half-filled cache must not say "no"
        ids = list(dict.fromkeys(ids))
        found = {i for i in ids if self._known.get(i)}
        missing = [i for i in ids if i not in found]
        for part in chunks(missing, IN_CHUNK):
            marks = ",".join("?" * len(part))
            rows = await self.db.read(lambda c, p=part, m=marks: [
                r[0] for r in c.execute(f"SELECT id FROM files WHERE deleted = 0 AND id IN ({m})", p)])
            for file_id in rows:
                self._known.put(file_id, True)
            found.update(rows)
        return found

    async def file(self, file_id: str) -> dict | None:
        row = await self.db.row("SELECT * FROM files WHERE id = ? AND deleted = 0", (file_id,))
        if row:
            row["parts"] = json.loads(row["parts"] or "[]")
        return row

    # ── outcomes (each one a single transaction) ────────────────────
    async def job_uploaded(self, job: Job, parts: list[Part], kind: str, source: str) -> None:
        now = time.time()

        def work(c: sqlite3.Connection) -> None:
            _put_file(c, job, parts, kind, source, now)
            _link(c, job, now)
            _event(c, job, Outcome.UPLOADED, job.note, now)  # the history shows it
            c.execute("DELETE FROM queue WHERE id = ?", (job.id,))
            c.execute("UPDATE failures SET resolved = 1, updated_at = ? WHERE resolved = 0 AND url = ?",
                      (now, job.url))
        await self._write(work)
        self._known.put(job.file_id, True)
        self._totals.clear()
        self._summary.clear()

    async def jobs_existing(self, jobs: list[Job]) -> None:
        now = time.time()

        def work(c: sqlite3.Connection) -> None:
            for job in jobs:
                _link(c, job, now)
                _event(c, job, Outcome.EXISTING, "", now)
            c.executemany("DELETE FROM queue WHERE id = ?", [(j.id,) for j in jobs])
        await self._write(work)
        self._totals.clear()

    async def job_failed(self, job: Job) -> None:
        now = time.time()

        def work(c: sqlite3.Connection) -> None:
            c.execute("INSERT INTO failures (id, ts, user_id, batch_id, batch_name, title, url, stage, reason, "
                      "detail, command, payload, resolved, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0,?)",
                      (uuid.uuid4().hex, now, job.user_id, job.batch_id, job.batch_name, job.title, job.url,
                       job.stage, job.reason, job.detail[:4000], job.command[:4000],
                       json.dumps(job.payload()), now))
            _event(c, job, Outcome.FAILED, job.reason, now)
            c.execute("DELETE FROM queue WHERE id = ?", (job.id,))
        await self._write(work)
        self._summary.clear()

    async def jobs_cancelled(self, jobs: list[Job]) -> None:
        now = time.time()

        def work(c: sqlite3.Connection) -> None:
            for job in jobs:
                _event(c, job, Outcome.CANCELLED, job.reason, now)
            c.executemany("DELETE FROM queue WHERE id = ?", [(j.id,) for j in jobs])
        await self._write(work)

    # ── the saved queue ─────────────────────────────────────────────
    async def queue_add(self, jobs: list[Job]) -> None:
        now = time.time()
        rows = [(j.id, j.user_id, j.batch_id, j.batch_name, j.position, json.dumps(j.payload()), j.crashes, now,
                 self.boot_id) for j in jobs]
        await self._write(lambda c: c.executemany(
            "INSERT INTO queue (id, user_id, batch_id, batch_name, position, payload, state, crashes, updated_at, "
            "owner) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?) ON CONFLICT (id) DO UPDATE SET state = 'queued', "
            "crashes = excluded.crashes, updated_at = excluded.updated_at, owner = excluded.owner", rows) and None)

    async def queue_running(self, job: Job) -> None:
        await self._write(lambda c: c.execute("UPDATE queue SET state = 'running', updated_at = ? WHERE id = ?",
                                              (time.time(), job.id)) and None)

    async def queue_waiting(self, job: Job) -> None:
        """Back to waiting (a site refuses the server for now): a hard kill
        during the wait is not this job's crash."""
        await self._write(lambda c: c.execute("UPDATE queue SET state = 'queued', updated_at = ? WHERE id = ?",
                                              (time.time(), job.id)) and None)

    async def queue_release(self) -> None:
        """Clean shutdown: we stopped these, they did not crash. Only rows of
        this process: a row an earlier process left running (not resumed,
        e.g. AUTO_RESUME off) keeps that, so the next start still charges
        its crash."""
        await self._write(lambda c: c.execute(
            "UPDATE queue SET state = 'queued', updated_at = ? WHERE state = 'running' AND owner = ?",
            (time.time(), self.boot_id)) and None)

    async def queue_load(self, max_crashes: int) -> tuple[list[Job], list[Job]]:
        """(jobs to resume, jobs to give up on). A job that was RUNNING when
        the process died gets one crash; jobs that only waited are never
        blamed, so one killer file can't take the queue down with it.

        Only rows of EARLIER processes, and they become this one's in the
        same transaction: a batch sent while the bot boots is never loaded
        twice, its running file is never blamed, and two resumes at once
        can't both take a row."""
        await self.sync.ready.wait()
        me = self.boot_id

        def work(c: sqlite3.Connection) -> list[dict]:
            c.execute("UPDATE queue SET crashes = crashes + 1, state = 'queued', updated_at = ? "
                      "WHERE state = 'running' AND owner != ?", (time.time(), me))
            # Batches in the order they came, files in their own order.
            rows = [dict(r) for r in c.execute(
                "SELECT q.*, g.since AS since FROM queue q JOIN (SELECT user_id, batch_id, MIN(updated_at) AS since "
                "FROM queue WHERE owner != ? GROUP BY user_id, batch_id) g "
                "ON g.user_id = q.user_id AND g.batch_id = q.batch_id "
                "WHERE q.owner != ? ORDER BY g.since, q.batch_id, q.position", (me, me))]
            # Claimed with updated_at left alone: the batch order survives
            # another restart (the remote takes an equal timestamp).
            c.executemany("UPDATE queue SET owner = ? WHERE id = ?", [(me, r["id"]) for r in rows])
            return rows
        resume: list[Job] = []
        give_up: list[Job] = []
        for row in _in_file_order(await self._write(work)):
            try:
                job = Job.restore(id=row["id"], user_id=row["user_id"], batch_id=row["batch_id"],
                                  batch_name=row["batch_name"], payload=row["data"], crashes=row["crashes"])
            except (ValueError, KeyError, TypeError):
                continue
            (give_up if job.crashes > max_crashes else resume).append(job)
        return resume, give_up

    async def queue_drop(self, job_ids: list[str]) -> None:
        await self._write(lambda c: c.executemany("DELETE FROM queue WHERE id = ?", [(i,) for i in job_ids]) and None)

    # ── batches ─────────────────────────────────────────────────────
    async def batch_for(self, name: str) -> str:
        """The id of the batch with this name, created if needed."""
        return (await self.batches_for([name]))[0]

    async def batches_for(self, names: list[str]) -> list[str]:
        """The ids of these batches, in order, the missing ones created. One
        transaction: if any of them is locked, nothing is created at all."""
        now = time.time()

        def work(c: sqlite3.Connection) -> list[str]:
            ids = []
            for name in names:
                row = c.execute("SELECT id, locked FROM batches WHERE name = ? COLLATE NOCASE AND deleted = 0 "
                                "ORDER BY created_at LIMIT 1", (name,)).fetchone()
                if row:
                    if row["locked"]:
                        raise StoreError(f"The batch “{name}” is locked.")  # rolls the others back
                    ids.append(row["id"])
                    continue
                batch_id = uuid.uuid4().hex[:16]
                c.execute("INSERT INTO batches (id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
                          (batch_id, name, now, now))
                ids.append(batch_id)
            return ids
        ids = await self._write(work)
        self._totals.clear()
        return ids

    async def batch(self, batch_id: str) -> dict | None:
        return await self.db.row(
            "SELECT b.id, b.name, b.locked, b.note, b.created_at, COALESCE(s.items, 0) AS items "
            "FROM batches b LEFT JOIN batch_stats s ON s.batch_id = b.id WHERE b.id = ? AND b.deleted = 0",
            (batch_id,))

    async def batches_page(self, query: str = "", offset: int = 0, limit: int = 30,
                           order: str = "name") -> tuple[list[dict], int]:
        where, args = "b.deleted = 0", []
        if query:
            where += " AND b.name LIKE ? ESCAPE '\\'"
            args.append(_like(query))
        by = {"name": "b.name COLLATE NOCASE", "new": "b.created_at DESC",
              "size": "items DESC, b.name COLLATE NOCASE"}.get(order, "b.name COLLATE NOCASE")

        def work(c: sqlite3.Connection):
            total = c.execute(f"SELECT COUNT(*) FROM batches b WHERE {where}", args).fetchone()[0]
            rows = c.execute(
                f"SELECT b.id, b.name, b.locked, b.note, b.created_at, COALESCE(s.items, 0) AS items "
                f"FROM batches b LEFT JOIN batch_stats s ON s.batch_id = b.id WHERE {where} "
                f"ORDER BY {by} LIMIT ? OFFSET ?", (*args, limit, offset)).fetchall()
            return [dict(r) for r in rows], total
        return await self.db.read(work)

    async def items_page(self, batch_id: str, query: str = "", offset: int = 0,
                         limit: int = 50) -> tuple[list[dict], int]:
        where, args = "i.batch_id = ? AND i.deleted = 0", [batch_id]
        if query:
            where += " AND i.title LIKE ? ESCAPE '\\'"
            args.append(_like(query))

        def work(c: sqlite3.Connection):
            total = c.execute(f"SELECT COUNT(*) FROM batch_items i WHERE {where}", args).fetchone()[0]
            rows = [dict(r) for r in c.execute(
                f"SELECT i.file_id, i.position, i.title, f.url, f.kind, f.quality, f.size, f.parts, f.created_at "
                f"FROM batch_items i JOIN files f ON f.id = i.file_id WHERE {where} "
                f"ORDER BY i.position, i.title LIMIT ? OFFSET ?", (*args, limit, offset))]
            for row in rows:
                row["parts"] = json.loads(row["parts"] or "[]")
            return rows, total
        return await self.db.read(work)

    async def search(self, text: str, limit: int = 20) -> list[dict]:
        """Items by words in their title, newest first."""
        text = text.strip()
        if not text:
            return []

        def work(c: sqlite3.Connection) -> list[dict]:
            select = ("SELECT i.file_id, i.title, i.position, b.name AS batch_name, f.kind, f.size, f.parts "
                      "FROM batch_items i JOIN batches b ON b.id = i.batch_id JOIN files f ON f.id = i.file_id ")
            alive = "i.deleted = 0 AND b.deleted = 0 AND f.deleted = 0"
            query = _fts_query(text)
            if query and has_fts(c):
                rows = c.execute(f"{select} WHERE i.rowid IN (SELECT rowid FROM items_fts WHERE items_fts MATCH ? "
                                 f"LIMIT 500) AND {alive} ORDER BY i.updated_at DESC LIMIT ?", (query, limit))
            else:
                rows = c.execute(f"{select} WHERE i.title LIKE ? ESCAPE '\\' AND {alive} LIMIT ?",
                                 (_like(text), limit))
            out = [dict(r) for r in rows]
            for row in out:
                row["parts"] = json.loads(row["parts"] or "[]")
            return out
        return await self.db.read(work)

    async def rename_batch(self, batch_id: str, name: str) -> str:
        name = " ".join((name or "").split())[:120]
        if not name:
            raise StoreError("Enter a name.")

        def work(c: sqlite3.Connection) -> None:
            clash = c.execute("SELECT 1 FROM batches WHERE name = ? COLLATE NOCASE AND deleted = 0 AND id != ?",
                              (name, batch_id)).fetchone()
            if clash:
                raise StoreError(f"A batch named “{name}” already exists.")
            done = c.execute("UPDATE batches SET name = ?, updated_at = ? WHERE id = ? AND deleted = 0",
                             (name, time.time(), batch_id)).rowcount
            if not done:
                raise StoreError("That batch does not exist.")
        await self._write(work)
        return name

    async def update_batch(self, batch_id: str, *, locked: bool | None = None, note: str | None = None) -> None:
        sets, args = [], []
        if locked is not None:
            sets.append("locked = ?")
            args.append(int(locked))
        if note is not None:
            sets.append("note = ?")
            args.append(note.strip()[:500])
        if sets:
            await self._write(lambda c: c.execute(
                f"UPDATE batches SET {', '.join(sets)}, updated_at = ? WHERE id = ?",
                (*args, time.time(), batch_id)) and None)

    async def remove_items(self, batch_id: str, file_ids: list[str]) -> int:
        """Take files out of one batch. A file that no batch lists any more
        is forgotten, so it would be downloaded again next time."""
        now = time.time()

        def work(c: sqlite3.Connection) -> tuple[int, list[str]]:
            removed, gone = 0, []
            for part in chunks(list(dict.fromkeys(file_ids)), IN_CHUNK):
                marks = ",".join("?" * len(part))
                removed += c.execute(f"UPDATE batch_items SET deleted = 1, updated_at = ? WHERE batch_id = ? "
                                     f"AND deleted = 0 AND file_id IN ({marks})", (now, batch_id, *part)).rowcount
                gone += self._forget_orphans(c, part, now)
            return removed, gone
        removed, gone = await self._write(work)
        self._known.drop(*gone)
        self._totals.clear()
        return removed

    async def delete_batch(self, batch_id: str) -> int:
        now = time.time()

        def work(c: sqlite3.Connection) -> tuple[int, list[str]]:
            ids = [r[0] for r in c.execute("SELECT file_id FROM batch_items WHERE batch_id = ? AND deleted = 0",
                                           (batch_id,))]
            c.execute("UPDATE batch_items SET deleted = 1, updated_at = ? WHERE batch_id = ? AND deleted = 0",
                      (now, batch_id))
            c.execute("UPDATE batches SET deleted = 1, updated_at = ? WHERE id = ?", (now, batch_id))
            gone = []
            for part in chunks(ids, IN_CHUNK):
                gone += self._forget_orphans(c, part, now)
            return len(ids), gone
        count, gone = await self._write(work)
        self._known.drop(*gone)
        self._totals.clear()
        return count

    @staticmethod
    def _forget_orphans(c: sqlite3.Connection, ids: list[str], now: float) -> list[str]:
        marks = ",".join("?" * len(ids))
        orphans = [r[0] for r in c.execute(
            f"SELECT id FROM files WHERE deleted = 0 AND id IN ({marks}) AND NOT EXISTS "
            f"(SELECT 1 FROM batch_items i WHERE i.file_id = files.id AND i.deleted = 0)", ids)]
        c.executemany("UPDATE files SET deleted = 1, updated_at = ? WHERE id = ?", [(now, i) for i in orphans])
        return orphans

    async def totals(self) -> dict:
        async def load() -> dict:
            return await self.db.row(
                "SELECT (SELECT COUNT(*) FROM batches WHERE deleted = 0) AS batches, "
                "(SELECT COALESCE(SUM(s.items), 0) FROM batch_stats s JOIN batches b ON b.id = s.batch_id "
                " WHERE b.deleted = 0) AS items, "
                "(SELECT COUNT(*) FROM batches WHERE deleted = 0 AND locked = 1) AS locked")
        return await self._totals.get_or("totals", load)

    # ── failures and history ────────────────────────────────────────
    async def failures_page(self, query: str = "", reason: str = "", offset: int = 0, limit: int = 25,
                            unresolved: bool = False, kind: str = "") -> tuple[list[dict], int]:
        clauses, args = [], []
        if query:
            clauses.append("(title LIKE ? ESCAPE '\\' OR batch_name LIKE ? ESCAPE '\\' OR url LIKE ? ESCAPE '\\')")
            args += [_like(query)] * 3
        if reason:
            clauses.append("reason = ?")
            args.append(reason)
        if kind:
            clauses.append("failure_kind(reason, stage) = ?")  # registered on every connection (sqlite.py)
            args.append(kind)
        if unresolved:
            clauses.append("resolved = 0")
        where = "WHERE " + " AND ".join(clauses) if clauses else ""

        def work(c: sqlite3.Connection):
            total = c.execute(f"SELECT COUNT(*) FROM failures {where}", args).fetchone()[0]
            rows = c.execute(f"SELECT id, ts, user_id, batch_name, title, url, stage, reason, detail, command, "
                             f"resolved FROM failures {where} ORDER BY ts DESC LIMIT ? OFFSET ?",
                             (*args, limit, offset))
            return [dict(r) for r in rows], total
        return await self.db.read(work)

    async def failure_summary(self) -> dict:
        """Everything the Failed page draws. `failures` is a bounded table
        (KEEP_FAILURES), so these GROUP BYs are allowed in a request."""
        return await self._summary.get_or("summary", self._failure_summary)

    async def _failure_summary(self) -> dict:
        starts = day_starts(SUMMARY_DAYS)

        def work(c: sqlite3.Connection) -> dict:
            total, last = c.execute("SELECT COUNT(*), MAX(ts) FROM failures").fetchone()
            open_ = c.execute("SELECT COUNT(*) FROM failures WHERE resolved = 0").fetchone()[0]
            reasons = c.execute("SELECT reason, COUNT(*) AS n, MAX(stage = 'upload') AS up FROM failures "
                                "GROUP BY reason ORDER BY n DESC LIMIT 5").fetchall()
            kinds = dict(c.execute("SELECT failure_kind(reason, stage), COUNT(*) FROM failures GROUP BY 1").fetchall())
            batches = c.execute("SELECT batch_name, COUNT(*) AS n FROM failures GROUP BY batch_name "
                                "ORDER BY n DESC LIMIT 5").fetchall()
            stages: dict[str, int] = {}
            for stage, n in c.execute("SELECT stage, COUNT(*) FROM failures GROUP BY stage"):
                stages[stage or "download"] = stages.get(stage or "download", 0) + n
            batch_count = c.execute("SELECT COUNT(DISTINCT batch_name) FROM failures").fetchone()[0]
            times = [r[0] for r in c.execute("SELECT ts FROM failures WHERE ts >= ?", (starts[0],))]
            return {"total": total, "unresolved": open_, "last": last or 0, "batch_count": batch_count,
                    "reasons": [{"reason": r["reason"], "count": r["n"],
                                 "kind": failkinds.kind(r["reason"], "upload" if r["up"] else None)} for r in reasons],
                    "kinds": [{"kind": k, "label": failkinds.label(k), "count": kinds.get(k, 0),
                               "colour": failkinds.colour(k)} for k in failkinds.KINDS],
                    "batches": [{"batch": r["batch_name"] or "–", "count": r["n"]} for r in batches],
                    "stages": stages,
                    "days": _per_day(starts, times)}
        return await self.db.read(work)

    async def failure(self, failure_id: str) -> dict | None:
        return await self.db.row("SELECT id, ts, user_id, batch_id, batch_name, title, url, stage, reason, detail, "
                                 "command, resolved FROM failures WHERE id = ?", (failure_id,))

    async def failed_jobs(self, user_id: int | None = None, ids: list[str] | None = None) -> list[dict]:
        """Unresolved failures of a user, or the given ones, to be retried."""
        if ids is not None:
            marks = ",".join("?" * len(ids)) or "NULL"
            where, args = f"resolved = 0 AND id IN ({marks})", list(ids)
        else:
            where, args = "resolved = 0 AND user_id = ?", [user_id]
        return await self.db.rows(f"SELECT id, user_id, batch_id, batch_name, payload FROM failures "
                                  f"WHERE {where} ORDER BY ts LIMIT 5000", args)

    async def failures_of_batch(self, user_id: int, batch_id: str, since: float = 0.0,
                                limit: int = 5000) -> list[dict]:
        """Open failures of one batch of one user, oldest first; `since`: only
        those of a run that started then. By id, not by name: a /retry run has
        the same name, and failures_page() is capped for everybody at once."""
        return await self.db.rows(
            "SELECT batch_name, title, url, reason, stage, ts FROM failures WHERE user_id = ? AND resolved = 0 "
            "AND batch_id = ? AND ts >= ? ORDER BY ts LIMIT ?", (user_id, batch_id, since, limit))

    async def resolve_failures(self, ids: list[str]) -> None:
        """They are being tried again; a retry that fails writes a new record."""
        now = time.time()
        await self._write(lambda c: c.executemany(
            "UPDATE failures SET resolved = 1, updated_at = ? WHERE id = ?", [(now, i) for i in ids]) and None)
        self._summary.clear()

    async def count_failed(self, user_id: int) -> int:
        return await self.db.value("SELECT COUNT(*) FROM failures WHERE user_id = ? AND resolved = 0", (user_id,), 0)

    async def clear_failures(self, user_id: int | None = None) -> int:
        """Everyone's, or one user's. The outbox delete trigger tells MongoDB."""
        where, args = ("WHERE user_id = ?", (user_id,)) if user_id is not None else ("", ())
        removed = await self._write(lambda c: c.execute(f"DELETE FROM failures {where}", args).rowcount)
        self._summary.clear()
        return removed

    async def clear_events(self, user_id: int | None = None) -> int:
        where, args = ("WHERE user_id = ?", (user_id,)) if user_id is not None else ("", ())
        return await self._write(lambda c: c.execute(f"DELETE FROM events {where}", args).rowcount)

    async def counts_by_user(self, table: str) -> dict[int, int]:
        """How many rows each user has in `failures` or `events`: bounded
        tables (KEEP_FAILURES, KEEP_EVENTS), indexed or small."""
        if table not in ("failures", "events"):
            raise ValueError(table)
        rows = await self.db.rows(f"SELECT user_id, COUNT(*) AS n FROM {table} GROUP BY user_id")
        return {r["user_id"]: r["n"] for r in rows}

    async def queue_saved(self) -> list[tuple[str, int]]:
        """(id, user_id) of queue rows an earlier process left (`owner` is not
        this boot): what /resume continues. The caller leaves out the ones a
        running batch holds. Rows a resume has claimed (queue_load) and rows
        of a batch being submitted right now are this process's already."""
        return await self.db.read(lambda c: [(r[0], r[1]) for r in c.execute(
            "SELECT id, user_id FROM queue WHERE owner != ?", (self.boot_id,))])

    async def queue_drop_saved(self, user_id: int | None, live: set[str]) -> tuple[int, set[str]]:
        """Forget saved queue rows (of one user, or everyone's) that an
        earlier process left and no running batch holds: (how many, the API
        batches they belonged to). Only rows of other boots: a batch that is
        being submitted, or a resume that is starting, owns its rows and
        keeps them. Each file is recorded as cancelled, the way /cancel does
        it, so the history shows it and its API batch counts it (_event)."""
        now = time.time()

        def work(c: sqlite3.Connection) -> tuple[int, set[str]]:
            where, args = "owner != ?", [self.boot_id]
            if user_id is not None:
                where += " AND user_id = ?"
                args.append(user_id)
            rows = [r for r in c.execute(f"SELECT id, user_id, batch_id, batch_name, payload FROM queue WHERE {where}",
                                         args) if r["id"] not in live]
            tags: set[str] = set()
            for r in rows:
                try:
                    job = Job.restore(id=r["id"], user_id=r["user_id"], batch_id=r["batch_id"],
                                      batch_name=r["batch_name"], payload=json.loads(r["payload"]))
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue  # unreadable: a resume would skip it too, there is nothing to record
                _event(c, job, Outcome.CANCELLED, "cancelled", now)
                if job.tag:
                    tags.add(job.tag)
            ids = [r["id"] for r in rows]
            for part in chunks(ids, IN_CHUNK):
                c.execute(f"DELETE FROM queue WHERE id IN ({','.join('?' * len(part))})", part)
            return len(ids), tags
        return await self._write(work)

    async def events(self, limit: int = 200, outcome: str = "") -> list[dict]:
        where, args = ("WHERE outcome = ?", [outcome]) if outcome else ("", [])
        return await self.db.rows(f"SELECT ts, user_id, batch_name, title, outcome, reason FROM events {where} "
                                  f"ORDER BY seq DESC LIMIT ?", (*args, limit))

    # ── key/value: settings, access lists, cookies ──────────────────
    async def get(self, key: str, default: Any = None) -> Any:
        cached = self._kv.get(key)
        if cached is None:
            raw = await self.db.value("SELECT value FROM kv WHERE id = ? AND deleted = 0", (key,))
            cached = (json.loads(raw) if raw is not None else None,)  # a tuple: caches "absent" as well
            self._kv.put(key, cached)
        value = cached[0]
        return default if value is None else json.loads(json.dumps(value))  # a private copy

    async def set(self, key: str, value: Any) -> None:
        raw = json.dumps(value)
        await self._write(lambda c: c.execute(
            "INSERT INTO kv (id, value, updated_at, deleted) VALUES (?, ?, ?, 0) ON CONFLICT (id) DO UPDATE SET "
            "value = excluded.value, updated_at = excluded.updated_at, deleted = 0", (key, raw, time.time())) and None)
        self._kv.put(key, (value,))

    async def unset(self, key: str) -> None:
        await self._write(lambda c: c.execute("UPDATE kv SET deleted = 1, value = 'null', updated_at = ? "
                                              "WHERE id = ?", (time.time(), key)) and None)
        self._kv.put(key, (None,))

    async def items(self, prefix: str, *, strip: bool = False) -> dict[str, Any]:
        """Every live key/value row whose key starts with `prefix` (exactly,
        case included), keyed by its id, or by the rest of it with `strip`.
        Straight from SQLite each time, not the cache: after a pull or a
        restore this is what is really there. A row that is not JSON, or
        holds null, is left out; the rest still load."""
        rows = await self.db.rows("SELECT id, value FROM kv WHERE id >= ? AND id < ? AND deleted = 0",
                                  _prefix_range(prefix))
        out: dict[str, Any] = {}
        for row in rows:
            try:
                value = json.loads(row["value"])
            except (TypeError, ValueError):
                continue
            if value is not None:
                out[row["id"][len(prefix):] if strip else row["id"]] = value
        return out

    async def kv_ids(self, prefix: str, limit: int = 1000) -> list[str]:
        """The live keys that start with `prefix`, without their values
        (items() reads the values as well)."""
        return [r["id"] for r in await self.db.rows(
            "SELECT id FROM kv WHERE id >= ? AND id < ? AND deleted = 0 ORDER BY id LIMIT ?",
            (*_prefix_range(prefix), limit))]

    # ── the library file: state, rescue journal ────────────────────
    async def meta_get(self, key: str) -> str:
        """Local bookkeeping (never synced, never in a backup)."""
        return await self.db.value("SELECT value FROM meta WHERE key = ?", (key,), "") or ""

    async def meta_set(self, key: str, value: str | None) -> None:
        """None removes the key."""
        if value is None:
            await self.db.write(lambda c: c.execute("DELETE FROM meta WHERE key = ?", (key,)) and None)
        else:
            await self.db.write(lambda c: c.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (key, str(value))) and None)

    async def library_state(self) -> dict:
        """For /api/system and /stats: is the file healthy, is a restore
        pending, was it repaired at start?"""
        state = {"state": "damaged" if self.db.damaged else "ok", "reason": self.db.damaged,
                 "restore_pending": "", "last_repair": None, "rescued": self.rescued}
        try:
            rows = dict(await self.db.read(lambda c: c.execute(
                "SELECT key, value FROM meta WHERE key IN ('restore_pending', 'last_repair')").fetchall()))
        except sqlite3.DatabaseError:
            return state
        state["restore_pending"] = rows.get("restore_pending", "")
        try:
            state["last_repair"] = json.loads(rows.get("last_repair") or "null")
        except ValueError:
            pass
        return state

    async def rescue_upload(self, job: Job, parts: list[Part], kind: str, source: str) -> None:
        """job_uploaded could not be written (a damaged file, a full disk):
        the upload IS in Telegram, so keep its record elsewhere. One JSON
        line in the rescue journal (replayed at the next start) and, with a
        remote, the rows straight to it (the outbox is inside the file that
        failed). Raises only when neither took it."""
        now = time.time()
        changes = _upload_changes(job, parts, kind, source, now)
        event = {"ts": now, "user_id": job.user_id, "batch_name": job.batch_name, "title": job.title,
                 "outcome": Outcome.UPLOADED.value, "reason": job.note}  # as job_uploaded writes it
        if job.tag:
            event["tag"] = job.tag  # its API batch counts it at the replay
        line = json.dumps({"v": 1, "ts": now, "changes": changes, "event": event}, ensure_ascii=False,
                          separators=(",", ":"))
        kept: list[str] = []
        try:
            await in_thread(_append_line, self.rescue_path, line)
            kept.append("the rescue journal")
            if job.tag:
                self.rescued_tags.add(job.tag)
        except OSError as e:
            LOG.error("The rescue journal could not be written: %s", e)
        if self.sync.remote is not None:
            try:
                async with asyncio.timeout(10):
                    await self.sync.remote.push([tuple(change) for change in changes])
                kept.append("the remote")
            except Exception as e:
                LOG.warning("The rescued upload could not be sent to the remote: %s: %s", type(e).__name__, e)
        if not kept:
            raise RuntimeError("neither the rescue journal nor the remote took it")
        self._known.put(job.file_id, True)  # the same file in another batch is not uploaded again
        self.rescued += 1
        # Its queue row, if the file still takes that: otherwise a clean stop
        # would push it to the remote again. Where it can't, the replay at
        # the next start removes it (and the remote knows the file).
        try:
            await self.db.write(lambda c: c.execute("DELETE FROM queue WHERE id = ?", (job.id,)) and None)
        except Exception as e:
            LOG.info("The queue row of a rescued upload stays until the next start (%s)", type(e).__name__)
        LOG.warning("An upload is kept in %s (%d so far); the library gets it at the next start",
                    " and ".join(kept), self.rescued)
        loop = asyncio.get_running_loop()
        for callback in self.on_rescue:
            loop.call_soon(callback, " and ".join(kept))

    async def replay_rescue(self) -> int:
        """At start, after open() and sync.start() and BEFORE the queue is
        resumed: write the uploads kept in the rescue journal into the
        library. The newer version of a row wins; the queue rows go, so
        nothing is uploaded twice. The journal is removed when it is in."""
        path = self.rescue_path
        if not await in_thread(path.exists):
            return 0
        try:
            text = await in_thread(path.read_text, "utf-8", "replace")
        except OSError as e:
            LOG.error("The rescue journal can't be read (%s); it is kept", e)
            return 0
        entries, torn = [], 0
        for line in text.splitlines():
            try:
                entry = json.loads(line)
                if entry.get("v") != 1 or not isinstance(entry.get("changes"), list):
                    raise ValueError("unknown entry")
            except (ValueError, AttributeError):
                torn += line.strip() != ""  # a line cut by a crash: nothing to do
                continue
            entries.append(entry)

        def work(c: sqlite3.Connection) -> None:
            for entry in entries:
                for change in entry["changes"]:
                    if not (isinstance(change, list) and len(change) == 3) or not change[1]:
                        continue
                    table, key, row = change
                    if row is None and table == "queue":
                        c.execute("DELETE FROM queue WHERE id = ?", (str(key),))
                    elif isinstance(row, dict) and table in RESCUED:
                        c.execute(merge_sql(table), row_values(table, {**row, "id": str(key)}))
                        if table == "files" and row.get("url"):  # as job_uploaded does
                            c.execute("UPDATE failures SET resolved = 1, updated_at = ? WHERE resolved = 0 "
                                      "AND url = ?", (time.time(), str(row["url"])))
                event = entry.get("event")
                if isinstance(event, dict):
                    outcome = str(event.get("outcome") or Outcome.UPLOADED.value)
                    c.execute("INSERT INTO events (ts, user_id, batch_name, title, outcome, reason) "
                              "VALUES (?, ?, ?, ?, ?, ?)",
                              (float(event.get("ts") or entry.get("ts") or time.time()), int(event.get("user_id") or 0),
                               str(event.get("batch_name") or ""), str(event.get("title") or ""),
                               outcome, str(event.get("reason") or "")))
                    if outcome in _OUTCOMES:  # its API batch, if it has one, counts it now
                        _count_api(c, str(event.get("tag") or ""), Outcome(outcome), time.time())
        try:
            await self._write(work)
        except Exception:
            LOG.exception("The rescue journal could not be written into the library; it is kept for the next start")
            return 0
        await in_thread(path.unlink, True)
        self._known.clear()
        self._totals.clear()
        self._summary.clear()
        LOG.info("Rescue journal: %d upload(s) written into the library%s", len(entries),
                 f", {torn} unreadable line(s) skipped" if torn else "")
        return len(entries)

    # ── backup, restore, housekeeping ───────────────────────────────
    async def make_backup(self, target: Path) -> Path:
        """A gzipped copy of the library. The queue, unsent sync notes,
        anything stored under "secret:" and the PRIVATE tables (API keys,
        shared pages) stay out of it. It is checked before it is packed: the
        pinned backup is what every fresh disk restores, so a damaged one
        must never get there."""
        raw = target.with_suffix(".tmp")

        def trim_check_pack() -> None:
            conn = sqlite3.connect(raw, isolation_level=None)
            try:
                conn.execute("UPDATE meta SET value = '1' WHERE key = 'mute'")
                # The unsent notes go below: a server restored from this copy
                # must then send everything once.
                conn.execute("UPDATE meta SET value = '1' WHERE key = 'needs_full_push' "
                             "AND EXISTS (SELECT 1 FROM outbox)")
                conn.execute("DELETE FROM meta WHERE key IN ('restore_pending', 'last_repair')")
                conn.execute("DELETE FROM queue")
                conn.execute("DELETE FROM outbox")
                conn.execute("DELETE FROM kv WHERE id LIKE 'secret:%'")
                for table in PRIVATE:  # API keys and shared pages stay out of backups
                    conn.execute(f"DELETE FROM {table}")
                conn.execute("VACUUM")
            finally:
                conn.close()
            problems = quick_check(raw)
            if problems:
                raise damaged_library(problems[0])
            with open(raw, "rb") as src, gzip.open(target, "wb", compresslevel=6) as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
        try:
            # VACUUM INTO rebuilds damaged index pages quietly, but raises on
            # damaged table pages.
            await self.db.copy_to(raw)
            await in_thread(trim_check_pack)
        except sqlite3.DatabaseError as e:
            await in_thread(target.unlink, True)
            if is_damage(e):
                raise damaged_library(str(e)) from None
            raise
        except BaseException:
            await in_thread(target.unlink, True)
            raise
        finally:
            await in_thread(remove_with_sidecars, raw)
        return target

    async def merge_backup(self, path: Path) -> dict[str, int]:
        """Add what a backup knows and this database does not (or knows in
        an older version). Never removes anything. A damaged backup is
        salvaged first and what can be read is merged ("unreadable" counts
        the rows left out). Success ends a pending restore."""
        plain = path.with_suffix(".restore")
        fixed = plain.with_name(plain.name + ".salvage")
        unreadable = 0
        try:
            await in_thread(unpack_backup, path, plain, False)
            try:
                problems = await in_thread(quick_check, plain)
            except sqlite3.DatabaseError as e:
                raise StoreError(f"The backup file can't be read: {e}") from None
            if problems:
                try:
                    report = await in_thread(salvage, plain, fixed)
                except Exception as e:
                    raise StoreError(f"The backup file is damaged ({clip(problems[0], 120)}) and nothing could "
                                     f"be saved from it: {e}") from None
                await in_thread(os.replace, fixed, plain)
                unreadable = report.unreadable
                LOG.warning("The backup was damaged: %s", report.note())

            def work(c: sqlite3.Connection) -> dict[str, int]:
                c.execute("ATTACH DATABASE ? AS old", (str(plain),))
                counts = {}
                try:
                    c.execute("BEGIN IMMEDIATE")
                    try:
                        for table in LIBRARY:
                            theirs = {r[1] for r in c.execute(f"PRAGMA old.table_info({table})")}
                            if "id" not in theirs:
                                continue
                            columns = [col for col in SYNCED[table] if col in theirs]
                            sql, counts[table] = merge_sql(table), 0
                            rows = c.execute(f"SELECT {', '.join(columns)} FROM old.{table}")
                            while part := rows.fetchmany(1000):
                                for row in part:
                                    counts[table] += c.execute(sql, row_values(table, dict(row))).rowcount > 0
                        c.execute("DELETE FROM meta WHERE key = 'restore_pending'")
                        c.execute("COMMIT")
                    except BaseException:
                        if c.in_transaction:
                            c.execute("ROLLBACK")
                        raise
                finally:
                    c.execute("DETACH DATABASE old")
                return counts
            counts = await self.db.outside(work)
        finally:
            await in_thread(remove_with_sidecars, plain)
            await in_thread(remove_with_sidecars, fixed)
        self._known.clear()
        self._kv.clear()
        self._totals.clear()
        self._summary.clear()
        self.sync.nudge()
        counts["unreadable"] = unreadable
        await self.sync.after_merge()  # restored settings apply at once
        return counts

    async def housekeeping(self) -> None:
        """Keep the logs inside the database bounded. Cheap; run daily."""
        def work(c: sqlite3.Connection) -> None:
            c.execute("DELETE FROM events WHERE seq <= (SELECT MAX(seq) FROM events) - ?", (KEEP_EVENTS,))
            c.execute("DELETE FROM failures WHERE id IN (SELECT id FROM failures ORDER BY ts DESC LIMIT -1 OFFSET ?)",
                      (KEEP_FAILURES,))
            c.execute("DELETE FROM api_batches WHERE id IN (SELECT id FROM api_batches WHERE state != 'open' "
                      "ORDER BY created_at DESC LIMIT -1 OFFSET ?)", (KEEP_API_BATCHES,))
        await self._write(work)
        self._summary.clear()
        await self.db.outside(lambda c: (c.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall(),
                                         c.execute("PRAGMA optimize").fetchall()) and None)

    # ── shared pages ────────────────────────────────────────────────
    async def share_put(self, share_id: str, kind: str, title: str, html: str, text: str, size: int,
                        expires_at: float) -> None:
        """`html` and `text` are gzip + base64 already. Refused (ShareLimit)
        when too many links work at once or they hold too much together."""
        now = time.time()

        def work(c: sqlite3.Connection) -> None:
            count, stored = c.execute(
                "SELECT COUNT(*), COALESCE(SUM(LENGTH(html) + LENGTH(text)), 0) FROM shares "
                "WHERE deleted = 0 AND (expires_at = 0 OR expires_at > ?)", (now,)).fetchone()
            if count >= MAX_SHARES or stored + len(html) + len(text) > MAX_SHARES_BYTES:
                raise ShareLimit("Too many shared links. Revoke some on the System page.")
            c.execute("INSERT INTO shares (id, kind, title, html, text, size, created_at, expires_at, updated_at, deleted) "
                      "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                      (share_id, kind, title[:200], html, text, size, now, expires_at, now))
        await self._write(work)

    async def share_get(self, share_id: str) -> dict | None:
        return await self.db.row("SELECT id, kind, title, html, text, size, created_at, expires_at, deleted "
                                 "FROM shares WHERE id = ?", (share_id,))

    async def shares_list(self, limit: int = MAX_SHARES) -> list[dict]:
        """The links that work now, newest first (never their content)."""
        return await self.db.rows(
            "SELECT id, kind, title, size, created_at, expires_at FROM shares WHERE deleted = 0 "
            "AND (expires_at = 0 OR expires_at > ?) ORDER BY created_at DESC LIMIT ?", (time.time(), limit))

    async def shares_count(self) -> int:
        return await self.db.value("SELECT COUNT(*) FROM shares WHERE deleted = 0 AND (expires_at = 0 OR expires_at > ?)",
                                   (time.time(),), 0)

    async def share_revoke(self, share_id: str) -> bool:
        """The content goes too (also from MongoDB): a revoked link is empty."""
        return bool(await self._write(lambda c: c.execute(
            "UPDATE shares SET deleted = 1, html = '', text = '', updated_at = ? WHERE id = ? AND deleted = 0",
            (time.time(), share_id)).rowcount))

    async def shares_housekeeping(self) -> tuple[int, int]:
        """(expired links emptied, old revoked rows forgotten). Serving checks
        the expiry itself; this only frees the space."""
        now = time.time()

        expired = "deleted = 0 AND expires_at != 0 AND expires_at <= ?"
        old = "deleted = 1 AND updated_at < ?"
        # A read first: most runs find nothing, and a write would wake the sync.
        if not await self.db.value(f"SELECT EXISTS (SELECT 1 FROM shares WHERE {expired}) "
                                   f"OR EXISTS (SELECT 1 FROM shares WHERE {old})", (now, now - KEEP_REVOKED), 0):
            return 0, 0
        return await self._write(lambda c: (
            c.execute(f"UPDATE shares SET deleted = 1, html = '', text = '', updated_at = ? WHERE {expired}",
                      (now, now)).rowcount,
            c.execute(f"DELETE FROM shares WHERE {old}", (now - KEEP_REVOKED,)).rowcount))

    def cache_stats(self) -> dict:
        asked = self._known.hits + self._known.misses
        return {"size": len(self._known), "limit": self._known.size,
                "hit_rate": round(self._known.hits / asked * 100, 1) if asked else 0.0}


def day_starts(days: int, now: float | None = None) -> list[float]:
    """Local midnights of the last `days` days of the zone, oldest first.
    DST-correct (a day is 23 to 25 hours), never ts // 86400."""
    starts = [clock.day_start(now)]
    while len(starts) < days:
        starts.insert(0, clock.day_start(starts[0] - 3600))
    return starts


def _per_day(starts: list[float], times: list[float]) -> list[dict]:
    """Count times into the days that begin at `starts` (ascending)."""
    counts = [0] * len(starts)
    for ts in times:
        i = bisect.bisect_right(starts, ts) - 1
        if i >= 0:
            counts[i] += 1
    return [{"day": clock.fmt(start, "%Y-%m-%d"), "start": start, "count": n} for start, n in zip(starts, counts, strict=True)]


def unpack_backup(source: Path, target: Path, check: bool = True) -> None:
    """Accepts .db and .db.gz. Refuses anything that is not our database.
    `check=False` leaves the integrity check to the caller, which can then
    salvage a damaged file instead of refusing it."""
    remove_with_sidecars(target)
    with open(source, "rb") as f:
        magic = f.read(16)
    if magic[:2] == b"\x1f\x8b":
        written = 0
        with gzip.open(source, "rb") as src, open(target, "wb") as dst:
            while block := src.read(1024 * 1024):
                written += len(block)
                if written > MAX_BACKUP_BYTES:
                    raise StoreError("The backup is too large.")
                dst.write(block)
    else:
        shutil.copyfile(source, target)
    with open(target, "rb") as f:
        if f.read(16) != b"SQLite format 3\x00":
            raise StoreError("That is not a TeleBatch backup.")
    conn = sqlite3.connect(target)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if not {"files", "batches", "batch_items"} <= tables:
            raise StoreError("That database is not a TeleBatch library.")
        if check and conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise StoreError("The backup file is damaged.")
    except sqlite3.DatabaseError as e:
        raise StoreError(f"The backup file can't be read: {e}") from None
    finally:
        conn.close()


@dataclass
class RestoreResult:
    state: str        # none | restored | salvaged | failed
    note: str = ""    # what happened, for the log
    reason: str = ""  # why it failed
    kept: str = ""    # the downloaded file, kept after a failure


async def restore_library(db: Database, fetch: Callable[[], Awaitable[Path | None]], *, attempts: int = 3,
                          pause: float = 2.0) -> RestoreResult:
    """Fresh disk (a container that was recreated): start from the newest
    backup, checked and salvaged if damaged. Before the database is opened.

    Never raises: the backup is a head start, not a requirement. A failure
    (no download, not our file, nothing readable) leaves the disk empty and
    says why; the caller starts empty and remembers it (restore_pending)."""
    path = db.path
    if await in_thread(has_library, path):
        return RestoreResult("none", note="the library file exists")
    incoming = path.with_name(path.name + ".incoming")

    def prepare() -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        remove_sidecars(path)  # they belong to an older file and would be replayed onto this one
        remove_with_sidecars(incoming)
    found: Path | None = None
    try:
        await in_thread(prepare)
        reason = ""
        for attempt in range(1, attempts + 1):
            try:
                found, reason = await fetch(), ""
                break
            except asyncio.CancelledError:
                raise
            except Exception as e:
                reason = f"the backup could not be fetched ({type(e).__name__}: {e})"
                LOG.warning("Fetching the newest backup failed (attempt %d of %d): %s: %s",
                            attempt, attempts, type(e).__name__, e)
                if attempt < attempts:
                    await asyncio.sleep(pause * 2 ** (attempt - 1))
        if reason:
            return RestoreResult("failed", reason=clip(reason, 300))
        if not found:
            return RestoreResult("none", note="no backup was found")
        await in_thread(unpack_backup, Path(found), incoming, False)
        note = await db.install_file(incoming)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        reason = str(e) if isinstance(e, (StoreError, LibraryError)) else f"{type(e).__name__}: {e}"
        kept = await in_thread(_keep_failed, Path(found)) if found else ""
        await in_thread(remove_with_sidecars, incoming)
        return RestoreResult("failed", reason=clip(reason, 300), kept=kept)
    return RestoreResult("salvaged" if note.startswith("was damaged") else "restored", note=note)


def _keep_failed(found: Path) -> str:
    """A backup that could not be restored stays next to the library."""
    try:
        if not found.exists():
            return ""
        kept = found.with_name(f"restore-failed-{stamp()}.db.gz")
        os.replace(found, kept)
        return kept.name
    except OSError:
        return ""
