"""Downloads against a real HTTP server on this machine."""
import asyncio
import json
import shutil
import subprocess
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from aiohttp import web

from telebatch.config import live_specs
from telebatch.core.errors import Deferred, JobError, PermanentError, UnsupportedURL, is_permanent
from telebatch.core.live import LiveSettings, Runtime
from telebatch.core.models import Job, Lane, Outcome
from telebatch.core.scheduler import Scheduler
from telebatch.sources import FetchContext, Registry, ytdlp
from telebatch.sources.base import canonical_url
from telebatch.sources.direct import DirectSource
from telebatch.sources.ytdlp import YtDlpSource, format_selector, is_youtube, youtube_id
from telebatch.storage import media
from telebatch.storage.local import LocalStorage
from telebatch.utils import proc
from telebatch.utils.net import BlockedURL, check_host, check_url, make_session
from tests.helpers import SETTINGS, CoreTest, links

FFMPEG = shutil.which("ffmpeg")
BODY = bytes(range(256)) * 8000  # ~2 MB
YOUTUBE = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
# What yt-dlp prints when YouTube's player API refuses the server's IP.
REFUSED = proc.ProcResult(1, "[youtube] dQw4w9WgXcQ: Downloading player API JSON", (
    "WARNING: [youtube] dQw4w9WgXcQ: Unable to download API page: HTTP Error 403: Forbidden --password hunter22\n"
    "WARNING: Only images are available for download. use --list-formats to see them\n"
    "ERROR: [youtube] dQw4w9WgXcQ: Requested format is not available. Use --list-formats for a list of available formats"))
TRANSIENT = proc.ProcResult(1, "", "ERROR: unable to download video data: <urlopen error timed out>")


def works(ctx):
    (ctx.work_dir / "media.mp4").write_bytes(b"video")
    return proc.ProcResult(0, "", "")


def scripted(ctx, *results):
    """ctx.run answers with these, one per run (the last one repeats)."""
    calls = []

    async def run(argv, on_line=None):
        calls.append(list(argv))
        ctx.job.command = " ".join(argv)
        result = results[min(len(calls), len(results)) - 1]
        return result(ctx) if callable(result) else result
    ctx.run = run
    return calls


