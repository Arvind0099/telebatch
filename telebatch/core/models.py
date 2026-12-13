"""The few objects everything else passes around."""
from __future__ import annotations

import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from enum import StrEnum

from telebatch.core.eta import Pace, batch_eta


class Lane(StrEnum):
    """Heavy work (videos) and light work (documents) have separate slots,
    so a two-second PDF never waits behind an hour-long lecture."""
    HEAVY = "heavy"
    LIGHT = "light"


class State(StrEnum):
    QUEUED = "queued"
    DOWNLOADING = "downloading"
    PROCESSING = "processing"  # downloaded, being changed or waiting for it (postprocess/)
    READY = "ready"          # downloaded, waiting for an upload slot
    UPLOADING = "uploading"
    DONE = "done"            # see Job.outcome


class Outcome(StrEnum):
    UPLOADED = "uploaded"
    EXISTING = "existing"    # it was in the library already
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class Item:
    """One line of a batch file. `batch` names the batch it belongs to when a
    file holds several ("" = the one it was submitted to)."""
    position: int
    title: str
    url: str
    batch: str = ""


@dataclass
class Part:
    """One stored piece of a file (a message in the storage chat)."""
    chat_id: int
    message_id: int
    link: str = ""
    size: int = 0

    def as_dict(self) -> dict:
        return {"chat_id": self.chat_id, "message_id": self.message_id, "link": self.link, "size": self.size}


# What a file is doing now; one colour each on the dashboard (--k palette in
# app.css, STAGES in static/js/core.js and web/sharepage.py: keep them in
# step). A source or the storage names it (Progress.start / hold); left
# empty, stage_of() reads it from the state and phase.
STAGES = ("queued", "preparing", "downloading", "processing", "retrying", "waiting", "uploading")


@dataclass
class Progress:
    phase: str = ""
    done: int = 0
    total: int = 0
    percent: float = 0.0
    speed: float = 0.0
    eta: float = 0.0
    stage: str = ""   # one of STAGES, or "" = from the job's state (stage_of)
    part: int = 0     # uploads: this is part `part` of `parts`; 0 = no part is being sent
    parts: int = 0
    _t: float = field(default=0.0, repr=False)
    _d: int = field(default=0, repr=False)

    def start(self, phase: str, stage: str = "", part: int = 0, parts: int = 0) -> None:
        """A new step: everything starts from zero."""
        self.phase, self.done, self.total = phase, 0, 0
        self.percent = self.speed = self.eta = 0.0
        self.stage, self.part, self.parts = stage, part, parts
        self._t, self._d = time.monotonic(), 0

    def hold(self, phase: str, stage: str = "") -> None:
        """A step that moves no bytes (merging, waiting out a limit): how far
        it got stays, speed and time left are 0. Otherwise the last speed
        stays on the card, frozen."""
        self.phase = phase
        if stage:
            self.stage = stage
        self.speed = self.eta = 0.0
        self._t, self._d = time.monotonic(), self.done

    def update(self, done: int, total: int = 0) -> None:
        """Bytes so far. Speed is smoothed over about a second."""
        self.done, self.total = done, total or self.total
        now = time.monotonic()
        if now - self._t >= 1.0:
            instant = max(done - self._d, 0) / (now - self._t)
            self.speed = instant if not self.speed else self.speed * 0.6 + instant * 0.4
            self._t, self._d = now, done
        if self.total:
            self.percent = min(done / self.total * 100, 100.0)
            self.eta = (self.total - done) / self.speed if self.speed > 0 else 0.0

    def set(self, percent: float, speed: float = 0.0, eta: float = 0.0) -> None:
        self.percent, self.speed, self.eta = max(0.0, min(percent, 100.0)), speed, eta


@dataclass(eq=False)
class Job:
    """One file on its way from a link to the library."""
    user_id: int
    batch_id: str
    batch_name: str
    position: int
    title: str
    url: str
    file_id: str
    quality: str
    lane: Lane
    force: bool = False
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    crashes: int = 0
    tag: str = ""  # the API batch this file belongs to (core/apibatches.py), if any
    seq: int = 0  # place in its submission: a file of several batches resumes in file order

    state: State = State.QUEUED
    outcome: Outcome | None = None
    reason: str = ""
    stage: str = "download"
    detail: str = ""
    command: str = ""
    note: str = ""  # from the source (pieces left out …); shown, never saved in the queue
    progress: Progress = field(default_factory=Progress)
    run: Run | None = field(default=None, repr=False)
    # Runtime only, never saved (not in payload()): what this process has
    # learned about the job, e.g. "held" (the site that refuses the server)
    # or a source's own note such as "yt_fallback".
    hints: dict = field(default_factory=dict, repr=False)
    work: tuple[float, float] = (0.0, 0.0)  # see work_done()

    def work_done(self) -> tuple[float, float]:
        """How much of this file is downloaded and uploaded (0..1 each), for
        the time left. A ratchet: each value only rises. A retry, the next
        source or a second stream starts a tool's percent at 0 again, and
        work going back would break the estimate (eta.Rate)."""
        p = self.progress
        if self.state is State.DOWNLOADING:
            down, up = p.percent / 100, 0.0
        elif self.state in (State.PROCESSING, State.READY):  # downloaded: processing moves no bytes
            down, up = 1.0, 0.0
        elif self.state is State.UPLOADING:
            down, up = 1.0, (max(p.part, 1) - 1 + p.percent / 100) / max(p.parts, 1)
        else:
            down = up = 0.0
        old_down, old_up = self.work
        self.work = (max(old_down, min(max(down, 0.0), 1.0)), max(old_up, min(max(up, 0.0), 1.0)))
        return self.work

    def payload(self) -> dict:
        """What is needed to queue this job again (after a restart, retry)."""
        payload = {"position": self.position, "title": self.title, "url": self.url,
                   "file_id": self.file_id, "quality": self.quality, "lane": self.lane.value,
                   "force": self.force, "seq": self.seq}
        if self.tag:  # only when set: rows without one stay as they were
            payload["tag"] = self.tag
        return payload

    @classmethod
    def restore(cls, *, user_id: int, batch_id: str, batch_name: str, payload: dict,
                id: str = "", crashes: int = 0) -> Job:
        job = cls(user_id=user_id, batch_id=batch_id, batch_name=batch_name,
                  position=int(payload.get("position") or 0), title=payload.get("title") or "file",
                  url=payload["url"], file_id=payload["file_id"],
                  quality=payload.get("quality") or "720", lane=Lane(payload.get("lane") or "heavy"),
                  force=bool(payload.get("force")), crashes=crashes, tag=str(payload.get("tag") or ""),
                  seq=int(payload.get("seq") or 0))
        if id:
            job.id = id
        return job


