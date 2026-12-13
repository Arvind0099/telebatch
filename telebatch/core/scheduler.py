"""The heart of the bot: decides what runs when, and makes sure every job
ends exactly once.

Event-driven. There is no polling timer: whenever something changes (a batch
arrives, a job ends, a cancel) `_wake` is set and the dispatcher fills the
free slots. The dispatcher itself never awaits, so it can't be interrupted
half-way and needs no locks.

    submit → saved to the database → known files settled at once
           → queued by lane and user → download slot → [processing slot] → ready → upload slot

Rules
* `_settle` is the only way a job ends. It sets the outcome before its first
  await; whoever comes second finds it set and does nothing.
* Files already in the library never take a slot.
* The same file asked for twice at the same time is fetched once.
* Finished downloads waiting for upload are limited, so a fast source can't
  fill the disk. Files waiting for or in post-processing count among them.
* A file is ready (uploadable) only after post-processing. Processing is a
  stage of its own: the download slot is free before it starts.
* While stopping, nothing is settled: the queue in the database stays as it
  is and the next start continues.
* Slot counts are live settings, read on every dispatch: a raise starts
  waiting work at once (the change calls `wake()`), a lowering lets running
  work finish and only holds back new starts. Nothing running is stopped.
* A site that refuses the SERVER (Deferred) ends nothing: the job goes back
  to the queue uncounted and that site's links wait aside (`_held`) until a
  timer of their own (there is no polling) or a download of it that works.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import shutil
import time
from collections import Counter, OrderedDict, deque
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import aiohttp

from telebatch.config import Settings
from telebatch.core.errors import Deferred, JobError, PermanentError, UnsupportedURL, backoff, describe, is_permanent
from telebatch.core.eta import Pace, batch_eta
from telebatch.core.failkinds import failure_kind
from telebatch.core.holds import Holds
from telebatch.core.live import Runtime
from telebatch.core.models import Item, Job, Lane, Outcome, Part, Run, State
from telebatch.core.variables import Variables
from telebatch.db.integrity import is_damage
from telebatch.db.store import Store
from telebatch.postprocess import Pipeline, mark_processing
from telebatch.sources import FetchContext, Fetched, Registry
from telebatch.storage import Storage
from telebatch.utils.aio import in_thread
from telebatch.utils.masking import mask

LOG = logging.getLogger("telebatch.scheduler")

ADMIT_CHUNK = 400
KEEP_FINISHED = 20
MEASURE_EVERY = 5.0  # seconds between two estimates of the time left


def _nothing() -> None:
    pass


class LaneQueue:
    """Waiting jobs of one lane: one line per user, served in turn, so a
    user who comes later doesn't wait behind somebody's 2,000 files."""

    def __init__(self) -> None:
        self._lines: OrderedDict[int, deque[Job]] = OrderedDict()

    def push(self, job: Job, front: bool = False) -> None:
        line = self._lines.setdefault(job.user_id, deque())
        (line.appendleft if front else line.append)(job)

    def pop(self) -> Job | None:
        while self._lines:
            user_id, line = next(iter(self._lines.items()))
            while line and line[0].outcome is not None:  # cancelled while waiting
                line.popleft()
            if not line:
                del self._lines[user_id]
                continue
            job = line.popleft()
            self._lines.move_to_end(user_id)
            if not line:
                del self._lines[user_id]
            return job
        return None

    def __len__(self) -> int:
        return sum(len(line) for line in self._lines.values())


class _Turns:
    """Downloads waiting for post-processing, (job, fetched, source): one
    line per user, served in turn. Each entry holds a place in READY_LIMIT;
    whoever removes one gives that place back."""

    def __init__(self) -> None:
        self._lines: OrderedDict[int, deque[tuple]] = OrderedDict()

    def push(self, user_id: int, entry: tuple) -> None:
        self._lines.setdefault(user_id, deque()).append(entry)

    def pop(self) -> tuple | None:
        if not self._lines:
            return None
        user_id, line = next(iter(self._lines.items()))
        entry = line.popleft()
        self._lines.move_to_end(user_id)
        if not line:
            del self._lines[user_id]
        return entry

    def drop_ended(self) -> int:
        """Remove entries whose job has ended (cancelled while it waited) and
        say how many. Otherwise they would hold their places until a slot
        is free, and a long processing job would pause every download."""
        dropped = 0
        for user_id in list(self._lines):
            line = self._lines[user_id]
            kept = deque(entry for entry in line if entry[0].outcome is None)
            dropped += len(line) - len(kept)
            if kept:
                self._lines[user_id] = kept  # an existing key keeps its turn
            else:
                del self._lines[user_id]
        return dropped

    def __len__(self) -> int:
        return sum(len(line) for line in self._lines.values())


class Scheduler:
    def __init__(self, settings: Settings | Runtime, store: Store, sources: Registry, storage: Storage,
                 http: aiohttp.ClientSession,
                 cookies: Callable[[Path], Awaitable[Any]] | None = None,
                 variables: Variables | None = None, processors: Pipeline | None = None):
        """`cookies(work_dir)` gives a job its private copy of the jar: None,
        or an object with `.path` and `.rejected()` (cookies.CookieGrant).
        `processors`: post-processing between download and upload (postprocess/)."""
        self.settings, self.store, self.sources, self.storage = settings, store, sources, storage
        self._http, self._cookies = http, cookies
        self.variables = variables                  # {{NAME}} in links, automatic headers
        self.processors = processors if processors is not None else Pipeline()
        self.runs: dict[str, Run] = {}              # active batches
        self.finished: deque[Run] = deque(maxlen=KEEP_FINISHED)
        self.on_finished: list[Callable[[Run], Awaitable[None]]] = []

        self._waiting = {lane: LaneQueue() for lane in Lane}
        self._downloading: dict[str, Job] = {}
        self._uploading: dict[str, Job] = {}
        self._ready: OrderedDict[int, deque[tuple[Job, Fetched, str]]] = OrderedDict()
        self._ready_count = 0                       # in _ready or waiting for processing
        self._processing: dict[str, Job] = {}
        self._to_process = {lane: _Turns() for lane in Lane}
        self._active_files: dict[str, Job] = {}     # file_id → the job that fetches it
        self._parked: dict[str, list[Job]] = {}     # file_id → jobs waiting for that one
        self._released: list[Job] = []              # parked jobs whose file has arrived
        self._tasks: dict[str, asyncio.Task] = {}   # job id → its running task
        self._background: set[asyncio.Task] = set()
        self._admitting: set[asyncio.Task] = set()
        self._wake = asyncio.Event()
        self._stopping = False
        self._loop_task: asyncio.Task | None = None
        # Sites refusing the server: their links wait aside, with a timer each.
        self.holds = Holds()
        self.on_hold: list[Callable[[int, Deferred, int], Awaitable[None]]] = []  # (user, why, minutes)
        self._held: dict[str, list[Job]] = {}
        self._hold_why: dict[str, Deferred] = {}   # the last refusal per site
        self._hold_timers: dict[str, asyncio.TimerHandle] = {}
        # Time left over everything running: batches share the slots, so
        # one pace for all of them (each Run has its own as well). Started
        # afresh whenever nothing runs: an idle hour is no slow pace.
        self.pace = {lane: Pace() for lane in Lane}
        self.estimate: dict = {"eta": 0, "rough": False, "open": 0}
        self._measure_task: asyncio.Task | None = None

    # ── life cycle ──────────────────────────────────────────────────
    async def start(self) -> None:
        await asyncio.to_thread(shutil.rmtree, self.settings.work_dir, True)  # leftovers of a crash
        await asyncio.to_thread(self.settings.work_dir.mkdir, parents=True, exist_ok=True)
        self._loop_task = asyncio.create_task(self._dispatch_loop(), name="dispatcher")
        self._measure_task = asyncio.create_task(self._measure_loop(), name="time-left")

    async def stop(self) -> None:
        """Stop without losing anything: no outcome is recorded."""
        if self._stopping:
            return
        self._stopping = True
        for timer in self._hold_timers.values():
            timer.cancel()  # held jobs are 'queued' in the database already
        self._hold_timers.clear()
        running = [*self._tasks.values(), *self._admitting]
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)
        # Uploads that were already accepted finish their database commit.
        await asyncio.gather(*list(self._background), return_exceptions=True)
        if self._loop_task:
            self._loop_task.cancel()
            await asyncio.gather(self._loop_task, return_exceptions=True)
        if self._measure_task:
            self._measure_task.cancel()
            await asyncio.gather(self._measure_task, return_exceptions=True)
        await self.store.queue_release()
        await asyncio.to_thread(shutil.rmtree, self.settings.work_dir, True)
        LOG.info("Scheduler stopped; %d job(s) are saved for the next start",
                 sum(run.open for run in self.runs.values()))

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    # ── adding work ─────────────────────────────────────────────────
    def make_job(self, user_id: int, batch_id: str, batch_name: str, item: Item, quality: str, force: bool,
                 tag: str = "") -> Job:
        source = self.sources.best(item.url)
        return Job(user_id=user_id, batch_id=batch_id, batch_name=batch_name, position=item.position,
                   title=item.title, url=item.url, quality=quality, force=force, tag=tag,
                   file_id=source.file_id(item.url) if source else item.url,
                   lane=source.lane(item.url) if source else Lane.HEAVY)

    async def submit(self, user_id: int, name: str, items: list[Item], quality: str = "720",
                     force: bool = False, tag: str = "") -> Run:
        """`tag` marks every job (and the run) as part of one API batch."""
        return (await self._submit(user_id, [(name, items)], quality, force, tag))[0]

    async def submit_many(self, user_id: int, groups: list[tuple[str, list[Item]]], quality: str = "720",
                          force: bool = False) -> list[Run]:
        """Several batches from one file (ParsedBatch.groups()): one Run each.
        All or nothing: if one of the batches is locked, none is queued. A
        file listed in two batches is fetched once and ends up in both."""
        return await self._submit(user_id, [(name, list(items)) for name, items in groups if items], quality, force)

    async def _submit(self, user_id: int, groups: list[tuple[str, list[Item]]], quality: str,
                      force: bool, tag: str = "") -> list[Run]:
        if self._stopping:
            raise JobError("the bot is restarting; try again in a minute")
        if not groups:
            return []
        ids = await self.store.batches_for([name for name, _ in groups])  # one transaction
        runs: dict[str, tuple[Run, list[Job]]] = {}  # two names of one batch ("A", "a"): one run
        seq = 0
        for (name, items), batch_id in zip(groups, ids, strict=True):
            run, jobs = runs.setdefault(batch_id, (Run(user_id=user_id, batch_id=batch_id, name=name, tag=tag), []))
            for item in items:
                job = self.make_job(user_id, batch_id, run.name, item, quality, force, tag)
                job.seq, seq = seq, seq + 1  # the place in the file, kept through a restart
                jobs.append(job)
        return await self._launch(list(runs.values()), save=True)

    async def resume(self) -> list[Run]:
        """Continue what the last run left. Jobs that killed the process
        too often are given up on."""
        jobs, hopeless = await self.store.queue_load(self.settings.max_crashes)
        # queue_load returns only rows of earlier processes; this is the
        # second line of defence against running one job twice.
        active = {job_id for run in self.runs.values() for job_id in run.jobs} | set(self._tasks)
        if any(job.id in active for job in jobs):
            LOG.warning("Resume skipped %d job(s) that are running already", sum(job.id in active for job in jobs))
            jobs = [job for job in jobs if job.id not in active]
        for job in hopeless:
            job.reason, job.stage = f"interrupted by {job.crashes} crashes in a row", "resume"
            await self.store.job_failed(job)
        # By tag as well: two API batches into one library batch stay two runs.
        grouped: dict[tuple[int, str, str], list[Job]] = {}
        for job in jobs:  # in the order they were submitted (queue_load)
            grouped.setdefault((job.user_id, job.batch_id, job.tag), []).append(job)
        runs = await self._launch([(Run(user_id=user_id, batch_id=batch_id, name=group[0].batch_name, tag=tag), group)
                                   for (user_id, batch_id, tag), group in grouped.items()], save=False)
        if jobs or hopeless:
            LOG.info("Resumed %d job(s), gave up on %d", len(jobs), len(hopeless))
        return runs

    async def retry(self, user_id: int | None = None, ids: list[str] | None = None) -> list[Run]:
        """Queue failed files again: all of a user's, or the given ones."""
        grouped: dict[tuple[int, str, str], list[Job]] = {}
        rows = await self.store.failed_jobs(user_id, ids)
        for row in rows:
            try:
                job = Job.restore(user_id=row["user_id"], batch_id=row["batch_id"],
                                  batch_name=row["batch_name"], payload=json.loads(row["payload"]))
            except (ValueError, KeyError):
                continue
            job.tag = ""  # a retry is a new batch: it must not count toward the old API batch again
            grouped.setdefault((job.user_id, job.batch_id, job.batch_name), []).append(job)
        runs = await self._launch([(Run(user_id=uid, batch_id=bid, name=name), jobs)
                                   for (uid, bid, name), jobs in grouped.items()], save=True)
        # Only now, when they are safely queued again.
        await self.store.resolve_failures([row["id"] for row in rows])
        return runs

    async def _launch(self, pairs: list[tuple[Run, list[Job]]], save: bool) -> list[Run]:
        """Make runs live. `save`: write all their jobs first, in one go."""
        if not pairs:
            return []
        if self._stopping:
            raise JobError("the bot is restarting; try again in a minute")
        if save:
            await self.store.queue_add([job for _, jobs in pairs for job in jobs])  # first on disk, then in memory
        per_user: dict[int, list[tuple[Run, list[Job]]]] = {}
        for run, jobs in pairs:
            self._register(run, jobs)
            per_user.setdefault(run.user_id, []).append((run, jobs))
        for mine in per_user.values():  # a user's batches one after the other, users side by side
            self._spawn_admit(mine)
        return [run for run, _ in pairs]

    def _register(self, run: Run, jobs: list[Job]) -> None:
        for job in jobs:
            job.run = run
            run.jobs[job.id] = job
        self.runs[run.id] = run

    def _spawn_admit(self, pairs: list[tuple[Run, list[Job]]]) -> None:
        """One task for these batches (of one user), one after the other:
        parallel ones would interleave their chunks in the user's line."""
        async def admit_all() -> None:
            for run, jobs in pairs:
                if self._stopping:
                    return
                try:
                    await self._admit(run, jobs)
                except Exception:  # the batches after it must still get their turn
                    LOG.exception("Admitting %s failed", run.name)
        task = self._spawn(admit_all())
        self._admitting.add(task)
        task.add_done_callback(self._admitting.discard)

    async def _admit(self, run: Run, jobs: list[Job]) -> None:
        """Settle everything that is in the library already, queue the rest.
        Chunk by chunk, so downloads start while a long list is checked."""
        for i in range(0, len(jobs), ADMIT_CHUNK):
            chunk = [j for j in jobs[i:i + ADMIT_CHUNK] if j.outcome is None]
            try:
                known = await self.store.known_files(j.file_id for j in chunk if not j.force)
            except Exception:
                LOG.exception("Library check failed; the files are checked again before downloading")
                known = set()
            if self._stopping:
                return
            existing = [j for j in chunk if j.file_id in known and not j.force and j.outcome is None]
            for job in existing:
                self._close(job, Outcome.EXISTING)
            for job in chunk:
                if job.outcome is None:
                    self._waiting[job.lane].push(job)
            self._wake.set()
            if existing:
                try:
                    await self.store.jobs_existing(existing)
                except Exception:
                    LOG.exception("Could not record %d known files", len(existing))
                self._recorded(existing)
        self._finish_run(run)

    # ── dispatching (no awaits in here) ─────────────────────────────
    def wake(self) -> None:
        """Look at the slots again (a slot setting changed)."""
        self._wake.set()

    def _limit(self, lane: Lane) -> int:
        return self.settings.heavy_slots if lane is Lane.HEAVY else self.settings.light_slots

    async def _dispatch_loop(self) -> None:
        while True:
            await self._wake.wait()
            self._wake.clear()
            try:
                self._fill_uploads()
                self._fill_processing()
                self._fill_downloads()
            except Exception:
                LOG.exception("Dispatcher error")
                await asyncio.sleep(1)
                self._wake.set()

    def _fill_downloads(self) -> None:
        busy = Counter(job.lane for job in self._downloading.values())
        for lane, queue in self._waiting.items():
            while busy[lane] < self._limit(lane) and not self._stopping:
                if self._ready_count + len(self._processing) >= self.settings.ready_limit:
                    return  # uploads are behind; every finished upload wakes us again
                job = queue.pop()
                if job is None:
                    break
                if self._holding(job):
                    continue
                if job.file_id in self._active_files:
                    self._parked.setdefault(job.file_id, []).append(job)
                    continue
                self._active_files[job.file_id] = job
                job.state = State.DOWNLOADING
                busy[lane] += 1
                self._start(job, self._downloading, self._download_worker(job))

    def _drop_ended_ready(self) -> None:
        """Files cancelled while they waited for an upload slot give their
        READY_LIMIT places back now, not when a slot reaches them (as
        `_to_process` does with drop_ended). Their files were cleaned by _cancel."""
        for user_id in list(self._ready):
            line = self._ready[user_id]
            kept = deque(entry for entry in line if entry[0].outcome is None)
            if len(kept) == len(line):
                continue
            self._ready_count -= len(line) - len(kept)
            if kept:
                self._ready[user_id] = kept  # an existing key keeps its turn
            else:
                del self._ready[user_id]

    def _fill_uploads(self) -> None:
        self._drop_ended_ready()
        while len(self._uploading) < self.settings.upload_slots and self._ready and not self._stopping:
            user_id, line = next(iter(self._ready.items()))
            job, fetched, source = line.popleft()
            self._ready.move_to_end(user_id)
            if not line:
                del self._ready[user_id]
            self._ready_count -= 1
            if job.outcome is not None:
                continue
            job.state, job.stage = State.UPLOADING, "upload"
            job.progress.start("Uploading", stage="uploading")
            self._start(job, self._uploading, self._upload_worker(job, fetched, source))

    def _fill_processing(self) -> None:
        """Each lane has PROCESS_SLOTS of its own: a document is never
        processed behind a video."""
        limit = self.settings.process_slots
        busy = Counter(job.lane for job in self._processing.values())
        for lane, line in self._to_process.items():
            self._ready_count -= line.drop_ended()
            while busy[lane] < limit and not self._stopping:
                entry = line.pop()
                if entry is None:
                    break
                job, fetched, source = entry
                self._ready_count -= 1
                if job.outcome is not None:  # cancelled while it waited
                    continue
                # Its place in READY_LIMIT is now its entry in _processing, which
                # _start removes however the task ends, even cancelled before
                # its first step (when its own finally never runs).
                busy[lane] += 1
                self._start(job, self._processing, self._process_worker(job, fetched, source))

    def _start(self, job: Job, slots: dict[str, Job], coro) -> None:
        """Run a worker; it holds its slot exactly as long as its task lives."""
        slots[job.id] = job
        task = asyncio.create_task(coro, name=f"job-{job.position}")
        self._tasks[job.id] = task

        def done(finished: asyncio.Task) -> None:
            # Runs even when the task was cancelled before its first step.
            if self._tasks.get(job.id) is finished:
                del self._tasks[job.id]
            slots.pop(job.id, None)
            if not finished.cancelled() and finished.exception():
                LOG.error("Job task crashed", exc_info=finished.exception())
            self._wake.set()
        task.add_done_callback(done)

    # ── workers ─────────────────────────────────────────────────────
    def _work_dir(self, job: Job) -> Path:
        return self.settings.work_dir / job.id

    async def _download_worker(self, job: Job) -> None:
        try:
            # A last look: another batch may have stored it meanwhile.
            if not job.force and job.file_id in await self.store.known_files([job.file_id]):
                await self._settle(job, Outcome.EXISTING)
                return
            await self.store.queue_running(job)
            fetched, source = await self._fetch(job)
            job.note = fetched.note
            if await self._wants_processing(job, fetched):
                # Counted toward READY_LIMIT from now on. This task ends here,
                # so its download slot goes to the next file at once.
                job.state = State.PROCESSING
                mark_processing(job, "Waiting to process")
                self._to_process[job.lane].push(job.user_id, (job, fetched, source))
                self._ready_count += 1
                return
            job.state = State.READY
            job.progress.start("Waiting for upload", stage="waiting")
            self._ready.setdefault(job.user_id, deque()).append((job, fetched, source))
            self._ready_count += 1
        except asyncio.CancelledError:
            raise
        except Deferred as d:  # not a failure: before the generic handler
            await self._defer(job, d)
        except Exception as e:
            if not isinstance(e, JobError):
                LOG.exception("Unexpected error while fetching %s", job.title)
            await self._fail(job, e)

    async def _wants_processing(self, job: Job, fetched: Fetched) -> bool:
        if not self.processors:
            return False
        ctx = await self.processors.context(job, fetched, self._work_dir(job), self.settings)
        return ctx is not None and await self.processors.wanted(ctx)

    async def _process_worker(self, job: Job, fetched: Fetched, source: str) -> None:
        """Never fails the file: a processor that goes wrong leaves it as it
        was (Pipeline.run). Only a bug here ends in _fail."""
        try:
            ctx = await self.processors.context(job, fetched, self._work_dir(job), self.settings)
            if ctx is not None:
                fetched = await self.processors.run(ctx)
            job.state = State.READY
            job.progress.start("Waiting for upload", stage="waiting")
            self._ready.setdefault(job.user_id, deque()).append((job, fetched, source))
            self._ready_count += 1  # counted twice until this task's slot is freed: on the safe side
        except asyncio.CancelledError:
            raise
        except Exception as e:
            LOG.exception("Unexpected error while processing %s", job.title)
            await self._fail(job, e)

    async def _fetch(self, job: Job) -> tuple[Fetched, str]:
        url = await self._filled(job)
        candidates = self.sources.candidates(job.url)
        if not candidates:
            raise PermanentError("no source can handle this link")
        last: BaseException = PermanentError("no source can handle this link")
        attempts = self.settings.attempts  # once: a change applies to the next file, never half-way
        for source in candidates:
            for attempt in range(1, attempts + 1):
                work_dir = self._work_dir(job)
                await in_thread(_fresh_dir, work_dir)
                grant = await self._cookies(work_dir) if self._cookies else None
                context = FetchContext(job, work_dir, self.settings, self._http, grant.path if grant else None,
                                       filled_url=url, variables=self.variables,
                                       cookies_rejected=grant.rejected if grant else _nothing)
                limit = self.settings.job_timeout + 60  # a safety net; ctx.run stops a program first
                try:
                    async with asyncio.timeout(limit):
                        fetched = await source.fetch(context)
                    if not fetched.path.is_file() or not fetched.path.stat().st_size:
                        raise JobError("finished, but produced no file", "", job.command)
                    self._worked(source, job)
                    return fetched, source.name
                except UnsupportedURL as e:
                    last = e
                    break  # the next source may know it
                except (asyncio.CancelledError, Deferred):
                    raise  # a Deferred is neither retried nor handed to the next source
                except Exception as e:
                    last = e
                    if is_permanent(e) or attempt == attempts:
                        # A generic source failing is no reason to try the
                        # last-resort one: its answer would be less useful.
                        raise
                    wait = backoff(attempt)
                    LOG.info("%s: %s — retrying in %.0fs", job.title, describe(e), wait)
                    job.progress.start("Retrying", stage="retrying")
                    await asyncio.sleep(wait)
        raise last

    async def _filled(self, job: Job) -> str:
        """The link with its {{NAME}}s filled in, for the download only: job.url
        keeps them, so no value is stored or shown and the file's identity
        doesn't change with a token. A link that can't be filled fails at once."""
        if self.variables is None:
            return job.url
        if not await self.variables.usable():  # loaded after the first MongoDB pull
            raise JobError("the variables could not be read from the database")
        if problem := self.variables.problem(job.user_id, job.url):
            raise PermanentError(problem)
        return self.variables.expand(job.user_id, job.url)

    async def _upload_worker(self, job: Job, fetched: Fetched, source: str) -> None:
        try:
            parts = await self.storage.upload(job, fetched, self._work_dir(job))
            if not parts:
                raise JobError("nothing was uploaded")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if not isinstance(e, JobError):
                LOG.exception("Unexpected error while uploading %s", job.title)
            await self._fail(job, e)
            return
        # The file IS in the channel now. Close the job before anything else
        # can happen, and record it even if a cancel or shutdown arrives.
        if self._close(job, Outcome.UPLOADED):
            if job.note:  # uploaded, but people should know something (pieces left out …)
                LOG.warning("%s. %s (%s): %s", job.position, job.title, job.batch_name, job.note)
                if job.run:
                    job.run.notes.append((job.position, job.title, job.note))
            await asyncio.shield(self._spawn(self._record_upload(job, parts, fetched.kind, source)))

    # ── ending a job ────────────────────────────────────────────────
    def _close(self, job: Job, outcome: Outcome, reason: str = "") -> bool:
        """The synchronous half: exactly one caller gets True per job."""
        if job.outcome is not None:
            return False
        # What it really did, for the time left: an upload is a whole file,
        # anything else only the work it got through (a dead link: none).
        credit = (1.0, 1.0) if outcome is Outcome.UPLOADED else job.work_done()
        job.outcome, job.state = outcome, State.DONE
        if reason:
            job.reason = reason
        self.pace[job.lane].left_queue(*credit)
        if job.run:
            job.run.jobs.pop(job.id, None)
            job.run.counts[outcome] += 1
            job.run.recording += 1
            job.run.pace[job.lane].left_queue(*credit)
            if outcome is Outcome.FAILED:
                # Shown on the run's one failure card by the reporter. A worker
                # never sends a message itself: it would hold its slot through
                # Telegram's flood limits, and 100 failures were 100 messages.
                job.run.failures.append({
                    "position": job.position, "title": job.title, "reason": job.reason, "stage": job.stage,
                    "kind": failure_kind(job.reason, job.stage), "ts": time.time()})
        if outcome is not Outcome.UPLOADED:
            self._free_file(job)  # an upload keeps its claim until it is recorded
        LOG.info("[%s] %s. %s (%s)%s", outcome.value, job.position, job.title, job.batch_name,
                 f" — {job.reason}" if job.reason else "")
        self._wake.set()
        return True

    def _free_file(self, job: Job) -> None:
        """Nobody is fetching this file any more. Others that waited for it
        are settled without a slot if it made it, or try themselves."""
        if self._active_files.get(job.file_id) is not job:
            return
        del self._active_files[job.file_id]
        arrived = job.outcome in (Outcome.UPLOADED, Outcome.EXISTING)
        for waiting in reversed(self._parked.pop(job.file_id, [])):
            if waiting.outcome is not None:
                continue
            if arrived and not waiting.force:
                self._released.append(waiting)
            else:
                self._waiting[waiting.lane].push(waiting, front=True)
        self._wake.set()

    async def _settle(self, job: Job, outcome: Outcome, reason: str = "") -> None:
        if self._stopping or not self._close(job, outcome, reason):
            return
        try:
            if outcome is Outcome.EXISTING:
                await self.store.jobs_existing([job])
            elif outcome is Outcome.FAILED:
                await self.store.job_failed(job)
            elif outcome is Outcome.CANCELLED:
                await self.store.jobs_cancelled([job])
        except Exception:
            LOG.exception("Could not record the outcome of %s", job.title)
        await self._release()
        await self._clean(job)
        self._recorded([job])

    async def _release(self) -> None:
        """Settle jobs whose file another job has just brought in."""
        jobs, self._released = self._released, []
        if self._stopping or not jobs:
            return
        closed = [job for job in jobs if self._close(job, Outcome.EXISTING)]
        try:
            await self.store.jobs_existing(closed)
        except Exception:
            LOG.exception("Could not record %d known files", len(closed))
        self._recorded(closed)

    async def _record_upload(self, job: Job, parts: list[Part], kind: str, source: str) -> None:
        for attempt in range(1, 4):
            try:
                await self.store.job_uploaded(job, parts, kind, source)
                break
            except Exception as e:
                LOG.exception("Could not record the upload of %s (attempt %d)", job.title, attempt)
                if is_damage(e) or attempt == 3:  # retrying a damaged file is pointless
                    try:
                        await self.store.rescue_upload(job, parts, kind, source)
                    except Exception:
                        # The queue row is still there: the next start does it again.
                        LOG.exception("The upload of %s is recorded NOWHERE", job.title)
                    break
                await asyncio.sleep(attempt)
        self._free_file(job)
        await self._release()
        await self._clean(job)
        self._recorded([job])

    async def _fail(self, job: Job, error: BaseException) -> None:
        if isinstance(error, JobError):
            job.detail, job.command = mask(error.detail), mask(error.command or job.command)
        else:
            job.detail = mask(f"{type(error).__name__}: {error}")
        # Shielded: a cancel in the middle must not leave it half recorded.
        await asyncio.shield(self._spawn(self._settle(job, Outcome.FAILED, mask(describe(error)))))

    async def _clean(self, job: Job) -> None:
        await asyncio.to_thread(_remove_dir, self._work_dir(job))

    def _recorded(self, jobs: list[Job]) -> None:
        """These are written down; batches they complete are over."""
        runs = {}
        for job in jobs:
            if job.run:
                job.run.recording -= 1
                runs[job.run.id] = job.run
        for run in runs.values():
            self._finish_run(run)

    def _finish_run(self, run: Run) -> None:
        if run.open or run.recording or run.id not in self.runs or self._stopping:
            return
        run.finished = time.time()
        del self.runs[run.id]
        self.finished.append(run)
        if not self.runs:  # idle now: the next batch is measured on its own
            self.pace = {lane: Pace() for lane in Lane}
        LOG.info("Batch finished: %s (%s)", run.name,
                 ", ".join(f"{n} {o.value}" for o, n in run.counts.items()) or "nothing to do")
        for callback in self.on_finished:
            self._spawn(self._notify(callback, run))

    @staticmethod
    async def _notify(callback, run: Run) -> None:
        try:
            await callback(run)
        except Exception:
            LOG.exception("Batch callback failed")

    # ── sites that refuse the server ────────────────────────────────
    def _hold_wait(self) -> float:
        """Seconds the links of a refusing site wait (read when used)."""
        return self.settings.block_wait_minutes * 60

    def _holding(self, job: Job) -> bool:
        """Dispatcher (no awaits): while its site refuses the server, a job
        waits aside instead of taking a slot. Costs nothing while no site
        does."""
        if not self.holds.active():
            return False
        if "hold_key" not in job.hints:
            job.hints["hold_key"] = self.sources.hold_key(job.url)
        key = job.hints["hold_key"]
        if not key or not self.holds.waiting(key):
            return False
        self._park_held(job, key)
        if self.holds.tell(key, job.user_id):
            self._tell(job.user_id, key)
        return True

    def _site(self, key: str) -> str:
        why = self._hold_why.get(key)
        return why.site if why else key

    def _park_held(self, job: Job, key: str) -> None:
        job.hints["held"] = key
        job.progress.start(f"Waiting — {self._site(key)} refuses the server")
        self._held.setdefault(key, []).append(job)

    def _tell(self, user_id: int, key: str) -> None:
        """Once per user and streak (Holds decides): in the background."""
        why = self._hold_why.get(key)
        if not why:
            return
        minutes = max(1, round(self.holds.left(key) / 60))
        for callback in self.on_hold:
            self._spawn(self._notify_hold(callback, user_id, why, minutes))

    async def _defer(self, job: Job, d: Deferred) -> None:
        """The site refuses this server, not the link: back to the queue,
        uncounted. Nothing is closed, settled, recorded or failed: the job
        has not ended. Everything up to the first await happens at once —
        the wait starts and the job is put aside — so the dispatcher can't
        hand out this job or another link of that site in between."""
        wait = self._hold_wait()
        if not wait:  # waiting is switched off: a clear failure instead
            await self._fail(job, PermanentError(f"{d.site}: {d.reason}", d.detail, d.command or job.command))
            return
        if self._stopping or job.outcome is not None:
            return  # stopping: the saved queue is what the next start continues
        streak = self.holds.streak(d.key)
        tell = self.holds.refused(d.key, job.user_id, wait)
        self._hold_why[d.key] = d
        job.command = d.command or job.command
        self._park_held(job, d.key)  # _unhold leaves it there until this task has ended
        self._free_file(job)         # no outcome: jobs parked on this file line up again (and are held)
        self._arm(d.key)
        minutes = max(1, round(self.holds.left(d.key) / 60))
        if self.holds.streak(d.key) != streak:
            LOG.warning("%s refuses this server: its links wait %d min (wait %d in a row). %s. %s (%s) is back "
                        "in the queue", d.site, minutes, self.holds.streak(d.key), job.position, job.title, job.batch_name)
        else:
            LOG.warning("%s refuses this server (%d min left): %s. %s (%s) is back in the queue",
                        d.site, minutes, job.position, job.title, job.batch_name)
        if tell:
            self._tell(job.user_id, d.key)
        try:
            await self._clean(job)
            await self.store.queue_waiting(job)  # a hard kill now is not this job's crash
        except asyncio.CancelledError:
            raise
        except Exception:
            LOG.exception("Could not mark %s as waiting", job.title)
        finally:
            if job.outcome is None:
                job.state = State.QUEUED

    @staticmethod
    async def _notify_hold(callback, user_id: int, d: Deferred, minutes: int) -> None:
        try:
            await callback(user_id, d, minutes)
        except Exception:
            LOG.exception("Hold callback failed")

    def _arm(self, key: str) -> None:
        """No polling timer here: the wait ends by a timer of its own."""
        old = self._hold_timers.pop(key, None)
        if old:
            old.cancel()
        if self._stopping:
            return
        self._hold_timers[key] = asyncio.get_running_loop().call_later(self.holds.left(key) + 1, self._unhold, key)

    def _unhold(self, key: str) -> None:
        """The wait is over: held jobs go back to the front of their lines,
        in their old order. Jobs cancelled meanwhile are skipped. A job whose
        own task is still putting it aside stays until that task has ended
        (its slot and its folder are still in use): then this runs again."""
        if self._stopping:
            return
        if self.holds.waiting(key):  # woke a moment early, or a new wait began
            self._arm(key)
            return
        timer = self._hold_timers.pop(key, None)
        if timer:
            timer.cancel()
        back = []
        for job in self._held.pop(key, []):
            if job.outcome is not None:
                continue
            task = self._tasks.get(job.id)
            if task is None:
                back.append(job)
            else:
                self._held.setdefault(key, []).append(job)
                task.add_done_callback(lambda _task, key=key: self._unhold(key))
        for job in reversed(back):
            job.hints.pop("held", None)
            job.progress.start("")
            self._waiting[job.lane].push(job, front=True)
        if back:
            LOG.info("%s: %d waiting link(s) try again", self._site(key), len(back))
        self._wake.set()

    def _worked(self, source, job: Job) -> None:
        """A download of a held site worked: its links need not wait."""
        try:
            key = source.hold_key(job.url)
        except Exception:
            return
        if key and self.holds.worked(key):
            LOG.info("%s works again: its links no longer wait", self._site(key))
            self._unhold(key)

    def holds_view(self) -> list[dict]:
        """Sites whose links wait now, for the dashboard (`left` in seconds,
        `until` as Unix seconds)."""
        out = []
        for key in self.holds.active():
            out.append({"key": key, "site": self._site(key), "streak": self.holds.streak(key),
                        "left": math.ceil(self.holds.left(key)), "until": round(self.holds.ends(key)),
                        "held": sum(job.outcome is None for job in self._held.get(key, []))})
        return out

    # ── cancelling ──────────────────────────────────────────────────
    async def cancel_run(self, run_id: str) -> int:
        run = self.runs.get(run_id)
        if not run:
            return 0
        run.stopped = True  # the whole batch, not one file of it (its failure card says so)
        return await self._cancel(list(run.jobs.values()))

    async def cancel_user(self, user_id: int) -> int:
        runs = [run for run in self.runs.values() if run.user_id == user_id]
        for run in runs:
            run.stopped = True
        return await self._cancel([j for run in runs for j in run.jobs.values()])

    async def cancel_job(self, job_id: str) -> bool:
        for run in self.runs.values():
            if job_id in run.jobs:
                return await self._cancel([run.jobs[job_id]]) == 1
        return False

    async def _cancel(self, jobs: list[Job]) -> int:
        """Decide first (synchronously), then stop the work, then clean up.
        An upload Telegram has already accepted stays uploaded."""
        started = {job.id for job in jobs if job.state is not State.QUEUED}
        closed = [job for job in jobs if self._close(job, Outcome.CANCELLED, "cancelled")]
        tasks = [self._tasks[j.id] for j in closed if j.id in self._tasks]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if closed:
            try:  # like _settle: a database error must not leave the batch open for good
                await self.store.jobs_cancelled(closed)
            except Exception:
                LOG.exception("Could not record %d cancelled file(s)", len(closed))
            await asyncio.gather(*(self._clean(j) for j in closed if j.id in started), return_exceptions=True)
        self._recorded(closed)
        return len(closed)

    # ── time left ───────────────────────────────────────────────────
    async def _measure_loop(self) -> None:
        """Measured on its own clock: the estimate must not depend on somebody
        watching, nor be worked out once per open dashboard."""
        while True:
            await asyncio.sleep(MEASURE_EVERY)
            try:
                self.measure(time.monotonic())
            except Exception:
                LOG.exception("Could not estimate the time left")

    def measure(self, now: float) -> dict:
        """Every batch's estimate (run.eta_s), then one over all of them:
        {eta: seconds or None, rough, open: files counted}. `now` is monotonic."""
        remaining = dict.fromkeys(Lane, 0)
        down, up = dict.fromkeys(Lane, 0.0), dict.fromkeys(Lane, 0.0)
        for run in list(self.runs.values()):
            left, work = run.measure(now)
            for lane in Lane:
                remaining[lane] += left[lane]
                down[lane] += work[lane][0]
                up[lane] += work[lane][1]
        eta, rough = batch_eta(self.pace, remaining, {lane: (down[lane], up[lane]) for lane in Lane}, now)
        self.estimate = {"eta": eta, "rough": rough, "open": sum(remaining.values())}
        return self.estimate

    # ── looking in ──────────────────────────────────────────────────
    @property
    def stopping(self) -> bool:
        return self._stopping

    def slots(self) -> dict:
        busy = Counter(job.lane for job in self._downloading.values())
        held = Counter(job.lane for jobs in self._held.values() for job in jobs if job.outcome is None)
        out = {lane.value: {"busy": busy[lane], "limit": self._limit(lane),
                            "waiting": len(self._waiting[lane]) + held[lane]}
               for lane in Lane}
        to_process = sum(len(line) for line in self._to_process.values())
        out["upload"] = {"busy": len(self._uploading), "limit": self.settings.upload_slots,
                         "waiting": self._ready_count - to_process}
        out["process"] = {"busy": len(self._processing), "limit": self.settings.process_slots * len(Lane),
                          "waiting": to_process}
        return out

    def runs_of(self, user_id: int) -> list[Run]:
        return [run for run in self.runs.values() if run.user_id == user_id]

    def run_for_tag(self, tag: str) -> Run | None:
        """The running batch of an API batch. Never look one up by run id
        from outside: that changes on every resume, the tag doesn't."""
        if tag:
            for run in self.runs.values():
                if run.tag == tag:
                    return run
        return None


def _remove_dir(path: Path) -> None:
    """Virus scanners (Windows) can hold a file open for a moment."""
    for pause in (0, 0.05, 0.2, 1.0):
        time.sleep(pause)  # in a worker thread
        shutil.rmtree(path, ignore_errors=True)
        if not path.exists():
            return


def _fresh_dir(path: Path) -> None:
    _remove_dir(path)
    path.mkdir(parents=True, exist_ok=True)
