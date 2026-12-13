"""How long a batch still needs. Pure code, standard library only.

The unit of work is a file, and parts of running files count: a batch of
hour-long lectures has an honest estimate about a minute after the first
bytes move, not only once three of them have finished. Download and upload
run side by side and are measured apart; the slower of the two decides, and
so does the slower lane (videos or documents).

A job's work is a pair (downloaded, uploaded), each 0..1, that never goes
back (see Job.work_done). When it leaves the queue exactly that pair moves
from "running" into Rate.done, so the total only ever rises. A link that
fails at once did no work: a row of dead links must not make the rest look
fast.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Mapping

ETA_WINDOW = 15 * 60    # how far back the pace is measured
ETA_STEP = 10           # seconds between two kept measurements
ETA_MIN_SECONDS = 40    # no estimate from less than this
ETA_MIN_WORK = 0.02     # files; nor from less work than this
ETA_SOLID = 3           # uploads before it stops being an early estimate

HEAVY = "heavy"         # Lane.HEAVY (a StrEnum, so the same key)


class Rate:
    """Files per second through one stage of one lane."""

    def __init__(self) -> None:
        self.done = 0.0                                  # work of files that left the queue
        self._samples: deque[tuple[float, float]] = deque()  # (time, work so far), work rising

    def per_second(self, running: float, now: float) -> float | None:
        """`running`: the work on files still in the queue. None while there
        is too little to go by.

        Measured up to NOW: when nothing moves no sample is added, the span
        grows and so does the time left, instead of staying rosy. An old
        sample is only dropped while a newer one holds less work than now,
        so a pause can't turn the rate into nothing. Work present at the
        first look is not credited: the first sample already holds it.
        Samples are spaced ETA_STEP apart and cover ETA_WINDOW, so there are
        never more than about 92 however often this is called."""
        work, samples = self.done + running, self._samples
        if work > 0 and (not samples or (now - samples[-1][0] >= ETA_STEP and work > samples[-1][1])):
            samples.append((now, work))
        while len(samples) > 1 and now - samples[1][0] > ETA_WINDOW and samples[1][1] < work:
            samples.popleft()
        if not samples:
            return None
        span, gained = now - samples[0][0], work - samples[0][1]
        return gained / span if span >= ETA_MIN_SECONDS and gained >= ETA_MIN_WORK else None


class Pace:
    """One lane of one batch (or of everything running)."""

    def __init__(self) -> None:
        self.uploaded = 0
        self._down, self._up = Rate(), Rate()

    def left_queue(self, down: float, up: float) -> None:
        """A file reached its outcome after this much of it was downloaded
        and uploaded (0..1). Call exactly once per file."""
        self._down.done += down
        self._up.done += up
        self.uploaded += up >= 1

    def eta(self, remaining: int, down: float, up: float, now: float) -> float | None:
        """Seconds for `remaining` files, `down` / `up` of which (parts
        count) are downloaded / uploaded already; None while unknown."""
        down_rate, up_rate = self._down.per_second(down, now), self._up.per_second(up, now)  # both sample
        if remaining <= 0:
            return 0
        to_fetch, to_send = max(0.0, remaining - down), max(0.0, remaining - up)
        fetched = to_fetch < 0.001
        fetch = 0 if fetched else to_fetch / down_rate if down_rate else None
        # The first uploads trickle in behind the downloads and look slower
        # than they will be: trusted after ETA_SOLID, or once all is fetched.
        send = to_send / up_rate if up_rate and (fetched or self.uploaded >= ETA_SOLID) else None
        if fetched:
            return send
        return max((t for t in (fetch, send) if t is not None), default=None)


def batch_eta(paces: Mapping[str, Pace], remaining: Mapping[str, int],
              work: Mapping[str, tuple[float, float]], now: float) -> tuple[int | None, bool]:
    """(seconds until done or None, is it an early estimate). The lanes run
    beside each other, so the slowest decides. `remaining`: lane → open
    files, `work`: lane → (downloaded, uploaded) of those files."""
    etas = {lane: pace.eta(remaining.get(lane, 0), *work.get(lane, (0.0, 0.0)), now)
            for lane, pace in paces.items()}
    if not any(remaining.values()):
        return 0, False
    known = {lane: eta for lane, eta in etas.items() if eta is not None and remaining.get(lane)}
    # Documents take seconds, so they can't stand in for videos that have
    # not moved yet; the other way round is close enough.
    if not known or (remaining.get(HEAVY) and HEAVY not in known):
        return None, True
    slowest = max(known, key=lambda lane: known[lane])
    return int(known[slowest]), paces[slowest].uploaded < ETA_SOLID
