"""What the machine looks like: memory of the bot AND its children, disk, CPU."""
from __future__ import annotations

import shutil
import time
from pathlib import Path

import psutil

_PROCESS = psutil.Process()
_STARTED = time.time()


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


def snapshot(data_dir: Path, db_path: Path) -> dict:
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
    return {"memory_mb": round(rss / 1048576), "memory_limit_mb": _LIMIT, "processes": children + 1,
            "cpu": psutil.cpu_percent(interval=None), "disk_free_gb": round(disk.free / 1024**3, 1),
            "disk_used_pct": round(disk.used / disk.total * 100) if disk.total else 0,
            "uptime": int(time.time() - _STARTED), "db_size": size}
