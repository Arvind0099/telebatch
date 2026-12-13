"""The processing stage of the scheduler, the pipeline, plugin processors
and the watermark's settings, on the real scheduler and database."""
import asyncio
import json
import logging
import math
import re
import shutil
import subprocess
import sys
import textwrap
import unittest
from pathlib import Path

import pytest

from telebatch.bot import views
from telebatch.config import ConfigError, Settings, live_specs
from telebatch.core.live import LiveSettings
from telebatch.core.models import Lane, Outcome, State, stage_of
from telebatch.postprocess import Pipeline, ProcessContext, Processor, Skipped, mark_processing, options, pdfmark
from telebatch.postprocess.watermark import PdfWatermark
from telebatch.sources import Fetched, Registry
from tests.helpers import SETTINGS, CoreTest, FakeSource, FakeStorage, links

MARK = b"|processed"
needs_pikepdf = unittest.skipUnless(pdfmark.available(), "needs pikepdf (pip install -r requirements-pdf.txt)")


class FakeProcessor(Processor):
    """Appends MARK to every file (or to those whose url contains `only`).
    url words: "boom" raises, "skip" skips, "slow" waits."""
    name = "fake"
    phase = "Faking"

    def __init__(self, delay: float = 0.0, only: str = ""):
        self.delay, self.only = delay, only
        self.now = self.peak = 0
        self.ran: list[str] = []
        self.cancelled: list[str] = []
        self.gate = asyncio.Event()
        self.gate.set()

    async def applies(self, ctx):
        return self.only in ctx.job.url

    async def run(self, ctx):
        self.now += 1
        self.peak = max(self.peak, self.now)
        try:
            await self.gate.wait()
            await asyncio.sleep(self.delay)
            if "boom" in ctx.job.url:
                ctx.path.write_bytes(ctx.path.read_bytes())  # touched, but the original is still whole
                raise RuntimeError("broken processor --password hunter22")
            if "skip" in ctx.job.url:
                raise Skipped("not for me")
            temp = ctx.path.with_suffix(".tmp")
            temp.write_bytes(ctx.path.read_bytes() + MARK)
            temp.replace(ctx.path)
            self.ran.append(ctx.job.url)
        except asyncio.CancelledError:
            self.cancelled.append(ctx.job.url)
            raise
        finally:
            self.now -= 1


class CheckingStorage(FakeStorage):
    """Remembers what each upload contained."""

    def __init__(self, delay: float = 0.001):
        super().__init__(delay)
        self.bodies: dict[str, bytes] = {}

    async def upload(self, job, fetched, work_dir):
        self.bodies[job.url] = fetched.path.read_bytes()
        return await super().upload(job, fetched, work_dir)


