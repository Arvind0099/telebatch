"""Logging that never blocks the event loop.

A log call only puts the record on a queue; one background thread writes to
the console and to a size-limited file. Every message passes the masker
first. The newest entries are also kept in memory for the Logs page.
"""
from __future__ import annotations

import logging
import logging.handlers
import queue
import sys
from collections import deque
from pathlib import Path

from telebatch.utils import clock
from telebatch.utils.masking import Masker

FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
DATEFMT = "%Y-%m-%d %H:%M:%S"


class ZonedFormatter(logging.Formatter):
    """Line times in the TIMEZONE setting, asked for on every line so a
    change applies at once. Same text shape as before (no zone suffix)."""

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        return clock.fmt(record.created, datefmt or DATEFMT)


class _MaskingQueueHandler(logging.handlers.QueueHandler):
    def __init__(self, q: queue.SimpleQueue, masker: Masker):
        super().__init__(q)
        self._masker = masker

    def prepare(self, record: logging.LogRecord) -> logging.LogRecord:
        record = super().prepare(record)  # message and traceback are merged here
        record.msg = record.message = self._masker(record.getMessage())
        record.args = None
        return record


class RingBuffer(logging.Handler):
    """The newest log entries, numbered, for the dashboard."""

    def __init__(self, size: int = 3000):
        super().__init__()
        self.entries: deque[dict] = deque(maxlen=size)
        self.seq = 0

    def emit(self, record: logging.LogRecord) -> None:
        self.seq += 1
        self.entries.append({"n": self.seq, "t": record.created, "level": record.levelname,
                             "src": record.name.removeprefix("telebatch."), "msg": record.getMessage()})

    def since(self, number: int, limit: int = 1000) -> list[dict]:
        return [e for e in list(self.entries) if e["n"] > number][-limit:]


class LogSystem:
    def __init__(self, data_dir: Path, level: str, masker: Masker):
        data_dir.mkdir(parents=True, exist_ok=True)
        self.path = data_dir / "telebatch.log"
        self.ring = RingBuffer()
        formatter = ZonedFormatter(FORMAT, DATEFMT)
        console = logging.StreamHandler(sys.stderr)
        self._file = logging.handlers.RotatingFileHandler(
            self.path, maxBytes=5 * 1024 * 1024, backupCount=1, encoding="utf-8")
        for handler in (console, self._file):
            handler.setFormatter(formatter)
        q: queue.SimpleQueue = queue.SimpleQueue()
        self._queue_handler = _MaskingQueueHandler(q, masker)
        self._listener = logging.handlers.QueueListener(q, console, self._file, self.ring)
        root = logging.getLogger()
        root.setLevel(level)
        root.handlers[:] = [self._queue_handler]
        for noisy in ("pyrogram", "aiohttp.access", "asyncio", "pymongo"):
            logging.getLogger(noisy).setLevel(logging.WARNING)
        self._listener.start()

    def files(self) -> list[Path]:
        return [p for p in (self.path, self.path.with_name(self.path.name + ".1")) if p.exists()]

    def size(self) -> int:
        """Bytes in the log file and its rotated copy. Blocking."""
        return sum(p.stat().st_size for p in self.files())

    def clear(self) -> int:
        """Empty the log file, drop the rotated copy and the dashboard's
        lines; returns the bytes removed. Blocking: call it in a thread.
        Under the file handler's lock, so the writer thread can't add a line
        in between. The ring's numbering goes on (the Logs page asks for
        lines after the last number it saw)."""
        handler = self._file
        handler.acquire()
        try:
            removed = self.size()
            if handler.stream:
                handler.stream.seek(0)
                handler.stream.truncate()
            else:
                self.path.write_bytes(b"")
            self.path.with_name(self.path.name + ".1").unlink(missing_ok=True)
            self.ring.entries.clear()
        finally:
            handler.release()
        return removed

    def stop(self) -> None:
        logging.getLogger().removeHandler(self._queue_handler)
        self._listener.stop()
        self._file.close()
