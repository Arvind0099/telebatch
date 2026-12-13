"""Post-processing: change a finished download before it is uploaded.

    download → processing → ready → upload

A Processor gets a downloaded file and may change it: the built-in one
writes a text watermark on PDFs (watermark.py, pdfmark.py); plugins add
their own (docs/ADDING_A_SOURCE.md). The scheduler runs it as a stage of its
own: the download slot is free again before processing starts, and a file
waiting for or in processing counts toward READY_LIMIT, so downloads can't
run far ahead. A file is ready (uploadable) only when processing is over.

Rules
* Post-processing never fails a file. `Skipped(reason)`: left as it is (an
  info line). Any other exception: an error line (masked) and the file is
  uploaded as it was. CancelledError always goes through.
* Never replace before checking: write the result beside the original in
  `ctx.work_dir`, check it, then `os.replace` it over the original (or return
  a new `Fetched` there). Blocking work runs through `utils.aio.in_thread`,
  programs through `utils.proc.run`: a cancel must not leave anything
  writing into a folder that is being removed.
* Settings are read when a file is processed (`ctx.options`, `ctx.settings`),
  never copied into a constant: a change applies to the next file. Files
  already in the library are not processed again (`force` downloads anew).

This module imports nothing that imports config.py (config reads the
watermark's limits from pdfmark.py, which imports `Skipped` from here).
"""
from __future__ import annotations

import asyncio
import logging
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from telebatch.utils.masking import mask

if TYPE_CHECKING:
    from telebatch.config import Settings
    from telebatch.core.models import Job
    from telebatch.sources.base import Fetched

__all__ = ["Pipeline", "ProcessContext", "Processor", "Skipped", "mark_processing"]

LOG = logging.getLogger("telebatch.postprocess")

Options = Callable[[], Awaitable[dict]]


class Skipped(Exception):
    """This file is left as it is (the message says why). Not an error."""


def mark_processing(job: Job, phase: str) -> None:
    """The job is in the processing stage, doing `phase` ("Watermarking",
    "Waiting to process"): what the live card and the dashboard show.
    `job.stage` is what a failure record would name; the progress stage is
    the colour of the row (core/models.py STAGES)."""
    job.stage = "process"
    job.progress.start(phase, stage="processing")


@dataclass
class ProcessContext:
    """Handed to Processor.applies() and run(). Write only inside `work_dir`:
    it belongs to this job alone and is deleted afterwards."""
    job: Job
    fetched: Fetched
    work_dir: Path
    settings: Settings
    options: dict[str, Any] = field(default_factory=dict)  # options.current(), read for this file

    @property
    def path(self) -> Path:
        return self.fetched.path

    @property
    def progress(self):
        return self.job.progress


class Processor(ABC):
    """Subclass, set `name`, implement `applies` and `run`."""

    name: str = ""
    phase: str = "Processing"  # shown on the live card while it runs
    order: int = 100           # lower runs first (a converter before the watermark)

    @abstractmethod
    async def applies(self, ctx: ProcessContext) -> bool:
        """Is this file mine, with the settings as they are now? Quick: no
        network, at most a look at the first bytes (in a thread)."""

    @abstractmethod
    async def run(self, ctx: ProcessContext) -> Fetched | None:
        """Change the file. Return None when it was replaced in place, or a
        new Fetched for a new file inside ctx.work_dir. Raise Skipped to
        leave it alone; any other error is logged and the file is uploaded
        as it was."""