class ProcessingTest(CoreTest):
    def core(self, processor=None, **kwargs):
        core = super().core(**kwargs)
        core.processor = processor or FakeProcessor()
        core.scheduler.processors = Pipeline([core.processor])
        return core

    @staticmethod
    def held(s):
        """Places taken in READY_LIMIT: ready, waiting for or in processing."""
        return s._ready_count + len(s._processing)

    async def assert_nothing_left(self, core):
        s = core.scheduler
        self.assertEqual(await core.db.value("SELECT COUNT(*) FROM queue"), 0)
        self.assertFalse(s._tasks or s._active_files or s._processing)
        self.assertEqual(sum(len(line) for line in s._to_process.values()), 0)
        self.assertEqual(list(core.settings.work_dir.iterdir()), [])
        self.assertEqual(s._ready_count, 0)

    async def test_every_upload_is_processed_first(self):
        async with self.core(storage=CheckingStorage(), process_slots=1) as core:
            run = await core.scheduler.submit(1, "A", links(*[f"v{i}" for i in range(12)], *[f"d{i}.pdf" for i in range(12)]))
            await core.idle()
            self.assertEqual(run.counts[Outcome.UPLOADED], 24)
            for url, body in core.storage.bodies.items():
                self.assertEqual(body, url.encode() + MARK, "the uploader never sees an unprocessed file")
            self.assertLessEqual(core.processor.peak, 2, "PROCESS_SLOTS per lane")
            await self.assert_nothing_left(core)

    async def test_downloads_go_on_while_files_are_processed(self):
        processor = FakeProcessor()
        processor.gate.clear()
        async with self.core(processor, source=FakeSource(delay=0.01), heavy_slots=2, process_slots=1,
                             ready_limit=6) as core:
            run = await core.scheduler.submit(1, "A", links(*[f"v{i}" for i in range(20)]))
            s = core.scheduler
            await self.wait_for(lambda: self.held(s) >= 6 and not s._downloading)
            await asyncio.sleep(0.05)
            self.assertEqual(len(s._processing), 1)
            started = len(core.source.started)
            self.assertEqual(started, self.held(s), "the download slots are free while files wait for processing")
            self.assertLessEqual(started, 6 + 1, "files being processed count toward READY_LIMIT")
            self.assertEqual(s.slots()["process"], {"busy": 1, "limit": 2, "waiting": started - 1})
            job = s._processing[next(iter(s._processing))]
            self.assertEqual((job.state, job.progress.phase, job.stage), (State.PROCESSING, "Faking", "process"))
            waiting = [j for j in run.jobs.values() if j.state is State.PROCESSING and j.id not in s._processing]
            self.assertEqual({j.progress.phase for j in waiting}, {"Waiting to process"})
            processor.gate.set()
            await core.idle()
            self.assertEqual(run.counts[Outcome.UPLOADED], 20)
            await self.assert_nothing_left(core)

    async def test_files_nobody_wants_skip_the_stage(self):
        processor = FakeProcessor(only=".pdf")
        async with self.core(processor, storage=CheckingStorage()) as core:
            seen = []
            original = core.scheduler._process_worker

            def spy(job, fetched, source):
                seen.append(job.url)
                return original(job, fetched, source)
            core.scheduler._process_worker = spy
            run = await core.scheduler.submit(1, "A", links("v1", "v2", "d.pdf"))
            await core.idle()
            self.assertEqual(run.counts[Outcome.UPLOADED], 3)
            self.assertEqual(seen, ["http://x/d.pdf"])
            self.assertEqual(core.storage.bodies["http://x/v1"], b"http://x/v1")

    async def test_a_failing_processor_never_fails_the_file(self):
        async with self.core(storage=CheckingStorage()) as core:
            with self.assertLogs("telebatch.postprocess", logging.INFO) as logs:
                run = await core.scheduler.submit(1, "A", links("boom", "skip", "fine"))
                await core.idle()
            self.assertEqual(dict(run.counts), {Outcome.UPLOADED: 3})
            self.assertEqual(core.storage.bodies["http://x/boom"], b"http://x/boom", "the original is uploaded")
            self.assertEqual(core.storage.bodies["http://x/skip"], b"http://x/skip")
            self.assertEqual(core.storage.bodies["http://x/fine"], b"http://x/fine" + MARK)
            text = "\n".join(logs.output)
            self.assertIn("not for me", text)
            self.assertIn("RuntimeError", text)
            self.assertNotIn("hunter22", text)
            await self.assert_nothing_left(core)

    async def test_cancel_while_processing_and_while_waiting_for_it(self):
        processor = FakeProcessor()
        processor.gate.clear()
        async with self.core(processor, process_slots=1) as core:
            run = await core.scheduler.submit(1, "A", links("a", "b", "c"))
            s = core.scheduler
            await self.wait_for(lambda: s._processing and self.held(s) == 3)
            busy = s._processing[next(iter(s._processing))]
            waiting = next(j for j in run.jobs.values() if j.id not in s._processing)
            # The waiting one first: once the busy one is gone, its slot goes to the next file at once.
            self.assertTrue(await s.cancel_job(waiting.id))
            self.assertEqual(processor.cancelled, [], "a file that only waited has no processor to stop")
            await self.wait_for(lambda: self.held(s) == 2)  # its place in READY_LIMIT is given back at once
            self.assertEqual(s.slots()["process"]["waiting"], 1)
            self.assertTrue(await s.cancel_job(busy.id))
            self.assertFalse(await s.cancel_job(busy.id), "a job ends once")
            self.assertFalse(await s.cancel_job(waiting.id), "a job ends once")
            self.assertEqual(processor.cancelled, [busy.url], "the processor's own cancel ran")
            await self.wait_for(lambda: len(s._processing) == 1 and self.held(s) == 1)  # the third, the only one left
            processor.gate.set()
            await core.idle()
            self.assertEqual(dict(run.counts), {Outcome.CANCELLED: 2, Outcome.UPLOADED: 1})
            rows = await core.db.rows("SELECT outcome, COUNT(*) AS n FROM events GROUP BY outcome")
            self.assertEqual({r["outcome"]: r["n"] for r in rows}, {"cancelled": 2, "uploaded": 1})
            await self.assert_nothing_left(core)

    async def test_stop_while_processing_settles_nothing(self):
        processor = FakeProcessor()
        processor.gate.clear()
        async with self.core(processor, process_slots=1) as core:
            await core.scheduler.submit(1, "A", links("a", "b", "c"))
            await self.wait_for(lambda: core.scheduler._processing and self.held(core.scheduler) == 3)
            await core.scheduler.stop()
            self.assertEqual(len(processor.cancelled), 1)
            self.assertEqual(await core.db.value("SELECT COUNT(*) FROM queue WHERE state = 'queued'"), 3)
            self.assertEqual(await core.db.value("SELECT COUNT(*) FROM events"), 0, "stopping records nothing")
        async with self.core(storage=CheckingStorage()) as again:
            runs = await again.scheduler.resume()
            await again.idle()
            self.assertEqual(runs[0].counts[Outcome.UPLOADED], 3)
            self.assertEqual(set(again.storage.bodies.values()), {f"http://x/{n}".encode() + MARK for n in "abc"})

    async def test_random_cancels_with_processing_never_double_count(self):
        import random
        rng = random.Random(7)
        async with self.core(FakeProcessor(delay=0.002), source=FakeSource(delay=0.002), process_slots=1) as core:
            runs = [await core.scheduler.submit(u, f"B{u}", links(*[f"{u}-{i}" + (".pdf" if i % 2 else "")
                                                                    for i in range(80)])) for u in (1, 2)]
            while core.scheduler.runs:
                jobs = [j for r in core.scheduler.runs.values() for j in r.jobs.values()]
                for job in rng.sample(jobs, min(3, len(jobs))):
                    await core.scheduler.cancel_job(job.id)
                await asyncio.sleep(0.002)
            await core.idle()
            for run in runs:
                self.assertEqual((run.open, run.settled), (0, 80))
            await self.assert_nothing_left(core)

    async def test_cancelled_before_its_task_ever_ran(self):
        """A task cancelled before its first step never runs its own
        finally: the place in READY_LIMIT must not depend on it."""
        async with self.core(process_slots=1) as core:
            core.processor.gate.clear()
            s = core.scheduler
            run = await s.submit(1, "A", links("a.pdf", "b.pdf"))
            await self.wait_for(lambda: s.slots()["process"] == {"busy": 1, "limit": 2, "waiting": 1})
            waiting = next(j for j in run.jobs.values() if j.id not in s._processing)
            core.live._values["process_slots"] = 2  # what LiveSettings.set leaves behind, without an await
            s._fill_processing()  # the dispatcher's own step: starts the task, no await
            self.assertIn(waiting.id, s._processing)
            self.assertTrue(await s.cancel_job(waiting.id))  # before that task's first step
            self.assertEqual(core.processor.cancelled, [], "it never ran")
            core.processor.gate.set()
            await core.idle()
            self.assertEqual(dict(run.counts), {Outcome.UPLOADED: 1, Outcome.CANCELLED: 1})
            await self.assert_nothing_left(core)

    async def test_a_processor_may_hand_back_a_new_file(self):
        class Rename(Processor):
            name = "rename"

            async def applies(self, ctx):
                return True

            async def run(self, ctx):
                if "outside" in ctx.job.url:
                    return Fetched(ctx.work_dir.parent / "elsewhere.txt")
                target = ctx.work_dir / "renamed.txt"
                target.write_bytes(b"new")
                return Fetched(target)

        async with self.core(Rename(), storage=CheckingStorage()) as core:
            run = await core.scheduler.submit(1, "A", links("inside", "outside"))
            await core.idle()
            self.assertEqual(run.counts[Outcome.UPLOADED], 2)
            self.assertEqual(core.storage.bodies["http://x/inside"], b"new")
            self.assertEqual(core.storage.bodies["http://x/outside"], b"http://x/outside")

    async def test_a_hanging_processor_is_given_up_on(self):
        async with self.core(FakeProcessor(delay=30), storage=CheckingStorage(), job_timeout=1) as core:
            run = await core.scheduler.submit(1, "A", links("stuck"))
            await core.idle(15)
            self.assertEqual(run.counts[Outcome.UPLOADED], 1)
            self.assertEqual(core.storage.bodies["http://x/stuck"], b"http://x/stuck")

    async def test_settings_that_cannot_be_read_mean_no_processing(self):
        async def broken():
            raise OSError("database is locked")

        async with self.core(storage=CheckingStorage()) as core:
            core.scheduler.processors = Pipeline([core.processor], broken)
            with self.assertLogs("telebatch.postprocess", logging.ERROR):
                run = await core.scheduler.submit(1, "A", links("a"))
                await core.idle()
            self.assertEqual(run.counts[Outcome.UPLOADED], 1)
            self.assertEqual(core.storage.bodies["http://x/a"], b"http://x/a")


