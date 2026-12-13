"""Default thumbnails: one for videos (and audio), one for documents, set by
the owner and used for every upload of somebody who has no /thumb of their own.

A picture is stored in the database (kv `thumb:default:<kind>`) as a JPEG of
at most 320 px, because Telegram ignores bigger thumbnails and anything that
is not a JPEG. The file on disk is only a copy, named after the version, so a
new picture never meets an old copy; it is written again when the disk was
wiped.
"""
from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid
from pathlib import Path

from telebatch.db.store import StoreError
from telebatch.utils import proc
from telebatch.utils.aio import in_thread

KINDS = ("video", "document")
PREFIX = "thumb:default:"
SIDE = 320                    # Telegram's limit for thumbnails
MAX_BYTES = 8 * 1024 * 1024   # what the dashboard accepts in one request
MAX_PIXELS = 40_000_000       # refused before anything is decoded
NOT_A_PICTURE = "That is not a picture (jpg, png or webp)."
TOO_LARGE = "The picture is too large."
_LOCKS: dict = {}  # one per event loop: a lock that once waited belongs to its loop


def key(kind: str) -> str:
    if kind not in KINDS:
        raise StoreError("There are thumbnails for videos and for documents only.")
    return PREFIX + kind


def kind_for(file_kind: str) -> str:
    """Which default an upload uses: documents theirs, video and audio the video one."""
    return "document" if file_kind == "document" else "video"


def sniff(data: bytes) -> str:
    """The ffmpeg demuxer for this picture, or "". Only the three formats
    are passed on: ffmpeg would also read playlists, which can point
    anywhere."""
    if data[:3] == b"\xff\xd8\xff":
        return "jpeg_pipe"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png_pipe"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp_pipe"
    return ""


def describe(record: dict | None) -> dict:
    record = record or {}
    return {"set": bool(record.get("jpg")), "width": int(record.get("width") or 0),
            "height": int(record.get("height") or 0), "size": int(record.get("size") or 0),
            "updated": float(record.get("updated") or 0)}


def cache_path(data_dir: Path, kind: str, record: dict) -> Path:
    version = int(float(record.get("updated") or 0) * 1000)
    return data_dir / "thumbs" / f"default-{kind}-{version}.jpg"


def write_copy(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    temp.write_bytes(data)
    temp.replace(path)  # complete or not there: an upload never sends half a picture


def forget_copies(data_dir: Path, kind: str, keep: Path | None = None) -> None:
    """Old copies of this kind go: only the database holds the picture."""
    for path in (data_dir / "thumbs").glob(f"default-{kind}-*.jpg"):
        if path != keep:
            path.unlink(missing_ok=True)


async def _size(path: Path, demuxer: str) -> tuple[int, int] | None:
    result = await proc.run(["ffprobe", "-v", "error", "-f", demuxer, "-select_streams", "v:0",
                             "-show_entries", "stream=width,height", "-of", "json", str(path)],
                            timeout=30, tail_lines=200)
    if not result.ok:
        return None
    try:
        stream = (json.loads(result.out).get("streams") or [{}])[0]
        width, height = int(stream.get("width") or 0), int(stream.get("height") or 0)
    except (ValueError, TypeError, AttributeError):
        return None
    return (width, height) if width and height else None


async def convert(data: bytes, folder: Path) -> dict:
    """A jpg/png/webp → the database record of a thumbnail. StoreError with a
    message for people if it is none, or too big."""
    if not data:
        raise StoreError("No picture was sent.")
    if len(data) > MAX_BYTES:
        raise StoreError(TOO_LARGE)
    demuxer = sniff(data)
    if not demuxer:
        raise StoreError(NOT_A_PICTURE)
    stem = folder / f"incoming-{uuid.uuid4().hex[:12]}"
    raw, out = stem.with_suffix(".img"), stem.with_suffix(".jpg")
    await in_thread(write_copy, raw, data)
    try:
        async with _one():  # a big picture decodes into a lot of memory: one at a time
            size = await _size(raw, demuxer)
            if not size:
                raise StoreError(NOT_A_PICTURE)
            if size[0] * size[1] > MAX_PIXELS:  # told by the header, before anything is decoded
                raise StoreError(TOO_LARGE)
            result = await proc.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-threads", "1", "-f", demuxer,
                                     "-i", str(raw), "-frames:v", "1",
                                     "-vf", f"scale={SIDE}:{SIDE}:force_original_aspect_ratio=decrease",
                                     "-q:v", "4", "-y", str(out)], timeout=30)
            jpg = await in_thread(_read, out) if result.ok else b""
            if not jpg:
                raise StoreError(NOT_A_PICTURE)
            width, height = await _size(out, "jpeg_pipe") or (min(size[0], SIDE), min(size[1], SIDE))
    except FileNotFoundError:
        raise StoreError("ffmpeg is not installed, so no thumbnail can be made.") from None
    finally:
        await in_thread(_remove, raw, out)
    return {"jpg": base64.b64encode(jpg).decode(), "width": width, "height": height, "size": len(jpg),
            "updated": time.time()}


def _one() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    if loop not in _LOCKS:
        _LOCKS.clear()
        _LOCKS[loop] = asyncio.Lock()
    return _LOCKS[loop]


def _read(path: Path) -> bytes:
    return path.read_bytes() if path.is_file() else b""


def _remove(*paths: Path) -> None:
    for path in paths:
        path.unlink(missing_ok=True)
