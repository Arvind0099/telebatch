"""Two bounded in-memory caches. Both are used from the event loop only, so
they need no locks, and both have a hard size limit, so they cannot leak."""
from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Hashable
from typing import Any


class LRU:
    """Least-recently-used cache with hit statistics."""

    def __init__(self, size: int = 20_000):
        self.size = size
        self.hits = self.misses = 0
        self._data: OrderedDict[Hashable, Any] = OrderedDict()

    def get(self, key: Hashable, default: Any = None) -> Any:
        try:
            self._data.move_to_end(key)
        except KeyError:
            self.misses += 1
            return default
        self.hits += 1
        return self._data[key]

    def put(self, key: Hashable, value: Any) -> None:
        self._data[key] = value
        self._data.move_to_end(key)
        while len(self._data) > self.size:
            self._data.popitem(last=False)

    def drop(self, *keys: Hashable) -> None:
        for key in keys:
            self._data.pop(key, None)

    def clear(self) -> None:
        self._data.clear()

    def __len__(self) -> int:
        return len(self._data)


class TTLCache:
    """Values that may be a little old: library totals, sync state, …"""

    def __init__(self, ttl: float, size: int = 256):
        self.ttl, self.size = ttl, size
        self._data: OrderedDict[Hashable, tuple[float, Any]] = OrderedDict()

    def get(self, key: Hashable, default: Any = None) -> Any:
        entry = self._data.get(key)
        if entry is None or entry[0] < time.monotonic():
            self._data.pop(key, None)
            return default
        return entry[1]

    def put(self, key: Hashable, value: Any) -> None:
        self._data.pop(key, None)
        self._data[key] = (time.monotonic() + self.ttl, value)
        while len(self._data) > self.size:
            self._data.popitem(last=False)

    def pop(self, key: Hashable, default: Any = None) -> Any:
        value = self.get(key, default)
        self._data.pop(key, None)
        return value

    def clear(self) -> None:
        self._data.clear()

    async def get_or(self, key: Hashable, load: Callable[[], Awaitable[Any]]) -> Any:
        missing = object()
        value = self.get(key, missing)
        if value is missing:
            value = await load()
            self.put(key, value)
        return value