class PdfSource(FakeSource):
    """Real PDFs for *.pdf links, so the real watermark runs ("big" ones
    have 3,000 pages)."""

    async def fetch(self, ctx):
        if not ctx.url.endswith(".pdf"):
            return await super().fetch(ctx)
        target = ctx.target("pdf")
        await asyncio.to_thread(make_pdf, target, 3000 if "big" in ctx.url else 1)
        return Fetched(target)


def make_pdf(target, pages):
    import pikepdf
    pdf = pikepdf.new()
    for _ in range(pages):
        pdf.add_blank_page()
    pdf.save(target)


def watermark_on(**changes):
    async def opts():
        return {**options.current(SETTINGS), "pdf_mark_enabled": True, "pdf_mark_text": "Library copy", **changes}
    return opts


class WatermarkTest(CoreTest):
    @needs_pikepdf
    async def test_pdfs_get_the_mark_when_it_is_on(self):
        state = {"pdf_mark_enabled": False}

        async def opts():
            return {**options.current(SETTINGS), "pdf_mark_text": "Library copy", **state}

        async with self.core(source=PdfSource(), storage=CheckingStorage()) as core:
            core.scheduler.processors = Pipeline([PdfWatermark()], opts)
            await core.scheduler.submit(1, "A", links("off.pdf"))
            await core.idle()
            state["pdf_mark_enabled"] = True  # read again for the next file
            await core.scheduler.submit(1, "B", links("on.pdf", "video"))
            await core.idle()
            bodies = core.storage.bodies
            self.assertNotIn(b"/TbMark", bodies["http://x/off.pdf"])
            self.assertIn(b"/TbMark", bodies["http://x/on.pdf"])
            self.assertEqual(bodies["http://x/video"], b"http://x/video")

    @needs_pikepdf
    async def test_cancel_while_a_pdf_is_marked(self):
        """The thread that writes the PDF can't be stopped: the cancel waits
        for it, and only then is the job's folder removed."""
        async with self.core(source=PdfSource(), storage=CheckingStorage()) as core:
            core.scheduler.processors = Pipeline([PdfWatermark()], watermark_on(pdf_mark_style="tiled"))
            run = await core.scheduler.submit(1, "A", links("big.pdf"))
            job = next(iter(run.jobs.values()))
            await self.wait_for(lambda: job.progress.phase == "Watermarking", 60)
            self.assertIs(job.state, State.PROCESSING)
            work = core.scheduler._work_dir(job)
            self.assertTrue(await core.scheduler.cancel_job(job.id))
            self.assertFalse(work.exists(), "removed after the thread finished, not while it wrote")
            await core.idle()
            self.assertEqual(dict(run.counts), {Outcome.CANCELLED: 1})
            self.assertEqual(core.storage.bodies, {})
            self.assertEqual(core.scheduler._ready_count, 0)
            self.assertEqual(list(core.settings.work_dir.iterdir()), [])

    @needs_pikepdf
    async def test_a_broken_pdf_is_uploaded_as_it_came(self):

        class Broken(FakeSource):
            async def fetch(self, ctx):
                target = ctx.target("pdf")
                target.write_bytes(b"%PDF-1.7\n" + b"garbage " * 50)
                return Fetched(target)

        async with self.core(source=Broken(), storage=CheckingStorage()) as core:
            core.scheduler.processors = Pipeline([PdfWatermark()], watermark_on())
            with self.assertLogs("telebatch.postprocess", logging.ERROR) as logs:
                run = await core.scheduler.submit(1, "A", links("notes.pdf"))
                await core.idle()
            self.assertEqual(dict(run.counts), {Outcome.UPLOADED: 1})
            self.assertEqual(core.storage.bodies["http://x/notes.pdf"], b"%PDF-1.7\n" + b"garbage " * 50)
            self.assertIn("uploaded without it", "\n".join(logs.output))

    async def test_not_a_pdf_or_no_text_is_not_touched(self):
        async def opts():
            return {"pdf_mark_enabled": True, "pdf_mark_text": "Mark", "pdf_mark_style": "diagonal",
                    "pdf_mark_color": "gray", "pdf_mark_opacity": 20, "pdf_mark_size": 100}

        p = PdfWatermark()
        work = self.folder / "w"
        work.mkdir()
        (work / "a.pdf").write_bytes(b"<html>not found</html>")
        (work / "b.pdf").write_bytes(b"%PDF-1.7 ...")
        job = a_job()
        ctx = ProcessContext(job, Fetched(work / "a.pdf"), work, SETTINGS, await opts())
        self.assertFalse(await p.applies(ctx), "by content, not by name")
        ctx.fetched = Fetched(work / "b.pdf")
        self.assertEqual(await p.applies(ctx), pdfmark.available())
        ctx.options["pdf_mark_text"] = "  "
        self.assertFalse(await p.applies(ctx))
        ctx.options.update(pdf_mark_text="Mark", pdf_mark_enabled=False)
        self.assertFalse(await p.applies(ctx))
        ctx.options["pdf_mark_enabled"] = True
        ctx.fetched = Fetched(work / "b.pdf", kind="video")
        self.assertFalse(await p.applies(ctx))


