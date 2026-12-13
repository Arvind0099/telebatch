"""What the machine looks like: memory of the bot AND its children, disk, CPU,
the bot's own work folder, and when the platform restarts it next."""
from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

import psutil

from telebatch.utils.text import human_time

_PROCESS = psutil.Process()
_STARTED = time.time()

WORK_EVERY = 15.0               # walk the work folder at most this often
RESTART_AFTER = 24 * 3600       # Heroku restarts a dyno 24 h after it started…
RESTART_SPREAD = 216 * 60       # …plus up to 216 random minutes
_work: dict = {"at": -WORK_EVERY, "path": "", "bytes": 0, "files": 0}


def memory_limit_mb() -> int:
    """The container's limit, 0 if there is none."""
    for path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            raw = Path(path).read_text().strip()
        except OSError:
            continue
        if raw.isdigit() and 0 < int(raw) < 64 * 1024**3:
            return int(raw) // 1048576
    return 0


_LIMIT = memory_limit_mb()


def work_usage(path: Path) -> tuple[int, int]:
    """(bytes, files) under the bot's work folder. On a shared host the
    disk's free space moves with other tenants; this is the bot's own part.
    A video download can leave thousands of fragments, so the walk is
    cached for WORK_EVERY seconds. Symlinks are not followed and a file that
    vanishes while we look is skipped. Blocking."""
    now = time.monotonic()
    if _work["path"] == str(path) and now - _work["at"] < WORK_EVERY:
        return _work["bytes"], _work["files"]
    total = files = 0
    folders = [str(path)]
    while folders:
        try:
            with os.scandir(folders.pop()) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            folders.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                            files += 1
                    except OSError:  # gone meanwhile
                        continue
        except OSError:
            continue
    _work.update(at=now, path=str(path), bytes=total, files=files)
    return total, files


def platform_started(now: float | None = None) -> float:
    """When this container started: the start of PID 1, if that is a time a
    daily-restarted container can have, else the bot's own start. PID 1,
    because /restart replaces the bot in place (it is still the same dyno)
    and the container's entrypoint runs a while before Python starts."""
    now = time.time() if now is None else now
    try:
        started = psutil.Process(1).create_time()
    except (psutil.Error, OSError, ValueError):
        started = 0.0
    if now - (RESTART_AFTER + RESTART_SPREAD + 3600) <= started <= now:
        return started
    return _STARTED


def dyno_clock(started: float, dyno: str, resumes: bool = True) -> dict | None:
    """When the platform restarts this container next: Heroku cycles a dyno
    24 h + up to 216 minutes after it started (a deploy or a config change
    starts the count again). None where DYNO is not set."""
    if not dyno:
        return None
    earliest = started + RESTART_AFTER
    return {"dyno": dyno, "started": started, "earliest": earliest, "latest": earliest + RESTART_SPREAD,
            "resumes": resumes}


def restart_text(restart: dict, now: float | None = None) -> str:
    """'in 3h to 6h 36m', 'any time now, at the latest in 40m' or 'overdue'."""
    now = time.time() if now is None else now
    earliest, latest = restart["earliest"], restart["latest"]
    if now < earliest:
        return f"in {human_time(earliest - now)} to {human_time(latest - now)}"
    if now < latest:
        return f"any time now, at the latest in {human_time(latest - now)}"
    return "overdue"


def snapshot(data_dir: Path, db_path: Path, work_dir: Path | None = None) -> dict:
    """Blocking (walks /proc): call it in a thread."""
    rss, children = _PROCESS.memory_info().rss, 0
    for child in _PROCESS.children(recursive=True):
        try:
            rss += child.memory_info().rss
            children += 1
        except psutil.Error:
            pass
    disk = shutil.disk_usage(data_dir)
    size = sum(p.stat().st_size for p in (db_path, db_path.with_name(db_path.name + "-wal")) if p.exists())
    work, files = work_usage(work_dir) if work_dir else (0, 0)
    return {"memory_mb": round(rss / 1048576), "memory_limit_mb": _LIMIT, "processes": children + 1,
            "cpu": psutil.cpu_percent(interval=None), "disk_free_gb": round(disk.free / 1024**3, 1),
            "disk_used_pct": round(disk.used / disk.total * 100) if disk.total else 0,
            "uptime": int(time.time() - _STARTED), "db_size": size,
            "work_mb": round(work / 1048576, 1), "work_files": files}