class SourceTest(CoreTest):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.hits: list[str] = []
        self.ranges: list[str] = []
        app = web.Application()
        app.router.add_get("/{name:.*}", self.serve)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0, shutdown_timeout=0.1)
        await site.start()
        self.base = f"http://127.0.0.1:{self.runner.addresses[0][1]}"
        self.http = make_session(allow_private=True)
        self.files = self.folder / "served"
        self.files.mkdir()

    async def asyncTearDown(self):
        await self.http.close()
        await self.runner.cleanup()

    async def serve(self, request: web.Request):
        name = request.match_info["name"]
        self.hits.append(name)
        self.ranges.append(request.headers.get("Range", ""))
        if (self.files / name).is_file():
            return web.FileResponse(self.files / name)
        if name == "gone.pdf":
            return web.Response(status=404)
        if name == "page":
            return web.Response(text="<html>hi</html>", content_type="text/html")
        if name == "named":
            return web.Response(body=b"x" * 10, content_type="application/octet-stream",
                                headers={"Content-Disposition": "attachment; filename*=UTF-8''r%C3%A9sum%C3%A9.epub"})
        if name == "hop":
            raise web.HTTPFound("/notes.pdf")
        if name == "loop":
            raise web.HTTPFound("/loop")
        if name == "evil":
            raise web.HTTPFound("http://169.254.169.254/latest/meta-data")
        if name == "empty.pdf":
            return web.Response(body=b"")
        if name == "broken.pdf":  # drops the connection, honours Range
            start = int(request.headers.get("Range", "bytes=0-").removeprefix("bytes=").rstrip("-"))
            stop = min(start + 600_000, len(BODY))
            response = web.StreamResponse(status=206 if start else 200, headers={"ETag": '"v1"'})
            response.content_length = len(BODY) - start
            await response.prepare(request)
            await response.write(BODY[start:stop])
            if stop < len(BODY):
                request.transport.close()
            return response
        return web.Response(body=BODY, content_type="application/pdf")

    def context(self, url: str, quality="720", **changes) -> FetchContext:
        work = self.folder / "work"
        work.mkdir(exist_ok=True)
        job = Job(1, "b", "B", 1, "Chapter 1: Intro / basics", url, "f", quality, Lane.LIGHT)
        return FetchContext(job, work, replace(SETTINGS, data_dir=self.folder, **changes), self.http)

    # ── direct ──────────────────────────────────────────────────────
    async def test_direct_download(self):
        ctx = self.context(f"{self.base}/notes.pdf?token=1")
        got = await DirectSource().fetch(ctx)
        self.assertEqual(got.path.read_bytes(), BODY)
        self.assertEqual((got.path.name, got.kind), ("Chapter 1 Intro basics.pdf", "document"))
        self.assertEqual((ctx.progress.percent, ctx.progress.stage), (100, "downloading"))

    async def test_broken_connection_is_resumed(self):
        got = await DirectSource().fetch(self.context(f"{self.base}/broken.pdf"))
        self.assertEqual(got.path.read_bytes(), BODY)
        self.assertEqual(len(self.hits), 4)
        self.assertRegex(self.ranges[1], r"^bytes=[1-9]\d+-$")

    async def test_redirects_names_and_errors(self):
        self.assertEqual((await DirectSource().fetch(self.context(f"{self.base}/hop"))).path.suffix, ".pdf")
        self.assertEqual((await DirectSource().fetch(self.context(f"{self.base}/named"))).path.suffix, ".epub")
        for path, text in (("gone.pdf", "404"), ("page", "web page"), ("loop", "redirects")):
            with self.assertRaisesRegex(PermanentError, text):
                await DirectSource().fetch(self.context(f"{self.base}/{path}"))
        with self.assertRaisesRegex(JobError, "empty"):
            await DirectSource().fetch(self.context(f"{self.base}/empty.pdf"))

    async def test_size_limit(self):
        with self.assertRaisesRegex(PermanentError, "limit of 1 MB"):
            await DirectSource().fetch(self.context(f"{self.base}/notes.pdf", max_file_mb=1))

    async def test_private_networks_are_refused(self):
        for url in ("http://127.0.0.1/x.pdf", "http://localhost/x.pdf", "http://10.0.0.5/x", "http://[::1]/x",
                    "http://169.254.169.254/", "http://0.0.0.0/", "http://[::ffff:127.0.0.1]/", "ftp://a/b",
                    "file:///etc/passwd", "http://", "http://db.internal/x"):
            with self.assertRaises(BlockedURL, msg=url):
                check_url(url)
        check_url("https://example.com/x")
        with self.assertRaises(PermanentError):
            await DirectSource().fetch(self.context(f"{self.base}/notes.pdf", allow_private_urls=False))
        with self.assertRaises(BlockedURL):
            await check_host("http://localhost.localdomain.localhost/x")

    async def test_names_that_resolve_to_private_addresses_are_refused(self):
        from telebatch.utils import net
        session = make_session(allow_private=False)
        resolver = session.connector._resolver

        async def fake(host, port=0, family=0):
            return [{"hostname": host, "host": "127.0.0.1", "port": port, "family": 2, "proto": 0, "flags": 0}]
        resolver._inner.resolve = fake
        self.assertIsInstance(resolver, net.GuardedResolver)
        ctx = self.context("http://rebind.example.com/a.pdf", allow_private_urls=False)
        ctx.http = session
        try:
            with self.assertRaisesRegex(PermanentError, "private"):
                await DirectSource().fetch(ctx)
        finally:
            await session.close()

    # ── yt-dlp ──────────────────────────────────────────────────────
    def video(self, name="clip.mp4", seconds=2, size="640x360") -> Path:
        target = self.files / name
        subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                        f"testsrc2=size={size}:rate=10", "-t", str(seconds), "-c:v", "libx264", "-preset", "ultrafast",
                        "-g", "10", "-pix_fmt", "yuv420p", "-y", str(target)], check=True)
        return target

    @unittest.skipUnless(FFMPEG, "needs ffmpeg")
    async def test_ytdlp_hls(self):
        source = self.video()
        subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-i", str(source), "-c", "copy", "-hls_time", "1",
                        "-hls_list_size", "0", str(self.files / "live.m3u8")], check=True)
        ctx = self.context(f"{self.base}/live.m3u8")
        got = await YtDlpSource().fetch(ctx)
        self.assertEqual((got.kind, got.path.suffix), ("video", ".mp4"))
        info = await media.probe(got.path)
        self.assertEqual((info.duration, info.width, info.height), (2, 640, 360))
        self.assertIn("yt_dlp", ctx.job.command)
        self.assertEqual(Registry.discover().best(ctx.url).name, "yt-dlp")

    async def test_ytdlp_follows_live_settings(self):
        ctx = self.context("https://example.com/video.m3u8", max_file_mb=0)
        argv = YtDlpSource().command(ctx)
        self.assertEqual(argv[argv.index("--concurrent-fragments") + 1], "8")
        self.assertNotIn("--max-filesize", argv)
        live, stored = LiveSettings(live_specs(ctx.settings)), {}

        async def save(key, value):
            stored[key] = value
        live.attach_store(lambda: stored, save, stored.pop)
        await live.set("fragment_connections", 3)
        await live.set("max_file_mb", 500)
        argv = YtDlpSource().command(replace(ctx, settings=Runtime(ctx.settings, live)))
        self.assertEqual(argv[argv.index("--concurrent-fragments") + 1], "3")
        self.assertEqual(argv[argv.index("--max-filesize") + 1], "500M")

    async def test_ytdlp_progress_counts_picture_and_sound(self):
        ctx, source = self.context("https://x/v"), YtDlpSource()
        streams = {"before": 0, "total": 0}
        p = ctx.progress

        def feed(line="", **info):
            source._on_line(ctx, line or "tbprogress:" + json.dumps(info), streams=streams)
        p.start("Starting", stage="preparing")
        feed("[download] Destination: media.f137.mp4")
        feed(downloaded_bytes=450, total_bytes=900, speed=100.0, eta=5)
        self.assertEqual((p.done, p.total, p.percent, p.speed, p.stage), (450, 900, 50, 100, "downloading"))
        feed(downloaded_bytes=900, total_bytes=900, speed=100.0, eta=0)
        feed("[download] Destination: media.f140.m4a")  # the sound: counted on from the picture
        feed(downloaded_bytes=0, total_bytes_estimate=100, speed=None)
        self.assertEqual((p.done, p.total), (900, 1000))
        self.assertGreaterEqual(p.percent, 90, "never below the picture's share")
        feed(downloaded_bytes=50, total_bytes=100, speed=80.0, eta=1)
        self.assertEqual((p.done, p.total, p.percent, p.speed), (950, 1000, 95, 80))
        feed('[Merger] Merging formats into "media.mp4"')
        self.assertEqual((p.phase, p.stage, p.speed, p.eta, p.done, p.percent), ("Merging", "processing", 0, 0, 950, 95))
        feed("[FixupM3u8] Fixing MPEG-TS in MP4 container")
        self.assertEqual((p.phase, p.speed), ("Processing", 0))
        # pieces without a size: the size is estimated from the pieces so far
        streams = {"before": 0, "total": 0}
        feed(downloaded_bytes=0, fragment_index=0, fragment_count=10)
        self.assertEqual((p.percent, p.total), (0, 0))
        feed(downloaded_bytes=300, fragment_index=3, fragment_count=10)
        self.assertEqual((p.done, p.total, round(p.percent)), (300, 1000, 30))
        command = source.command(ctx)
        self.assertIn("download:tbprogress:%(progress)j", command)

    async def test_stages_of_the_local_storage(self):
        ctx = self.context(f"{self.base}/notes.pdf")
        got = await DirectSource().fetch(ctx)
        parts = await LocalStorage(self.folder / "stored").upload(ctx.job, got, ctx.work_dir)
        p = ctx.progress
        self.assertEqual((len(parts), p.stage, p.part, p.parts, p.percent), (1, "uploading", 1, 1, 100))

    async def test_ytdlp_errors_are_readable(self):
        with self.assertRaises(JobError) as caught:
            await YtDlpSource().fetch(self.context(f"{self.base}/gone.pdf"))
        self.assertIn("404", caught.exception.reason)
        with self.assertRaises(UnsupportedURL):
            await YtDlpSource().fetch(self.context(f"{self.base}/page"))

    # ── YouTube refusing the server, rejected cookies ──────────────────
    def client_args(self, argv):
        if "--extractor-args" not in argv:
            return ""
        at = argv.index("--extractor-args")
        self.assertLess(at, argv.index("--"), "options go before the link separator")
        return argv[at + 1]

    async def test_refused_then_fallback_clients_work(self):
        ctx = self.context(YOUTUBE)
        calls = scripted(ctx, REFUSED, works)
        with self.assertLogs("telebatch.sources.ytdlp", "WARNING") as logged:
            got = await YtDlpSource().fetch(ctx)
        self.assertEqual(got.path.read_bytes(), b"video")
        self.assertEqual([self.client_args(c) for c in calls], ["", "youtube:player_client=tv_samsung,web_embedded"])
        self.assertEqual(calls[1][-2:], ["--", YOUTUBE])
        self.assertTrue(ctx.job.hints["yt_fallback"])
        self.assertIn("once more with tv_samsung,web_embedded", logged.output[0])

    async def test_refused_twice_goes_back_to_the_queue(self):
        ctx = self.context(YOUTUBE)
        ctx.cookies_file = self.folder / "c.txt"
        calls = scripted(ctx, REFUSED)
        with self.assertLogs("telebatch.sources.ytdlp", "WARNING"):
            with self.assertRaises(Deferred) as caught:
                await YtDlpSource().fetch(ctx)
        d = caught.exception
        self.assertEqual((d.key, d.site, len(calls)), ("youtube", "YouTube", 2))
        self.assertIn("even with the cookies", d.reason)
        self.assertLessEqual(len(d.detail), 600)
        self.assertNotIn("hunter22", d.detail)
        self.assertIn("API page", d.detail)
        # Its next try (after the wait) starts with the fallback clients: one run.
        calls = scripted(ctx, REFUSED)
        with self.assertLogs("telebatch.sources.ytdlp", "WARNING"), self.assertRaises(Deferred):
            await YtDlpSource().fetch(ctx)
        self.assertEqual([self.client_args(c) for c in calls], ["youtube:player_client=tv_samsung,web_embedded"])

    async def test_refused_without_waiting_fails_clearly(self):
        ctx = self.context(YOUTUBE, block_wait_minutes=0, youtube_fallback_clients="")
        calls = scripted(ctx, REFUSED)
        with self.assertRaises(PermanentError) as caught:
            await YtDlpSource().fetch(ctx)
        self.assertEqual((caught.exception.reason, len(calls)), (ytdlp.REFUSED_REASON, 1), "no fallback clients: no second run")

    async def test_the_second_try_reads_live_clients_and_keeps_the_headers(self):
        ctx = self.context(YOUTUBE)
        live, stored = LiveSettings(live_specs(ctx.settings)), {}

        async def save(key, value):
            stored[key] = value
        live.attach_store(lambda: stored, save, stored.pop)
        await live.set("youtube_fallback_clients", "mweb")
        headers = SimpleNamespace(headers_for=lambda user_id, url: {"Authorization": "Bearer t-0123456789"})
        ctx = replace(ctx, settings=Runtime(ctx.settings, live), variables=headers)
        calls = scripted(ctx, REFUSED, works)
        with self.assertLogs("telebatch.sources.ytdlp", "WARNING"):
            await YtDlpSource().fetch(ctx)
        self.assertEqual([self.client_args(c) for c in calls], ["", "youtube:player_client=mweb"])
        conf = str((ctx.work_dir / ".vars.conf").resolve())
        for argv in calls:  # the variables' headers go with both runs, never on the command line
            self.assertEqual(argv[argv.index("--config-locations") + 1], conf)
            self.assertNotIn("t-0123456789", " ".join(argv))

    async def test_refused_without_fallback_clients_waits_at_once(self):
        ctx = self.context(YOUTUBE, youtube_fallback_clients="")
        calls = scripted(ctx, REFUSED)
        with self.assertLogs("telebatch.sources.ytdlp", "WARNING"), self.assertRaises(Deferred) as caught:
            await YtDlpSource().fetch(ctx)
        self.assertEqual((len(calls), self.client_args(calls[0])), (1, ""))
        self.assertNotIn("cookies", caught.exception.reason, "none were sent")
        self.assertNotIn("yt_fallback", ctx.job.hints)

    async def test_the_fallback_run_may_fail_otherwise(self):
        ctx = self.context(YOUTUBE)
        calls = scripted(ctx, REFUSED, proc.ProcResult(1, "", "ERROR: [youtube] x: Sign in to confirm you're not a bot"))
        with self.assertLogs("telebatch.sources.ytdlp", "WARNING"), self.assertRaises(PermanentError) as caught:
            await YtDlpSource().fetch(ctx)
        self.assertEqual((caught.exception.reason, len(calls)), (ytdlp.SIGN_IN_REASON, 2))

    async def test_a_transient_retry_keeps_the_fallback(self):
        ctx = self.context(YOUTUBE)
        scripted(ctx, REFUSED, TRANSIENT)
        with self.assertLogs("telebatch.sources.ytdlp", "WARNING"), self.assertRaises(JobError) as caught:
            await YtDlpSource().fetch(ctx)
        self.assertFalse(is_permanent(caught.exception), "the scheduler retries it")
        calls = scripted(ctx, works)
        await YtDlpSource().fetch(ctx)
        self.assertEqual(self.client_args(calls[0]), "youtube:player_client=tv_samsung,web_embedded")

    async def test_nothing_else_changed(self):
        cases = (
            (YOUTUBE, "ERROR: [youtube] x: Sign in to confirm you're not a bot. Use --cookies", "YouTube wants a sign-in"),
            (YOUTUBE, "ERROR: unable to download video data: HTTP Error 403: Forbidden", "the server refused access (403)"),
            ("https://vimeo.com/1", REFUSED.err, "the server refused access (403)"),
        )
        for url, err, reason in cases:
            ctx = self.context(url)
            calls = scripted(ctx, proc.ProcResult(1, "", err))
            with self.assertRaises(JobError) as caught:
                await YtDlpSource().fetch(ctx)
            self.assertIn(reason, caught.exception.reason, err)
            self.assertTrue(is_permanent(caught.exception), err)
            self.assertEqual((len(calls), self.client_args(calls[0])), (1, ""), "no second run, no other clients")

    async def test_rejected_cookies_are_reported_as_such(self):
        for err in ("WARNING: [youtube] The provided YouTube account cookies are no longer valid. They have likely "
                    "been rotated in the browser as a security measure\nERROR: [youtube] x: Sign in to confirm "
                    "you're not a bot", REFUSED.err + "\nWARNING: cookies are no longer valid"):
            ctx = self.context(YOUTUBE)
            told = []
            ctx.cookies_rejected = lambda: told.append(1)
            # The warning is early in stdout; the error tail alone would miss it.
            calls = scripted(ctx, proc.ProcResult(1, err.split("\n")[0], err.split("\n", 1)[1]))
            with self.assertRaises(PermanentError) as caught:
                await YtDlpSource().fetch(ctx)
            self.assertEqual((caught.exception.reason, told, len(calls)), (ytdlp.REJECTED_REASON, [1], 1))

    def test_hold_keys(self):
        source = YtDlpSource()
        for url in (YOUTUBE, "https://youtu.be/dQw4w9WgXcQ", "https://m.youtube.com/@channel",
                    "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ"):
            self.assertEqual(source.hold_key(url), "youtube", url)
            self.assertTrue(is_youtube(url))
        for url in ("https://notyoutube.com/watch?v=dQw4w9WgXcQ", "https://vimeo.com/1", "http://[bad"):
            self.assertEqual(source.hold_key(url), "", url)
        registry = Registry.discover()
        self.assertEqual((registry.hold_key(YOUTUBE), registry.hold_key("https://x/a.pdf")), ("youtube", ""))
        self.assertNotIn("--extractor-args", source.command(self.context("https://vimeo.com/1")))

    async def test_ytdlp_is_killed_on_cancel(self):
        ctx = self.context(f"{self.base}/slow")
        task = asyncio.create_task(ctx.run([shutil.which("python") or "python", "-c", "import time; time.sleep(60)"]))
        await asyncio.sleep(0.5)
        task.cancel()
        async with asyncio.timeout(5):
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_stall_and_timeout(self):
        python = shutil.which("python") or "python"
        result = await proc.run([python, "-c", "import time; print('x', flush=True); time.sleep(60)"], stall=1.5, timeout=30)
        self.assertEqual((result.timed_out, result.out), ("stall", "x"))
        result = await proc.run([python, "-u", "-c", "import time\nwhile 1: print(1); time.sleep(.2)"], timeout=2, stall=20)
        self.assertEqual(result.timed_out, "total")
        result = await proc.run([python, "-c", "print('\\n'.join(map(str, range(5000))))"], tail_lines=3)
        self.assertEqual(result.out, "4997\n4998\n4999")

    def test_links(self):
        for url in ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=3", "https://youtu.be/dQw4w9WgXcQ?si=x",
                    "https://youtube.com/shorts/dQw4w9WgXcQ", "https://m.youtube.com/live/dQw4w9WgXcQ"):
            self.assertEqual(youtube_id(url), "dQw4w9WgXcQ", url)
        self.assertEqual(youtube_id("https://notyoutube.com/watch?v=dQw4w9WgXcQ"), "")
        self.assertEqual(canonical_url("HTTPS://CDN.x/a.mp4?b=2&a=1&Expires=9&X-Amz-Signature=z#t=1"),
                         canonical_url("https://cdn.x/a.mp4?a=1&b=2&token=q"))
        self.assertNotEqual(canonical_url("https://x/a?id=1"), canonical_url("https://x/a?id=2"))
        self.assertIn("height<=720", format_selector("720"))
        self.assertEqual(format_selector("audio"), "ba/b")
        command = YtDlpSource().command(self.context("https://x/--exec=evil"))
        self.assertEqual(command[-2:], ["--", "https://x/--exec=evil"])

    async def test_registry_falls_back_and_survives_bad_plugins(self):
        plugins = self.folder / "plugins"
        plugins.mkdir()
        (plugins / "broken.py").write_text("raise RuntimeError('no')")
        (plugins / "mine.py").write_text(
            "from telebatch.sources import Source\n"
            "class Mine(Source):\n    name = 'mine'\n"
            "    def score(self, url): return 99 if 'mine' in url else 0\n"
            "    async def fetch(self, ctx): ...\n")
        with self.assertLogs("telebatch.sources", "ERROR"):
            registry = Registry.discover(plugins)
        self.assertEqual(registry.best("https://mine/x").name, "mine")
        self.assertEqual([s.name for s in registry.candidates("https://x/page")], ["yt-dlp", "direct"])
        self.assertEqual(registry.best("https://x/a.pdf").name, "direct")

    # ── the whole way: real sources, real scheduler, a folder as storage ─
    @unittest.skipUnless(FFMPEG, "needs ffmpeg")
    async def test_end_to_end(self):
        self.video("lecture.mp4")
        async with self.core() as core:
            storage = LocalStorage(self.folder / "stored")
            scheduler = Scheduler(core.settings, core.store, Registry.discover(), storage, self.http)
            await scheduler.start()
            items = [replace(i, url=i.url.replace("http://x", self.base))
                     for i in links("notes.pdf", "lecture.mp4", "gone.pdf", "named")]
            run = await scheduler.submit(5, "Mixed", items)
            await self.wait_for(lambda: not scheduler.runs, 60)
            await scheduler.stop()
            self.assertEqual(dict(run.counts), {Outcome.UPLOADED: 3, Outcome.FAILED: 1})
            rows, _ = await core.store.items_page(run.batch_id)
            self.assertEqual([r["kind"] for r in rows], ["document", "video", "document"])
            self.assertEqual(len([p for p in (self.folder / "stored").rglob("*") if p.is_file()]), 3)

    # ── media helpers ───────────────────────────────────────────────
    @unittest.skipUnless(FFMPEG, "needs ffmpeg")
    async def test_thumbnail_and_splitting(self):
        clip = self.video("long.mp4", seconds=12, size="1280x720")
        thumb = await media.thumbnail(clip, 12, self.folder / "t.jpg")
        info = await media.probe(thumb)
        self.assertEqual((info.width, info.height), (320, 180))
        out = self.folder / "parts"
        out.mkdir()
        parts = await media.split_video(clip, clip.stat().st_size // 3, out)
        lengths = [(await media.probe(p)).duration for p in parts]
        self.assertTrue(len(parts) >= 3 and 11 <= sum(lengths) <= 14, lengths)
        pieces = await media.split_bytes(clip, 100_000, out)
        self.assertEqual(b"".join(p.read_bytes() for p in pieces), clip.read_bytes())
        self.assertTrue(all(p.stat().st_size <= 100_000 for p in pieces))
        (self.folder / "x.mp4").write_bytes(b"not a video")
        self.assertEqual((await media.probe(self.folder / "x.mp4")).duration, 0)
