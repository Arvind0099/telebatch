"""asyncio helpers."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, TypeVar

T = TypeVar("T")


async def in_thread(fn: Callable[..., T], *args: Any) -> T:
    """asyncio.to_thread that can't be left behind.

    A thread can't be interrupted: when a task is cancelled during
    `to_thread`, the thread keeps going after the task is gone, and may
    create a folder or open a file somebody has just cleaned up. This waits
    for the thread to finish before the cancel goes on.
    """
    work = asyncio.ensure_future(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        await asyncio.wait({work})
        raise
