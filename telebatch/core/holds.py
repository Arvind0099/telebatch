"""Sites that refuse this server for a while (YouTube blocking the server's
IP address): their links wait, everything else goes on.

In memory only: a restart usually means a new address, so it starts clean.

    refused(key, user, wait)   a link of `key` was refused: start a wait unless
                               one is running; True = tell this user (once a streak)
    tell(key, user)            the same question for a user whose links only wait
    worked(key)                a download of `key` worked: the wait is over
    waiting(key)               do links of `key` wait right now?

A streak is waits in a row without one download of that site working. A
refusal during a running wait neither extends it nor starts a new one:
downloads that were already running when it began fall inside it.
"""
from __future__ import annotations

import time
from collections.abc import Callable


class Holds:
    def __init__(self, clock: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time):
        self._clock, self._wall = clock, wall
        self._until: dict[str, float] = {}    # monotonic end of the running wait
        self._ends: dict[str, float] = {}     # the same as Unix seconds, for people
        self._streak: dict[str, int] = {}
        self._told: dict[str, set[int]] = {}

    def refused(self, key: str, user_id: int, wait: float) -> bool:
        now = self._clock()
        if now >= self._until.get(key, 0.0):
            self._until[key] = now + wait
            self._ends[key] = self._wall() + wait
            self._streak[key] = self._streak.get(key, 0) + 1
        return self.tell(key, user_id)

    def tell(self, key: str, user_id: int) -> bool:
        """True the first time in a streak that this user's links wait."""
        told = self._told.setdefault(key, set())
        if user_id in told:
            return False
        told.add(user_id)
        return True

    def worked(self, key: str) -> bool:
        """True if this ended a streak (its links may go at once)."""
        ended = self._streak.get(key, 0) > 0
        for table in (self._until, self._ends, self._streak, self._told):
            table.pop(key, None)
        return ended

    def waiting(self, key: str) -> bool:
        return bool(key) and self._clock() < self._until.get(key, 0.0)

    def active(self) -> list[str]:
        """Keys whose links wait right now (usually none: cheap to ask)."""
        if not self._until:
            return []
        now = self._clock()
        return [key for key, until in self._until.items() if now < until]

    def left(self, key: str) -> float:
        return max(0.0, self._until.get(key, 0.0) - self._clock())

    def ends(self, key: str) -> float:
        """When the running wait ends, as Unix seconds (0 = none)."""
        return self._ends.get(key, 0.0) if self.waiting(key) else 0.0

    def streak(self, key: str) -> int:
        return self._streak.get(key, 0)
