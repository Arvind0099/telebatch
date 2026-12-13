"""Uploads to a Telegram channel (through a Pyrogram-compatible client)."""
from __future__ import annotations

import asyncio
import html
import logging
import os
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from telebatch.config import Settings
from telebatch.core.errors import JobError
from telebatch.core.models import Job, Part
from telebatch.sources.base import Fetched
from telebatch.storage import media, thumbs
from telebatch.utils.text import clip

LOG = logging.getLogger("telebatch.telegram")

SEND_ATTEMPTS = 3
MAX_FLOOD_WAIT = 600
BACKUP_TAG = "#telebatch_backup"


def message_link(chat_id: int, message_id: int) -> str:
    text = str(chat_id)
    return f"https://t.me/c/{text[4:]}/{message_id}" if text.startswith("-100") else ""


class TelegramStorage:
    name = "telegram"

    def __init__(self, client: Any, settings: Settings,
                 user_options: Callable[[int], Awaitable[dict]]):
        self.client, self.settings = client, settings
        self._user_options = user_options  # caption text and thumbnail of a user

    # ── uploading ───────────────────────────────────────────────────
    async def upload(self, job: Job, fetched: Fetched, work_dir: Path) -> list[Part]:
        limit = self.settings.split_mb * 1024 * 1024
        options = await self._user_options(job.user_id)
        paths = [fetched.path]
        if fetched.path.stat().st_size > limit:
            job.progress.start("Splitting", stage="processing")
            split = media.split_video if fetched.kind == "video" else media.split_bytes
            paths = await split(fetched.path, limit, work_dir)
            await asyncio.to_thread(fetched.path.unlink)  # the parts are complete copies
        parts = []
        for number, path in enumerate(paths, start=1):
            label = f"Part {number}/{len(paths)}" if len(paths) > 1 else ""
            parts.append(await self._send(job, fetched.kind, path, label, options, work_dir, (number, len(paths))))
            if len(paths) > 1:
                await asyncio.to_thread(path.unlink)
        return parts

    async def _send(self, job: Job, kind: str, path: Path, label: str, options: dict, work_dir: Path,
                    part: tuple[int, int] = (1, 1)) -> Part:
        caption = self.caption(job, label, options)
        # The user's own, else the owner's default for this kind, else (videos) a frame.
        thumb = options.get("thumb") or (options.get("default_thumbs") or {}).get(thumbs.kind_for(kind)) or None
        if thumb and not await asyncio.to_thread(os.path.isfile, thumb):
            thumb = None  # replaced or removed meanwhile: an upload never fails for a picture
        size = path.stat().st_size
        common = {"chat_id": self.settings.storage_chat, "caption": caption, "thumb": thumb,
                  "progress": self._progress(job)}
        if kind == "video":
            info = await media.probe(path)
            if not thumb:
                found = await media.thumbnail(path, info.duration, work_dir / f"{path.stem[:40]}.thumb.jpg")
                common["thumb"] = str(found) if found else None
            message = await self._attempt(job, label, part, lambda: self.client.send_video(
                video=str(path), duration=info.duration, width=info.width, height=info.height,
                **common))
        elif kind == "audio":
            info = await media.probe(path)
            message = await self._attempt(job, label, part, lambda: self.client.send_audio(
                audio=str(path), duration=info.duration, title=clip(job.title, 60), **common))
        else:
            message = await self._attempt(job, label, part, lambda: self.client.send_document(
                document=str(path), **common))
        if message is None:
            raise JobError("Telegram did not confirm the upload")
        return Part(message.chat.id, message.id, message_link(message.chat.id, message.id), size)

    async def _attempt(self, job: Job, label: str, part: tuple[int, int], send: Callable[[], Awaitable[Any]]) -> Any:
        """Retry a single send, never the whole file: parts that went
        through are not sent twice. `part`: (number, of how many), so the
        time left knows how much of a split file is up."""
        for attempt in range(1, SEND_ATTEMPTS + 1):
            job.progress.start(f"Uploading {label}".strip(), stage="uploading", part=part[0], parts=part[1])
            try:
                return await send()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                wait = flood_seconds(e)
                if attempt == SEND_ATTEMPTS or wait > MAX_FLOOD_WAIT:
                    raise JobError(f"upload failed: {clip(str(e) or type(e).__name__, 120)}",
                                   f"{type(e).__name__}: {e}") from e
                wait = wait + 2 if wait else 4 * attempt
                LOG.warning("Upload of %s failed (%s); retrying in %ss", job.title, type(e).__name__, wait)
                job.progress.hold(f"Waiting {wait}s", "retrying")
                await asyncio.sleep(wait)

    @staticmethod
    def _progress(job: Job):
        last = 0.0

        async def report(current: int, total: int) -> None:
            nonlocal last
            now = time.monotonic()
            if current == total or now - last > 0.5:
                last = now
                job.progress.update(current, total)
        return report

    @staticmethod
    def caption(job: Job, label: str, options: dict) -> str:
        lines = [f"<b>{job.position}. {html.escape(clip(job.title, 250))}</b>",
                 f"\n📦 {html.escape(clip(job.batch_name, 150))}"]
        if label:
            lines.append(f"🧩 {label}")
        if job.note:
            lines.append(f"⚠️ {html.escape(clip(job.note, 250))}")
        if options.get("caption"):
            lines.append(f"\n{html.escape(clip(options['caption'], 250))}")
        return "\n".join(lines)

    # ── backups ─────────────────────────────────────────────────────
    async def put_backup(self, path: Path, caption: str) -> str:
        """Send the backup and pin it. A fresh container finds it through
        the pin, so no other database is needed to find the database."""
        message = await self.client.send_document(
            self.settings.backup_chat or self.settings.storage_chat, document=str(path),
            caption=f"{BACKUP_TAG}\n{html.escape(caption)}")
        try:
            await message.pin(disable_notification=True)
        except Exception as e:
            LOG.warning("The backup was sent but could not be pinned (%s). Let the bot pin messages there, "
                        "or restoring on a fresh server will not find it.", type(e).__name__)
        return message_link(message.chat.id, message.id)

    async def newest_backup(self, target: Path) -> Path | None:
        """The pinned backup, downloaded to `target`; None when nothing is
        pinned. Errors are raised: "could not look" is not "there is none",
        and a fresh disk taken for an empty library would soon have its
        empty backup pinned over the good one (the caller retries)."""
        chat = await self.client.get_chat(self.settings.backup_chat or self.settings.storage_chat)
        message = getattr(chat, "pinned_message", None)
        if not message or not message.document or BACKUP_TAG not in (message.caption or ""):
            return None
        target.parent.mkdir(parents=True, exist_ok=True)
        saved = await self.client.download_media(message, file_name=str(target.resolve()))
        return Path(saved) if saved else None


def flood_seconds(error: BaseException) -> int:
    """Seconds Telegram asks to wait, for any FloodWait-like error."""
    if type(error).__name__ in ("FloodWait", "FloodPremiumWait", "SlowmodeWait"):
        value = getattr(error, "value", 0)
        return int(value) if isinstance(value, (int, float)) else 0
    return 0
