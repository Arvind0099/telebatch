"""Where finished files go. Two implementations of the same small interface:

telegram.py   the real one: a Telegram channel
local.py      a folder; used by the demo mode and the tests
"""
from __future__ import annotations

from pathlib import Path
from typing import Protocol

from telebatch.core.models import Job, Part
from telebatch.sources.base import Fetched


class Storage(Protocol):
    name: str

    async def upload(self, job: Job, fetched: Fetched, work_dir: Path) -> list[Part]:
        """Store the file and return its parts. All parts or an exception."""

    async def put_backup(self, path: Path, caption: str) -> str:
        """Store a database backup; returns a link."""

    async def newest_backup(self, target: Path) -> Path | None:
        """Download the newest backup to `target`, or None."""