def a_job():
    from telebatch.core.models import Job
    return Job(user_id=1, batch_id="b", batch_name="B", position=1, title="t", url="http://x/t", file_id="f",
               quality="720", lane=Lane.LIGHT)


class OptionsTest(CoreTest):
    """The watermark's values are live settings (config.TUNABLES); options.py
    only checks a card's worth of them together."""

    async def test_environment_then_changes_then_reset(self):
        async with self.core(pdf_mark_text="From env", pdf_mark_opacity=40) as core:
            live = core.live
            now = options.current(core.settings)
            self.assertEqual((now["pdf_mark_text"], now["pdf_mark_opacity"], now["pdf_mark_enabled"]), ("From env", 40, False))
            await options.apply(live, options.check(live, {"pdf_mark_opacity": "30%", "pdf_mark_enabled": "on",
                                                           "pdf_mark_text": ""}), by="test")
            now = options.current(core.settings)
            self.assertEqual((now["pdf_mark_text"], now["pdf_mark_opacity"], now["pdf_mark_enabled"]), ("", 30, True))
            self.assertEqual(await core.store.get("setting:pdf_mark_opacity"), 30, "the live settings' own rows")
            described = {o["key"]: o for o in options.describe(live)}
            self.assertEqual((described["pdf_mark_opacity"]["value"], described["pdf_mark_opacity"]["default"]), (30, 40))
            self.assertEqual((described["pdf_mark_opacity"]["group"], described["pdf_mark_text"]["hi"]),
                             ("PDF watermark", pdfmark.MAX_TEXT))
            self.assertTrue(described["pdf_mark_opacity"]["changed"])
            self.assertFalse(described["pdf_mark_size"]["changed"])
            await options.apply(live, options.check(live, {"pdf_mark_opacity": None}), by="test")
            self.assertEqual(options.current(core.settings)["pdf_mark_opacity"], 40)
            await options.reset_all(live, by="test")
            self.assertEqual(options.current(core.settings), options.current(core.env))
            await core.store.set("setting:pdf_mark_style", "sideways")  # junk from elsewhere
            with self.assertLogs("telebatch.settings", logging.WARNING):
                await live.reload()
            self.assertEqual(options.current(core.settings)["pdf_mark_style"], "diagonal")

    def test_values_are_checked(self):
        live = LiveSettings(live_specs(SETTINGS))
        for key, raw, why in (("pdf_mark_text", "हिंदी", "Latin"), ("pdf_mark_text", "x" * 81, "80"),
                              ("pdf_mark_opacity", 2, "3 to 100"), ("pdf_mark_opacity", "lots", "whole number"),
                              ("pdf_mark_opacity", True, "whole number"), ("pdf_mark_size", 201, "25 to 200"),
                              ("pdf_mark_style", "sideways", "choose one of"), ("pdf_mark_color", "pink", "choose one of"),
                              ("pdf_mark_enabled", "maybe", "on or off")):
            with self.assertRaisesRegex(ValueError, why):
                options.check(live, {key: raw})
        with self.assertRaises(KeyError):
            options.check(live, {"heavy_slots": 3})  # only the watermark's own
        self.assertEqual(options.check(live, {"pdf_mark_style": " Tiled ", "pdf_mark_size": 150.0,
                                              "pdf_mark_opacity": " 35 % ", "pdf_mark_text": "  Mine  "}),
                         {"pdf_mark_style": "tiled", "pdf_mark_size": 150, "pdf_mark_opacity": 35,
                          "pdf_mark_text": "Mine"})
        self.assertEqual(live.changed(), [], "checking stores nothing")

    def test_environment_is_checked_at_the_start(self):
        settings = Settings.from_env({"PDF_MARK_ENABLED": "yes", "PDF_MARK_TEXT": "  My Library  ",
                                      "PDF_MARK_STYLE": "Tiled", "PROCESS_SLOTS": "3"}, demo=True)
        self.assertEqual((settings.pdf_mark_enabled, settings.pdf_mark_text, settings.pdf_mark_style,
                          settings.process_slots), (True, "My Library", "tiled", 3))
        with self.assertRaises(ConfigError) as caught:
            Settings.from_env({"PDF_MARK_TEXT": "हिंदी", "PDF_MARK_COLOR": "pink", "PDF_MARK_OPACITY": "0",
                               "PDF_MARK_SIZE": "500", "PROCESS_SLOTS": "0"}, demo=True)
        problems = "\n".join(caught.exception.problems)
        for name in ("PDF_MARK_TEXT", "PDF_MARK_COLOR", "PDF_MARK_OPACITY", "PDF_MARK_SIZE", "PROCESS_SLOTS"):
            self.assertIn(name, problems)


