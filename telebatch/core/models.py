"""The few objects everything else passes around."""
from __future__ import annotations

import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from enum import StrEnum


class Lane(StrEnum):
    """Heavy work (videos) and light work (documents) have separate slots,
    so a two-second PDF never waits behind an hour-long lecture."""
    HEAVY = "heavy"
    LIGHT = "light"


class State(StrEnum):
    QUEUED = "queued"
    DOWNLOADING = "downloading"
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


@dataclass
class Progress:
    phase: str = ""
    done: int = 0
    total: int = 0
    percent: float = 0.0
    speed: float = 0.0
    eta: float = 0.0
    _t: float = field(default=0.0, repr=False)
    _d: int = field(default=0, repr=False)

    def start(self, phase: str) -> None:
        self.phase, self.done, self.total = phase, 0, 0
        self.percent = self.speed = self.eta = 0.0
        self._t, self._d = time.monotonic(), 0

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
        """Rough time left, from the pace so far."""
        done = self.counts[Outcome.UPLOADED] + self.counts[Outcome.FAILED]
        if not done or not self.open:
            return 0.0
        return (time.time() - self.started) / done * self.open
