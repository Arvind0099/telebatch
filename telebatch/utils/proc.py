"""Run external programs without ever blocking the event loop.

* output is streamed, only the last lines are kept (a progress bar printed
  for hours must not pile up in RAM)
* two clocks: a total timeout and a stall timeout (no output at all)
* a cancelled run kills the whole process tree, so no orphan ffmpeg survives
"""
from __future__ import annotations

import asyncio
import os
import re
import signal
import sys
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass

_BREAK = re.compile(rb"[\r\n]")  # progress bars redraw with \r
_MAX_LINE = 64 * 1024


@dataclass
class ProcResult:
    code: int
    out: str
    err: str
    timed_out: str = ""  # "" | "total" | "stall"

    @property
    def ok(self) -> bool:
        return self.code == 0 and not self.timed_out

    def tail(self, limit: int = 1500) -> str:
        return (self.err or self.out).strip()[-limit:]


def _kill_tree(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        if sys.platform == "win32":
            import psutil
            for child in psutil.Process(proc.pid).children(recursive=True):
                child.kill()
            proc.kill()
        else:
            os.killpg(proc.pid, signal.SIGKILL)  # own session, see run()
    except Exception:
        try:
            proc.kill()
        except ProcessLookupError:
            pass


async def run(argv: Sequence[str], *, on_line: Callable[[str], None] | None = None,
              timeout: float = 600, stall: float = 0, cwd: str | None = None,
              tail_lines: int = 80) -> ProcResult:
    """Run a program (never through a shell) and return its result.

    `on_line` sees every output line as it arrives. Only the last
    `tail_lines` are kept; a helper whose whole output matters (ffprobe)
    asks for more.
    """
    extra = {} if sys.platform == "win32" else {"start_new_session": True}
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, cwd=cwd, **extra)
    loop = asyncio.get_running_loop()
    last_output = loop.time()
    out_tail: deque[str] = deque(maxlen=tail_lines)
    err_tail: deque[str] = deque(maxlen=tail_lines)

    def emit(raw: bytes, sink: deque[str]) -> None:
        line = raw.decode("utf-8", "replace").strip()
        if not line:
            return
        sink.append(line)
        if on_line:
            try:
                on_line(line)
            except Exception:  # a progress parser must never break a download
                pass

    async def pump(stream: asyncio.StreamReader, sink: deque[str]) -> None:
        nonlocal last_output
        rest = b""
        while chunk := await stream.read(65536):
            last_output = loop.time()
            *lines, rest = _BREAK.split(rest + chunk)
            for raw in lines:
                emit(raw, sink)
            rest = rest[-_MAX_LINE:]
        emit(rest, sink)

    async def finish() -> None:
        await asyncio.gather(pump(proc.stdout, out_tail), pump(proc.stderr, err_tail))
        await proc.wait()

    work = asyncio.ensure_future(finish())
    started, timed_out = loop.time(), ""
    try:
        while not work.done():
            await asyncio.wait({work}, timeout=1.0)
            if work.done():
                break
            now = loop.time()
            if now - started > timeout:
                timed_out = "total"
            elif stall and now - last_output > stall:
                timed_out = "stall"
            if timed_out:
                break
        if not timed_out:
            await work
    finally:
        if not work.done():
            _kill_tree(proc)
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
            try:
                async with asyncio.timeout(10):
                    await proc.wait()
            except TimeoutError:
                pass
    return ProcResult(proc.returncode if proc.returncode is not None else -1,
                      "\n".join(out_tail), "\n".join(err_tail), timed_out)
