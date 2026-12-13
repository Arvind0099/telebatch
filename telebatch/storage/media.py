"""ffprobe / ffmpeg helpers: size and length of a video, one thumbnail frame,
and splitting a file that is too big for Telegram."""
from __future__ import annotations

import asyncio
import json
import logging
import math
from dataclasses import dataclass
from pathlib import Path

from telebatch.core.errors import JobError, PermanentError
from telebatch.utils import proc
from telebatch.utils.aio import in_thread

LOG = logging.getLogger("telebatch.media")

THUMB_SIDE = 320                  # Telegram's maximum
_GATE = asyncio.Semaphore(2)      # at most two ffmpeg helpers at a time


@dataclass
class MediaInfo:
    duration: int = 0
    width: int = 0
    height: int = 0


async def probe(path: Path) -> MediaInfo:
    """Zeros for whatever can't be told. Width and height are as displayed
    (a rotated phone recording reports them swapped)."""
    async with _GATE:
        try:
            result = await proc.run(
                ["ffprobe", "-hide_banner", "-loglevel", "error", "-print_format", "json",
                 "-show_format", "-show_streams", "-select_streams", "v:0", str(path)],
                timeout=60, tail_lines=2000)
        except FileNotFoundError:
            LOG.warning("ffprobe is not installed; videos are sent without length and size")
            return MediaInfo()
    if not result.ok:
        return MediaInfo()
    try:
        data = json.loads(result.out)
        stream = (data.get("streams") or [{}])[0]
        duration = float((data.get("format") or {}).get("duration") or stream.get("duration") or 0)
        width, height = int(stream.get("width") or 0), int(stream.get("height") or 0)
        rotation = (stream.get("tags") or {}).get("rotate") or 0
        for side in stream.get("side_data_list") or []:
            rotation = side.get("rotation", rotation)
        if abs(int(float(rotation))) % 180 == 90:
            width, height = height, width
        return MediaInfo(math.floor(duration + 0.5), width, height)
    except (ValueError, TypeError):
        return MediaInfo()


async def thumbnail(path: Path, duration: int, target: Path) -> Path | None:
    """One frame from the middle. `-threads 1` BEFORE -i limits the decoder,
    which otherwise keeps frame buffers for every CPU core (hundreds of MB
    on a 1080p file instead of about 30)."""
    argv = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-threads", "1",
            "-ss", str(max(duration, 2) // 2), "-i", str(path), "-an", "-sn", "-frames:v", "1",
            "-threads", "1", "-vf", f"scale={THUMB_SIDE}:{THUMB_SIDE}:force_original_aspect_ratio=decrease",
            "-q:v", "4", "-y", str(target)]
    async with _GATE:
        try:
            result = await proc.run(argv, timeout=60)
        except FileNotFoundError:
            return None
    return target if result.ok and target.exists() and target.stat().st_size else None


async def split_video(path: Path, limit: int, work_dir: Path) -> list[Path]:
    """Equal-length parts, each of them playable. All parts or an exception:
    a silently missing part would be worse than a failure."""
    info = await probe(path)
    if not info.duration:
        raise PermanentError("too big for Telegram and could not be split (unknown length)")
    size = path.stat().st_size
    fewest = size // limit + 1
    for count in (fewest, fewest + 1):  # uneven bitrate: one more part usually does it
        parts = await _cut(path, info.duration, count, work_dir)
        if all(p.stat().st_size <= limit for p in parts):
            return parts
        for p in parts:
            p.unlink(missing_ok=True)
    raise PermanentError("could not be split into parts Telegram accepts")


async def _cut(path: Path, duration: int, count: int, work_dir: Path) -> list[Path]:
    length, parts = duration / count, []
    for i in range(count):
        target = work_dir / f"{path.stem} - part {i + 1}.mkv"
        argv = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", f"{i * length:.3f}", "-i", str(path)]
        if i < count - 1:  # the last part runs to the end: no rounding loss
            argv += ["-t", f"{length:.3f}"]
        argv += ["-map", "0", "-c", "copy", "-avoid_negative_ts", "1", "-y", str(target)]
        result = await proc.run(argv, timeout=1800, stall=0)
        if not result.ok or not target.exists():
            raise JobError(f"splitting failed at part {i + 1} of {count}", result.tail())
        parts.append(target)
    return parts


async def split_bytes(path: Path, limit: int, work_dir: Path) -> list[Path]:
    """file.zip → file.zip.001, .002 …  (joined again with `cat` or 7-Zip)"""
    def work() -> list[Path]:
        parts, number = [], 1
        with open(path, "rb") as src:
            while True:
                target = work_dir / f"{path.name}.{number:03d}"
                left = limit
                with open(target, "wb") as dst:
                    while left > 0 and (block := src.read(min(4 * 1024 * 1024, left))):
                        dst.write(block)
                        left -= len(block)
                if target.stat().st_size == 0:
                    target.unlink()
                    return parts
                parts.append(target)
                number += 1
    return await in_thread(work)