class DiscoverTest(CoreTest):
    def test_plugin_processors_are_found_and_files_run_once(self):
        folder = self.folder / "plugins"
        folder.mkdir()
        counter = textwrap.dedent('''
            import builtins
            builtins.TELEBATCH_TEST_LOADS = getattr(builtins, "TELEBATCH_TEST_LOADS", []) + [__name__]
            from telebatch.postprocess import Processor
            ''')
        (folder / "both.py").write_text(counter + textwrap.dedent('''
            from telebatch.sources import Source

            class Shout(Processor):
                name = "shout"
                order = 10

                async def applies(self, ctx):
                    return True

                async def run(self, ctx):
                    return None

            class Half(Processor):  # abstract: not registered
                name = "half"

            class Moody(Processor):  # can't be made: logged, the others stay
                name = "moody"

                def __init__(self):
                    raise RuntimeError("no mood")

                async def applies(self, ctx):
                    return True

                async def run(self, ctx):
                    return None

            class Site(Source):
                name = "site"

                def score(self, url):
                    return 0

                async def fetch(self, ctx):
                    raise NotImplementedError
        '''), encoding="utf-8")
        # Defines a processor, then fails: the file did not load, so nothing of it is used.
        (folder / "broken.py").write_text(counter + textwrap.dedent('''
            class Early(Processor):
                name = "early"

                async def applies(self, ctx):
                    return True

                async def run(self, ctx):
                    return None

            raise RuntimeError("broken plugin")
        '''), encoding="utf-8")
        (folder / "_ignored.py").write_text("raise RuntimeError('never loaded')\n", encoding="utf-8")
        import builtins
        import sys
        try:
            with self.assertLogs("telebatch", logging.ERROR) as logs:
                sources = Registry.discover(folder)
                pipeline = Pipeline.discover(sources.plugin_modules)
            self.assertIn("site", [s.name for s in sources.sources])
            self.assertEqual([p.name for p in pipeline.processors], ["shout", "pdf-watermark"], "by order")
            self.assertEqual(sorted(builtins.TELEBATCH_TEST_LOADS), ["telebatch_plugin_both", "telebatch_plugin_broken"],
                             "every plugin file runs once, a broken one too")
            text = "\n".join(logs.output)
            self.assertIn("broken.py could not be loaded", text)
            self.assertIn("Moody could not be created", text)
            self.assertEqual([p.name for p in Pipeline.discover().processors], ["pdf-watermark"])
        finally:
            for name in ("telebatch_plugin_both", "telebatch_plugin_broken"):
                sys.modules.pop(name, None)
            if hasattr(builtins, "TELEBATCH_TEST_LOADS"):
                del builtins.TELEBATCH_TEST_LOADS