class Pipeline:
    """The processors, in order, and the options they are given."""

    def __init__(self, processors: Iterable[Processor] = (), options: Options | None = None):
        self.processors: list[Processor] = []
        self._options = options
        for processor in processors:
            self.add(processor)

    def __bool__(self) -> bool:
        return bool(self.processors)

    @classmethod
    def discover(cls, plugin_modules: Iterable = (), options: Options | None = None) -> Pipeline:
        """The built-in processors plus the Processor classes of the plugin
        files. Those are the modules the source registry has loaded
        (`Registry.plugin_modules`): a file is executed once, and one that
        failed to load is skipped here as well."""
        from telebatch.postprocess.watermark import PdfWatermark
        pipeline = cls([PdfWatermark()], options)
        for module in plugin_modules:
            pipeline._collect(module)
        LOG.info("Post-processing: %s", ", ".join(p.name for p in pipeline.processors) or "none")
        return pipeline

    def _collect(self, module) -> None:
        for value in list(vars(module).values()):
            if (isinstance(value, type) and issubclass(value, Processor) and value is not Processor
                    and value.__module__ == module.__name__ and not getattr(value, "__abstractmethods__", None)):
                try:
                    self.add(value())
                except Exception:  # one broken plugin must not stop the bot
                    LOG.exception("Processor %s could not be created", value.__name__)

    def add(self, processor: Processor) -> None:
        """A processor with the name of one that is there replaces it."""
        processor.name = processor.name or type(processor).__name__
        self.processors = sorted([p for p in self.processors if p.name != processor.name] + [processor],
                                 key=lambda p: p.order)

    # ── used by the scheduler ───────────────────────────────────────
    async def context(self, job: Job, fetched: Fetched, work_dir: Path, settings: Settings) -> ProcessContext | None:
        """The context with the options as they are now; None if they
        can't be read (the file is then uploaded as it is)."""
        try:
            options = await self._options() if self._options else {}
        except Exception as e:
            LOG.error("Post-processing settings could not be read, %s is uploaded as it is: %s",
                      job.title, mask(f"{type(e).__name__}: {e}"))
            return None
        return ProcessContext(job, fetched, work_dir, settings, dict(options))

    async def wanted(self, ctx: ProcessContext) -> bool:
        """Does any processor want this file? Decides whether it goes through
        the processing stage at all."""
        for processor in self.processors:
            if await self._applies(processor, ctx):
                return True
        return False

    async def run(self, ctx: ProcessContext) -> Fetched:
        """Every processor that applies, in order. Never raises, except
        CancelledError. Returns what is to be uploaded."""
        for processor in self.processors:
            if not await self._applies(processor, ctx):  # asked again: a setting may have changed
                continue
            mark_processing(ctx.job, processor.phase)
            started = time.monotonic()
            try:
                # A processor that hangs must not hold the file for ever.
                async with asyncio.timeout(ctx.settings.job_timeout):
                    result = await processor.run(ctx)
                if result is not None:
                    ctx.fetched = _inside(result, ctx.work_dir)
            except Skipped as e:
                LOG.info("%s: %s left as it is (%s)", processor.name, ctx.job.title, e)
            except TimeoutError:
                # Work in a thread can't be stopped: it may still finish (and replace the
                # file in place) after this. Say so instead of "uploaded without it".
                LOG.error("%s did not finish on %s in time; it is uploaded as the file is now", processor.name,
                          ctx.job.title)
            except Exception as e:  # CancelledError is no Exception: it goes through
                LOG.error("%s failed on %s; it is uploaded without it: %s", processor.name, ctx.job.title,
                          mask(f"{type(e).__name__}: {e}"))
            else:
                LOG.debug("%s: %s done in %.1fs", processor.name, ctx.job.title, time.monotonic() - started)
        return ctx.fetched

    @staticmethod
    async def _applies(processor: Processor, ctx: ProcessContext) -> bool:
        try:
            return bool(await processor.applies(ctx))
        except Exception as e:
            LOG.error("%s.applies failed on %s: %s", processor.name, ctx.job.title, mask(f"{type(e).__name__}: {e}"))
            return False


def _inside(result: Fetched, work_dir: Path) -> Fetched:
    """A new file a processor returned: it must be a real, non-empty file in
    the job's own folder (that folder is removed after the upload)."""
    path = Path(result.path)
    if work_dir.resolve() not in path.resolve().parents:
        raise ValueError("the new file is not inside the job's folder")
    if not path.is_file() or not path.stat().st_size:
        raise ValueError("the new file is missing or empty")
    return result