@dataclass(eq=False)
class Run:
    """One submitted batch: its jobs and how they ended. The totals are
    derived (total = open + every outcome), so they can't disagree."""
    user_id: int
    batch_id: str
    name: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    started: float = field(default_factory=time.time)
    finished: float = 0.0
    jobs: dict[str, Job] = field(default_factory=dict)  # open jobs only
    counts: Counter = field(default_factory=Counter)
    recording: int = 0  # jobs that ended but are still being written down
    tag: str = ""       # the API batch it carries; the run id changes on resume, the tag doesn't
    notes: list[tuple[int, str, str]] = field(default_factory=list)  # (position, title, note) of uploads
    stopped: bool = False  # cancelled as a whole (not just a file of it)
    # Time left: what left the queue (Scheduler._close) and the last estimate
    # (Scheduler.measure): seconds, None while unknown; rough = early.
    pace: dict[Lane, Pace] = field(default_factory=lambda: {lane: Pace() for lane in Lane}, repr=False)
    eta_s: int | None = None
    eta_rough: bool = True
    # {position, title, reason, stage, kind, ts} per failed file, for the
    # failure card. No links: a link can carry a token.
    failures: list[dict] = field(default_factory=list, repr=False)

    @property
    def open(self) -> int:
        return len(self.jobs)

    @property
    def settled(self) -> int:
        return sum(self.counts.values())

    @property
    def total(self) -> int:
        return self.open + self.settled

    @property
    def percent(self) -> float:
        return self.settled / self.total * 100 if self.total else 100.0

    def eta(self) -> float:
        """The time left in seconds, 0 while unknown (eta_s says None).
        From the last measure(), which the scheduler runs every few seconds."""
        return float(self.eta_s or 0)

    def left(self) -> dict[str, int]:
        """Open files, by lane: {total, heavy, light}."""
        heavy = sum(job.lane is Lane.HEAVY for job in list(self.jobs.values()))
        return {"total": self.open, "heavy": heavy, "light": self.open - heavy}

    def tally(self) -> tuple[dict[Lane, int], dict[Lane, tuple[float, float]]]:
        """Open files and their work (downloaded, uploaded), by lane. Moves
        each job's ratchet (Job.work_done)."""
        remaining = dict.fromkeys(Lane, 0)
        down, up = dict.fromkeys(Lane, 0.0), dict.fromkeys(Lane, 0.0)
        for job in list(self.jobs.values()):
            d, u = job.work_done()
            remaining[job.lane] += 1
            down[job.lane] += d
            up[job.lane] += u
        return remaining, {lane: (down[lane], up[lane]) for lane in Lane}

    def measure(self, now: float) -> tuple[dict[Lane, int], dict[Lane, tuple[float, float]]]:
        """Estimate the time left (eta_s, eta_rough); `now` is monotonic.
        Called every few seconds by the scheduler, never per viewer: the
        samples must not depend on who watches."""
        remaining, work = self.tally()
        self.eta_s, self.eta_rough = batch_eta(self.pace, remaining, work, now)
        return remaining, work


def stage_of(job: Job) -> str:
    """The stage shown for a job (one of STAGES; a finished one: its outcome).
    Its own word if a source or the storage set one, otherwise read from its
    state and phase (a source that names no stage). The one place that
    decides it: the dashboard, shared pages and the bot's card use this."""
    if job.state is State.QUEUED:
        return "queued"
    if job.state is State.READY:
        return "waiting"
    if job.state is State.PROCESSING:  # post-processing, or waiting for it (postprocess/)
        return "processing"
    if job.state is State.DONE:
        return job.outcome.value if job.outcome else ""
    p = job.progress
    if p.stage in STAGES:
        return p.stage
    phase = (p.phase or "").lower()
    if job.state is State.UPLOADING:
        return ("processing" if phase.startswith("splitting")
                else "retrying" if phase.startswith("waiting") else "uploading")
    if phase.startswith("retrying"):
        return "retrying"
    if phase.startswith(("processing", "merging")):
        return "processing"
    return "downloading" if p.done or p.percent else "preparing"