ROOT = Path(__file__).resolve().parent.parent
PREVIEW = ROOT / "telebatch" / "web" / "static" / "js" / "watermark.js"


def test_the_stage_is_named_for_the_card_and_the_dashboard():
    job = a_job()
    job.state = State.PROCESSING
    mark_processing(job, "Watermarking <fast>")
    assert (job.stage, job.progress.phase, job.progress.stage) == ("process", "Watermarking <fast>", "processing")
    assert stage_of(job) == "processing"
    line = views.job_line(job)
    assert "⚙️" in line and "Watermarking &lt;fast&gt;" in line and "<fast>" not in line
    job.progress.start("Converting")  # a plugin's own step, no stage named: still processing
    assert stage_of(job) == "processing"
    assert job.work_done() == (1.0, 0.0), "downloaded: processing moves no bytes"


def test_nothing_needs_pikepdf_until_a_pdf_is_marked():
    """config.py, the scheduler and the dashboard import pdfmark; pikepdf
    must stay optional (it is not installed on every server)."""
    code = ("import sys, builtins; real = builtins.__import__\n"
            "def no_pikepdf(name, *a, **k):\n"
            "    if name.startswith('pikepdf'): raise ImportError('no pikepdf here')\n"
            "    return real(name, *a, **k)\n"
            "builtins.__import__ = no_pikepdf\n"
            "import telebatch.app, telebatch.web.api\n"
            "from telebatch.postprocess import pdfmark, Skipped\n"
            "try:\n    pdfmark.watermark_pdf('x.pdf', 'text')\nexcept Skipped as e:\n    print(e)\n"
            "assert 'pikepdf' not in sys.modules\n")
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, cwd=ROOT)
    assert result.returncode == 0, result.stderr
    assert "not installed" in result.stdout


