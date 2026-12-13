"""Batches sent by other programs (/api/v1, web/apiv1.py).

A submission is one `api_batches` row plus an ordinary scheduler Run whose
jobs carry the row's id as `tag`. So it gets everything a batch from
Telegram gets: fair share, the status card, the saved queue, resume.

* Counts come from the row, never from the Run: `store._event` adds each
  outcome in the transaction that records it, and a Run resumed after a
  restart only knows what was left.
* The Run is found by tag (`Scheduler.run_for_tag`). Run ids change on
  resume, tags don't.
* Every queued file is an object in memory, so the open work of a key and
  of a person is capped; the check, the insert and the submit happen under
  one lock so parallel requests can't both slip under.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections import Counter
from datetime import UTC, datetime
from html import escape

from telebatch.core.errors import JobError
from telebatch.core.models import Item, Run, State
from telebatch.db.apitables import OPEN
from telebatch.db.store import StoreError

LOG = logging.getLogger("telebatch.api")

OPEN_PER_KEY = 20          # open submissions of one key
IDEMPOTENCY_WINDOW = 24 * 3600
COUNTERS = ("uploaded", "existing", "failed", "cancelled")
LOST_AT_RESTART = "The bot restarted and the rest of this batch was not saved."
LOST_WHILE_RUNNING = "Some files were lost at a restart."


class ApiError(Exception):
    """An answer for the calling program: status, text and extra fields."""

    def __init__(self, status: int, message: str, retry_after: int = 0, **extra):
        super().__init__(message)
        self.status, self.message, self.retry_after, self.extra = status, message, retry_after, extra


def settled(row: dict) -> int:
    return sum(int(row[c]) for c in COUNTERS)


def iso(ts: float | None) -> str | None:
    """Unix seconds as ISO-8601 UTC ("2026-12-13T10:15:00Z"); None when unset.
    For programs only: people get times in TIMEZONE (utils/clock.py)."""
    if not ts:
        return None
    return datetime.fromtimestamp(float(ts), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class ApiBatches:
    def __init__(self, app):
        self.app = app
        self.tables = app.api_tables
        self._lock = asyncio.Lock()

    @property
    def scheduler(self):
        return self.app.scheduler

    def open_files(self, user_id: int) -> int:
        return sum(run.open for run in self.scheduler.runs_of(user_id))

    # ── how a submission looks from outside ─────────────────────────
    def state(self, row: dict, run: Run | None) -> str:
        """done / cancelled / interrupted as stored; an open one is done or
        cancelled as soon as every file is counted (before the finished
        callback ran), queued or running while its Run is in memory, and
        paused while it waits in the saved queue for a resume."""
        if row["state"] != OPEN:
            return row["state"]
        if settled(row) >= row["total"]:
            return "cancelled" if row["cancelled"] else "done"
        if run is None:
            return "paused"
        if (not settled(row) and not run.recording  # ended but still being written down: not "queued"
                and all(job.state is State.QUEUED for job in list(run.jobs.values()))):
            return "queued"
        return "running"

    def view(self, row: dict) -> dict:
        """Names and numbers only: never links, titles, people or keys."""
        run = self.scheduler.run_for_tag(row["id"]) if self.scheduler else None
        state, done, total = self.state(row, run), settled(row), row["total"]
        out = {"id": row["id"], "name": row["name"], "library_batch_id": row["batch_id"], "quality": row["quality"],
               "force": bool(row["forced"]), "key": row["key_name"], "state": state, "total": total, "settled": done,
               "percent": round(done / total * 100, 1) if total else 100.0,
               "counts": {c: int(row[c]) for c in COUNTERS}, "created": iso(row["created_at"]),
               "finished": iso(row["finished_at"]), "created_at": row["created_at"],
               "finished_at": row["finished_at"] or None, "note": row["note"]}
        if run is not None and state in ("queued", "running"):
            states = Counter(job.state for job in list(run.jobs.values()))
            out["active"] = {"downloading": states[State.DOWNLOADING], "processing": states[State.PROCESSING],
                             "ready": states[State.READY], "uploading": states[State.UPLOADING]}
            out["eta_seconds"] = round(run.eta())
        return out

    async def find(self, batch_id: str, key_id: str | None = None) -> dict:
        """Another key's submission is "not found" too: its existence is
        nobody else's business."""
        if len(batch_id) != 16 or not all(ch in "0123456789abcdef" for ch in batch_id):
            raise ApiError(404, "No such batch.")
        row = await self.tables.batch(batch_id, key_id)
        if row is None:
            raise ApiError(404, "No such batch.")
        return row

    async def recent(self, limit: int = 20) -> list[dict]:
        rows, _ = await self.tables.page(None, "all", 0, limit)
        return [self.view(row) for row in rows]

    async def summary(self) -> dict:
        settings = self.app.settings
        return {"enabled": settings.dashboard_enabled and settings.api_enabled,
                "keys": len(await self.app.apikeys.entries()), "open": await self.tables.open_count()}

    # ── sending ─────────────────────────────────────────────────────
    async def replay(self, key: dict, ref: str) -> dict | None:
        """The submission made earlier with the same Idempotency-Key."""
        return await self.tables.by_ref(key["id"], ref, time.time() - IDEMPOTENCY_WINDOW) if ref else None

    async def submit(self, key: dict, name: str, items: list[Item], quality: str, force: bool,
                     notify: bool = True, ref: str = "") -> tuple[dict, bool]:
        """(the row, made now?). A repeated Idempotency-Key gets the first one."""
        user_id = key["user_id"]
        async with self._lock:
            if earlier := await self.replay(key, ref):
                return earlier, False
            if await self.tables.open_count(key["id"]) >= OPEN_PER_KEY:
                raise ApiError(429, f"This key has {OPEN_PER_KEY} batches open: wait for one to finish.", 60)
            cap = self.app.settings.api_max_open_files
            if cap and self.open_files(user_id) + len(items) > cap:
                raise ApiError(429, f"Too many files waiting for this user ({cap:,}): try again later.", 60)
            try:
                library_id = await self.app.store.batch_for(name)  # a locked batch refuses here
            except StoreError as e:
                raise ApiError(409 if "locked" in str(e) else 400, str(e)) from None
            now = time.time()
            row = {"id": secrets.token_hex(8), "key_id": key["id"], "key_name": key["name"], "user_id": user_id,
                   "name": name, "batch_id": library_id, "quality": quality, "forced": int(force),
                   "total": len(items), "client_ref": ref, "created_at": now, "updated_at": now}
            # First the row: files already in the library are counted the
            # moment the scheduler takes the batch.
            await self.tables.add_batch(row)
            try:
                run = await self.scheduler.submit(user_id, name, items, quality, force, tag=row["id"])
            except Exception as e:
                await self.tables.remove_batch(row["id"])
                if isinstance(e, JobError):
                    raise ApiError(503, "The bot is restarting; try again in a minute.", 30) from None
                if isinstance(e, StoreError):
                    raise ApiError(409 if "locked" in str(e) else 400, str(e)) from None
                raise
            if run.batch_id != library_id:  # renamed in between: the run knows where its files go
                await self.tables.set_batch(row["id"], batch_id=run.batch_id)
        LOG.info("API batch %s from key “%s”: %d file(s)", row["id"], key["name"], len(items))
        if notify and self.app.client:  # best effort: the batch runs without a card too
            await self.app.announce(run, f"🚀 <b>{escape(name)}</b>: {run.total} file(s) queued through the API "
                                         f"({escape(key['name'])})…")
        return await self.tables.batch(row["id"]) or row, True

    async def cancel(self, row: dict) -> dict:
        run = self.scheduler.run_for_tag(row["id"])
        if row["state"] != OPEN or settled(row) >= row["total"]:
            raise ApiError(409, "It is over already.")
        if run is None:
            raise ApiError(409, "It is paused after a restart; cancel it once it runs again (/resume).")
        count = await self.scheduler.cancel_run(run.id)
        if not count:
            raise ApiError(409, "It is over already.")
        LOG.info("API batch %s cancelled: %d file(s) dropped", row["id"], count)
        return {"result": "cancelled", "cancelled": count, "batch": self.view(await self.tables.batch(row["id"]) or row)}

    # ── endings ─────────────────────────────────────────────────────
    async def finished(self, run: Run) -> None:
        """Scheduler callback: a Run is over, so its submission is too."""
        if not run.tag:
            return
        row = await self.tables.batch(run.tag)
        if row is None or row["state"] != OPEN:
            return
        if settled(row) < row["total"]:
            if run.tag in self.app.store.rescued_tags or await self.tables.queued(run.tag):
                # An outcome could not be written down: that file is still
                # in the saved queue and comes back at the next start, or its
                # upload is in the rescue journal and is counted when that is
                # replayed (also at the next start). Open until then.
                return
            state, note = "interrupted", LOST_WHILE_RUNNING
        else:
            state, note = ("cancelled" if row["cancelled"] else "done"), ""
        if await self.tables.finish(run.tag, state, note):
            LOG.info("API batch %s is %s", run.tag, state)

    async def settle(self, tags: set[str]) -> None:
        """API batches whose saved files were cleared on the dashboard (each
        counted as cancelled): over once every file is counted and no Run
        holds any. Only these: a batch being submitted right now has its row
        before its Run, so a sweep over every open row could end it."""
        for tag in tags:
            row = await self.tables.batch(tag)
            if row is None or row["state"] != OPEN or self.scheduler.run_for_tag(tag) or settled(row) < row["total"]:
                continue
            state = "cancelled" if row["cancelled"] else "done"
            if await self.tables.finish(tag, state):
                LOG.info("API batch %s is %s (its saved files were cleared)", tag, state)

    async def reconcile(self) -> None:
        """At start, after the resume step: settle what was decided while the
        bot was down. An open submission without a Run is over if every
        file is counted, lost if the saved queue has nothing of it (a disk
        without MongoDB), and otherwise waits there for /resume."""
        await self.app.sync.ready.wait()  # on a fresh disk rows and queue come from MongoDB
        rows = await self.tables.open_rows()
        if not rows:
            return
        saved = await self.tables.queue_tags()
        for row in rows:
            if self.scheduler.run_for_tag(row["id"]):
                continue
            if settled(row) >= row["total"]:
                state, note = ("cancelled" if row["cancelled"] else "done"), ""
            elif row["id"] not in saved:
                state, note = "interrupted", LOST_AT_RESTART
            else:
                continue
            await self.tables.finish(row["id"], state, note)
