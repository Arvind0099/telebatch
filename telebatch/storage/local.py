"""Keeps files in a folder. No Telegram account needed: demo and tests."""
from __future__ import annotations

import asyncio
import itertools
import shutil
from pathlib import Path

from telebatch.core.models import Job, Part
from telebatch.sources.base import Fetched


class LocalStorage:
    name = "local"

    def __init__(self, folder: Path):
        self.folder = folder
        self._ids = itertools.count(1)

    async def upload(self, job: Job, fetched: Fetched, work_dir: Path) -> list[Part]:
        job.progress.start("Uploading", stage="uploading", part=1, parts=1)
        number = next(self._ids)
        target = self.folder / "files" / job.file_id[:8] / fetched.path.name
        await asyncio.to_thread(target.parent.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(shutil.copyfile, fetched.path, target)
        size = target.stat().st_size
        job.progress.update(size, size)
        return [Part(0, number, "", size)]

    async def put_backup(self, path: Path, caption: str) -> str:
        target = self.folder / "backups" / path.name
        await asyncio.to_thread(target.parent.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(shutil.copyfile, path, target)
        return str(target)

    async def newest_backup(self, target: Path) -> Path | None:
        found = sorted((self.folder / "backups").glob("*.db.gz"), key=lambda p: p.stat().st_mtime)
        if not found:
            return None
        await asyncio.to_thread(shutil.copyfile, found[-1], target)
        return target