def test_the_preview_uses_the_same_font_table_and_styles():
    js = PREVIEW.read_text(encoding="utf-8")
    table = re.search(r"const WIDTHS = \[([\d,\s]+)\]", js).group(1)
    assert [int(n) for n in table.split(",")] == [pdfmark._WIDTHS[c] for c in range(32, 127)]
    assert re.search(r"const MAX_TILES = (\d+);", js).group(1) == str(pdfmark._MAX_TILES)
    names = re.search(r"const NAMES = \{([^}]*)\}", js).group(1)
    assert all(f"{style}:" in names for style in pdfmark.STYLES)


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_the_preview_puts_the_text_where_the_pdf_does(tmp_path):
    """The dashboard's layout() (JavaScript) against pdfmark._content, run
    on the same pages, texts and sizes."""
    js = PREVIEW.read_text(encoding="utf-8")
    pure = js[js.index("const WIDTHS"):js.index("/* pdfmark._draw")]  # no DOM in there
    cases = [[text, style, size / 100, w, h]
             for text in ("X", "@Test_Mark 2026", "100% © Ünïcödé €", "A long line of text, " * 3)
             for w, h in ((612, 792), (200, 800), (1600, 900), (60, 60), (960, 540))
             for style in pdfmark.STYLES for size in (25, 100, 200)]
    (tmp_path / "cases.json").write_text(json.dumps(cases), encoding="utf-8")
    (tmp_path / "run.mjs").write_text(pure + "\nimport fs from 'fs';\n"
                                      "const cases = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));\n"
                                      "process.stdout.write(JSON.stringify(cases.map(c => layout(...c))));\n",
                                      encoding="utf-8")
    result = subprocess.run(["node", str(tmp_path / "run.mjs"), str(tmp_path / "cases.json")],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    for (text, style, scale, w, h), got in zip(cases, json.loads(result.stdout), strict=True):
        raw = text.encode("cp1252")
        runs = re.findall(r"/F ([\d.]+) Tf ([-\d.]+) ([-\d.]+) [-\d.]+ [-\d.]+ ([-\d.]+) ([-\d.]+) Tm",
                          pdfmark._content(raw, style, scale, w, h))
        assert len(runs) == len(got), (style, w, h)
        unit = max(pdfmark.text_width(raw), 0.1)
        for (size, cos, _, tx, ty), (js_size, angle, x, y) in zip(runs, got, strict=True):
            half, drop = unit * js_size / 2, js_size * 0.35  # pdfmark._draw: from the middle to where the text starts
            expected = (js_size, math.cos(angle), x - half * math.cos(angle) + drop * math.sin(angle),
                        y - half * math.sin(angle) - drop * math.cos(angle))
            assert [float(size), float(cos), float(tx), float(ty)] == pytest.approx(expected, abs=0.006), (style, w, h, text)
