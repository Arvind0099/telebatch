"""Everything the rest of the bot may ask of the database, in one place.

Three layers, fastest first:
    memory (LRU / TTL)  →  SQLite (this file)  →  MongoDB (sync.py, background)
"""
from __future__ import annotations

import asyncio
import gzip
import json
import shutil
import sqlite3
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path
from typing import Any

from telebatch.core.models import Job, Outcome, Part
from telebatch.db.schema import LIBRARY, SYNCED, has_fts
from telebatch.db.sqlite import Database
from telebatch.db.sync import SyncEngine, chunks, merge_sql, row_values
from telebatch.utils.cache import LRU, TTLCache

IN_CHUNK = 400          # SQLite limits the number of "?" per statement
KEEP_EVENTS = 5000
KEEP_FAILURES = 3000
MAX_BACKUP_BYTES = 4 * 1024**3


class StoreError(ValueError):
    """The request makes no sense; the message is fit for the user."""


def _like(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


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


def _event(c: sqlite3.Connection, job: Job, outcome: Outcome, reason: str, now: float) -> None:
    c.execute("INSERT INTO events (ts, user_id, batch_name, title, outcome, reason) VALUES (?, ?, ?, ?, ?, ?)",
              (now, job.user_id, job.batch_name, job.title, outcome.value, reason))


class Store:
    def __init__(self, db: Database, sync: SyncEngine):
        self.db, self.sync = db, sync
        self._known = LRU(50_000)        # file_id → True: "is it in the library?"
        self._kv = LRU(2_000)
        self._totals = TTLCache(ttl=15)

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
            _event(c, job, Outcome.UPLOADED, "", now)
            c.execute("DELETE FROM queue WHERE id = ?", (job.id,))
            c.execute("UPDATE failures SET resolved = 1, updated_at = ? WHERE resolved = 0 AND url = ?",
                      (now, job.url))
        await self._write(work)
        self._known.put(job.file_id, True)
        self._totals.clear()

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
        rows = [(j.id, j.user_id, j.batch_id, j.batch_name, j.position, json.dumps(j.payload()), j.crashes, now)
                for j in jobs]
        await self._write(lambda c: c.executemany(
            "INSERT INTO queue (id, user_id, batch_id, batch_name, position, payload, state, crashes, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?) ON CONFLICT (id) DO UPDATE SET state = 'queued', "
            "crashes = excluded.crashes, updated_at = excluded.updated_at", rows) and None)

    async def queue_running(self, job: Job) -> None:
        await self._write(lambda c: c.execute("UPDATE queue SET state = 'running', updated_at = ? WHERE id = ?",
                                              (time.time(), job.id)) and None)

    async def queue_release(self) -> None:
        """Clean shutdown: we stopped these, they did not crash."""
        await self._write(lambda c: c.execute(
            "UPDATE queue SET state = 'queued', updated_at = ? WHERE state = 'running'", (time.time(),)) and None)

    async def queue_load(self, max_crashes: int) -> tuple[list[Job], list[Job]]:
        """(jobs to resume, jobs to give up on). A job that was RUNNING when
        the process died gets one crash; jobs that only waited are never
        blamed, so one killer file can't take the queue down with it."""
        await self.sync.ready.wait()

        def work(c: sqlite3.Connection) -> list[dict]:
            c.execute("UPDATE queue SET crashes = crashes + 1, state = 'queued', updated_at = ? "
                      "WHERE state = 'running'", (time.time(),))
            # Batches in the order they came, files in their own order.
            return [dict(r) for r in c.execute(
                "SELECT q.* FROM queue q JOIN (SELECT user_id, batch_id, MIN(updated_at) AS since FROM queue "
                "GROUP BY user_id, batch_id) g ON g.user_id = q.user_id AND g.batch_id = q.batch_id "
                "ORDER BY g.since, q.batch_id, q.position")]
        resume: list[Job] = []
        give_up: list[Job] = []
        for row in await self._write(work):
            try:
                job = Job.restore(id=row["id"], user_id=row["user_id"], batch_id=row["batch_id"],
                                  batch_name=row["batch_name"], payload=json.loads(row["payload"]),
                                  crashes=row["crashes"])
            except (ValueError, KeyError):
                continue
            (give_up if job.crashes > max_crashes else resume).append(job)
        return resume, give_up

    async def queue_drop(self, job_ids: list[str]) -> None:
        await self._write(lambda c: c.executemany("DELETE FROM queue WHERE id = ?", [(i,) for i in job_ids]) and None)

    # ── batches ─────────────────────────────────────────────────────
    async def batch_for(self, name: str) -> str:
        """The id of the batch with this name, created if needed."""
        now = time.time()

        def work(c: sqlite3.Connection) -> str:
            row = c.execute("SELECT id, locked FROM batches WHERE name = ? COLLATE NOCASE AND deleted = 0 "
                            "ORDER BY created_at LIMIT 1", (name,)).fetchone()
            if row:
                if row["locked"]:
                    raise StoreError(f"The batch “{name}” is locked.")
                return row["id"]
            batch_id = uuid.uuid4().hex[:16]
            c.execute("INSERT INTO batches (id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
                      (batch_id, name, now, now))
            return batch_id
        batch_id = await self._write(work)
        self._totals.clear()
        return batch_id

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
                            unresolved: bool = False) -> tuple[list[dict], int]:
        clauses, args = [], []
        if query:
            clauses.append("(title LIKE ? ESCAPE '\\' OR batch_name LIKE ? ESCAPE '\\' OR url LIKE ? ESCAPE '\\')")
            args += [_like(query)] * 3
        if reason:
            clauses.append("reason = ?")
            args.append(reason)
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
        def work(c: sqlite3.Connection) -> dict:
            total, last = c.execute("SELECT COUNT(*), MAX(ts) FROM failures").fetchone()
            rows = c.execute("SELECT reason, COUNT(*) AS n FROM failures GROUP BY reason ORDER BY n DESC LIMIT 5")
            open_ = c.execute("SELECT COUNT(*) FROM failures WHERE resolved = 0").fetchone()[0]
            return {"total": total, "unresolved": open_, "last": last or 0,
                    "reasons": [{"reason": r["reason"], "count": r["n"]} for r in rows]}
        return await self.db.read(work)

    async def failed_jobs(self, user_id: int | None = None, ids: list[str] | None = None) -> list[dict]:
        """Unresolved failures of a user, or the given ones, to be retried."""
        if ids is not None:
            marks = ",".join("?" * len(ids)) or "NULL"
            where, args = f"resolved = 0 AND id IN ({marks})", list(ids)
        else:
            where, args = "resolved = 0 AND user_id = ?", [user_id]
        return await self.db.rows(f"SELECT id, user_id, batch_id, batch_name, payload FROM failures "
                                  f"WHERE {where} ORDER BY ts LIMIT 5000", args)

    async def resolve_failures(self, ids: list[str]) -> None:
        """They are being tried again; a retry that fails writes a new record."""
        now = time.time()
        await self._write(lambda c: c.executemany(
            "UPDATE failures SET resolved = 1, updated_at = ? WHERE id = ?", [(now, i) for i in ids]) and None)

    async def count_failed(self, user_id: int) -> int:
        return await self.db.value("SELECT COUNT(*) FROM failures WHERE user_id = ? AND resolved = 0", (user_id,), 0)

    async def clear_failures(self) -> int:
        return await self._write(lambda c: c.execute("DELETE FROM failures").rowcount)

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

    # ── backup, restore, housekeeping ───────────────────────────────
    async def make_backup(self, target: Path) -> Path:
        """A gzipped copy of the library. The queue, unsent sync notes and
        anything stored under "secret:" stay out of it."""
        raw = target.with_suffix(".tmp")
        await self.db.copy_to(raw)

        def trim_and_pack() -> None:
            conn = sqlite3.connect(raw, isolation_level=None)
            try:
                conn.execute("UPDATE meta SET value = '1' WHERE key = 'mute'")
                conn.execute("DELETE FROM queue")
                conn.execute("DELETE FROM outbox")
                conn.execute("DELETE FROM kv WHERE id LIKE 'secret:%'")
                conn.execute("VACUUM")
            finally:
                conn.close()
            with open(raw, "rb") as src, gzip.open(target, "wb", compresslevel=6) as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
            raw.unlink()
        await asyncio.to_thread(trim_and_pack)
        return target

    async def merge_backup(self, path: Path) -> dict[str, int]:
        """Add what a backup knows and this database does not (or knows in
        an older version). Never removes anything."""
        plain = path.with_suffix(".restore")
        try:
            await asyncio.to_thread(unpack_backup, path, plain)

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
            plain.unlink(missing_ok=True)
        self._known.clear()
        self._kv.clear()
        self._totals.clear()
        self.sync.nudge()
        return counts

    async def housekeeping(self) -> None:
        """Keep the logs inside the database bounded. Cheap; run daily."""
        def work(c: sqlite3.Connection) -> None:
            c.execute("DELETE FROM events WHERE seq <= (SELECT MAX(seq) FROM events) - ?", (KEEP_EVENTS,))
            c.execute("DELETE FROM failures WHERE id IN (SELECT id FROM failures ORDER BY ts DESC LIMIT -1 OFFSET ?)",
                      (KEEP_FAILURES,))
        await self._write(work)
        await self.db.outside(lambda c: (c.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall(),
                                         c.execute("PRAGMA optimize").fetchall()) and None)

    def cache_stats(self) -> dict:
        asked = self._known.hits + self._known.misses
        return {"size": len(self._known), "limit": self._known.size,
                "hit_rate": round(self._known.hits / asked * 100, 1) if asked else 0.0}


def unpack_backup(source: Path, target: Path) -> None:
    """Accepts .db and .db.gz. Refuses anything that is not our database."""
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
        if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise StoreError("The backup file is damaged.")
    except sqlite3.DatabaseError as e:
        raise StoreError(f"The backup file can't be read: {e}") from None
    finally:
        conn.close()


async def restore_if_empty(db_path: Path, fetch: Callable[[], Awaitable[Path | None]]) -> bool:
    """Fresh disk (a container that was recreated): start from the newest
    backup. Called before the database is opened."""
    if db_path.exists():
        return False
    found = await fetch()
    if not found:
        return False
    db_path.parent.mkdir(parents=True, exist_ok=True)
    temp = db_path.with_suffix(".incoming")
    await asyncio.to_thread(unpack_backup, found, temp)
    temp.replace(db_path)
    return True
