"""Missing HLS pieces left out of a playlist copy, and clearer failure reasons.

The download tests make an AES-128 stream with no IV in the playlist (each
piece's sequence number is its IV) and separate sound, serve it from this
machine with pieces taken away, and check that every remaining picture comes
out exactly as it went in.
"""
import asyncio
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web

from telebatch.bot import views
from telebatch.config import ConfigError, Settings, live_specs
from telebatch.core.errors import JobError, PermanentError, is_permanent
from telebatch.core.live import LiveSettings, Runtime
from telebatch.core.models import Item, Job, Lane, Outcome, Run
from telebatch.sources import FetchContext
from telebatch.sources.base import OUT_OF_MEMORY, killed_by_system
from telebatch.sources.ytdlp import _PIECE_GONE, MISSING, YtDlpSource
from telebatch.storage.local import LocalStorage
from telebatch.storage.telegram import TelegramStorage
from telebatch.utils import hlsgaps
from telebatch.utils.net import check_url, make_session
from telebatch.utils.proc import ProcResult
from tests.helpers import SETTINGS, CoreTest, FakeSource, links

FFMPEG = shutil.which("ffmpeg")
PYTHON = sys.executable
KEY = bytes.fromhex("00112233445566778899aabbccddeeff")
FPS, PIECE = 10, 2          # 20 pictures per piece
SECONDS = 40                # 20 pieces of picture, about 20 of sound
FIRST = 3                   # the first piece's sequence number


def no_check(url: str) -> None:
    pass


def only_this_machine(url: str) -> None:
    """The test server is on 127.0.0.1; anything else private is refused."""
    if urlsplit(url).hostname != "127.0.0.1":
        check_url(url)


# ── playlists, without any network ─────────────────────────────────
MASTER = ('#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="hi",NAME="en",LANGUAGE="en",URI="a/hi.m3u8"\n'
          '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="lo",NAME="en",URI="a/lo.m3u8"\n'
          '#EXT-X-STREAM-INF:BANDWIDTH=300000,RESOLUTION=640x360,AUDIO="lo"\nlow/i.m3u8\n'
          '#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=1280x720,AUDIO="hi"\nhigh/i.m3u8\n'
          '#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1920x1080,AUDIO="hi"\nfull/i.m3u8\n')
MEDIA = ('#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-MEDIA-SEQUENCE:7\n#EXT-X-KEY:METHOD=AES-128,URI="k.bin"\n'
         + "".join(f"#EXTINF:2.0,\n#EXT-X-PROGRAM-DATE-TIME:2026-01-01T00:00:{n:02d}Z\ns{n}.ts\n" for n in range(5))
         + "#EXT-X-ENDLIST\n")


class PlaylistTest(unittest.TestCase):
    def test_pick_follows_the_quality(self):
        base = "https://cdn.example.com/x/master.m3u8"
        for quality, want in (("720", "high"), ("1080", "full"), ("best", "full"), ("480", "low"),
                              ("240", "low"), ("audio", "full")):
            url, audio, inf = hlsgaps.pick(MASTER, base, quality)
            self.assertEqual(url, f"https://cdn.example.com/x/{want}/i.m3u8", quality)
        url, audio, inf = hlsgaps.pick(MASTER, base, "720")
        self.assertEqual([a["URI"] for a in audio], ["https://cdn.example.com/x/a/hi.m3u8"])
        self.assertEqual((audio[0]["NAME"], audio[0]["LANGUAGE"]), ("en", "en"))
        self.assertIn("1280x720", inf)
        # No resolutions at all: the highest bandwidth.
        bare = re.sub(r"RESOLUTION=\d+x\d+,", "", MASTER)
        self.assertEqual(hlsgaps.pick(bare, base, "360")[0], "https://cdn.example.com/x/full/i.m3u8")
        with self.assertRaises(hlsgaps.NotHLS):
            hlsgaps.pick("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\n", base, "720")

    def test_pieces_are_left_out_with_their_tags(self):
        out = hlsgaps.without(MEDIA, "https://cdn.example.com/x/high/i.m3u8", {1, 3}, no_check)
        lines = out.splitlines()
        self.assertNotIn("s1.ts", out)
        self.assertNotIn("s3.ts", out)
        self.assertEqual(out.count("#EXTINF"), 3)
        self.assertIn("https://cdn.example.com/x/high/s0.ts", lines)
        self.assertIn('#EXT-X-KEY:METHOD=AES-128,URI="https://cdn.example.com/x/high/k.bin"', lines)
        self.assertNotIn("00:00:01Z", out)   # a piece's own tags go with it
        self.assertIn("00:00:02Z", out)
        # Before the first gap the sequence number is still the IV; after it each piece says its own.
        self.assertTrue(lines[lines.index("https://cdn.example.com/x/high/s2.ts") - 3].endswith(f"IV=0x{7 + 2:032x}"))
        self.assertTrue(lines[lines.index("https://cdn.example.com/x/high/s4.ts") - 3].endswith(f"IV=0x{7 + 4:032x}"))
        self.assertEqual(out.count("IV=0x"), 2)
        self.assertEqual(lines[-1], "#EXT-X-ENDLIST")
        self.assertIn("#EXT-X-MEDIA-SEQUENCE:7", lines)

    def test_ivs_only_where_the_sequence_number_was_the_iv(self):
        explicit = hlsgaps.without(MEDIA.replace('"k.bin"', '"k.bin",IV=0x5'), "https://c.example/i.m3u8", {1}, no_check)
        self.assertEqual(explicit.count("IV="), 1)  # the original one, untouched
        self.assertIn(",IV=0x5", explicit)
        plain = MEDIA.replace('#EXT-X-KEY:METHOD=AES-128,URI="k.bin"\n', "")
        self.assertNotIn("IV=", hlsgaps.without(plain, "https://c.example/i.m3u8", {1}, no_check))
        none = MEDIA.replace('METHOD=AES-128,URI="k.bin"', "METHOD=NONE")
        self.assertNotIn("IV=", hlsgaps.without(none, "https://c.example/i.m3u8", {1}, no_check))
        # Nothing gone: every piece keeps its implicit IV.
        self.assertNotIn("IV=", hlsgaps.without(MEDIA, "https://c.example/i.m3u8", set(), no_check))

    def test_unsafe_or_uncuttable_playlists_are_refused(self):
        base = "https://cdn.example.com/x/i.m3u8"
        guard = check_url
        cases = {
            "file piece": MEDIA.replace("s2.ts", "file:///etc/passwd"),
            "metadata key": MEDIA.replace('"k.bin"', '"http://169.254.169.254/latest/k"'),
            "data key": MEDIA.replace('"k.bin"', '"data:text/plain;base64,AAAA"'),
            "second key URI": MEDIA.replace('URI="k.bin"', 'URI="k.bin",URI="file:///etc/shadow"'),
            "local map": MEDIA.replace("#EXT-X-KEY", '#EXT-X-MAP:URI="http://localhost/init.mp4"\n#EXT-X-KEY'),
            "private piece": MEDIA.replace("s4.ts", "http://10.0.0.5/s4.ts"),
        }
        for name, text in cases.items():
            with self.assertRaises(hlsgaps.Unsafe, msg=name):
                hlsgaps.without(text, base, {1}, guard)
        with self.assertRaises(hlsgaps.RepairError):
            hlsgaps.without(MEDIA.replace("#EXTINF:2.0,\n#EXT-X-PROGRAM", "#EXTINF:2.0,\n#EXT-X-BYTERANGE:100\n#EXT-X-PROGRAM", 1),
                            base, {1}, guard)
        with self.assertRaises(hlsgaps.RepairError):
            hlsgaps.without(MEDIA.replace('METHOD=AES-128,URI="k.bin"', "METHOD=AES-128"), base, {1}, guard)
        with self.assertRaises(hlsgaps.NotHLS):
            hlsgaps.without("<html></html>", base, {1}, guard)
        # Byte ranges with offsets can be cut; tags naming other addresses are dropped.
        ranged = MEDIA.replace("#EXT-X-PROGRAM", "#EXT-X-BYTERANGE:100@0\n#EXT-X-PROGRAM")
        self.assertEqual(hlsgaps.without(ranged, base, {1}, guard).count("#EXT-X-BYTERANGE"), 4)
        hinted = MEDIA.replace("#EXT-X-ENDLIST", '#EXT-X-PRELOAD-HINT:TYPE=PART,URI="file:///etc/passwd"\n'
                               '#EXT-X-PART:DURATION=1,URI=file:///etc/hosts\n#EXT-X-ENDLIST')
        out = hlsgaps.without(hinted, base, {1}, guard)
        self.assertNotIn("file:", out)
        self.assertIn("#EXT-X-ENDLIST", out)
        # Every address of a key line is checked, whichever the tool would use.
        with self.assertRaises(hlsgaps.Unsafe):
            hlsgaps.without(MEDIA.replace('URI="k.bin"', 'URI="file:///x",URI="k.bin"'), base, {1}, guard)
        # A key line is rebuilt from what was understood: stray text doesn't reach the tool.
        stray = hlsgaps.without(MEDIA.replace('URI="k.bin"', 'URI="k.bin",KEYFORMAT="identity"'), base, {1}, guard)
        self.assertIn('#EXT-X-KEY:METHOD=AES-128,URI="https://cdn.example.com/x/k.bin",KEYFORMAT="identity"', stray)

    def test_note_and_limit(self):
        video = hlsgaps.Track("video", "u", "", total=20, gone=[4, 11], seconds=4.0)
        sound = hlsgaps.Track("audio0", "u", "", total=21, gone=[2], seconds=2.0)
        plan = hlsgaps.Plan([video, sound])
        self.assertEqual(hlsgaps.note(plan), "Left out 3 pieces the server no longer has "
                                             "(picture: 5, 12; sound: 3), about 6 s. The video jumps there.")
        alone = hlsgaps.Plan([hlsgaps.Track("video", "u", "", total=30, gone=[0], seconds=2.0)])
        self.assertEqual(hlsgaps.note(alone), "Left out 1 piece the server no longer has (1), about 2 s. "
                                              "The video jumps there.")
        many = hlsgaps.Plan([hlsgaps.Track("video", "u", "", total=100, gone=list(range(15)))])
        self.assertIn("(1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12 …).", hlsgaps.note(many))
        self.assertEqual(hlsgaps.note(hlsgaps.Plan([hlsgaps.Track("video", "u", "", total=5)])), "")
        self.assertIsNone(plan.too_many(20))                       # 10 % and 5 %
        self.assertIs(plan.too_many(5), video)                     # 10 % > 5 %
        self.assertIs(many.too_many(10), many.tracks[0])           # 15 of 100
        self.assertIsNone(many.too_many(15))
        gone = hlsgaps.Plan([hlsgaps.Track("video", "u", "", total=2, gone=[0, 1])])
        self.assertIs(gone.too_many(100), gone.tracks[0])          # nothing left is never "repaired"


# ── failure reasons ─────────────────────────────────────────────────
class ReasonTest(unittest.TestCase):
    def context(self) -> FetchContext:
        job = Job(1, "b", "B", 1, "T", "https://cdn.example.com/a.m3u8", "f", "720", Lane.HEAVY)
        return FetchContext(job, Path("."), SETTINGS, None)

    def test_missing_piece_lines(self):
        for line in ("[download] Got error: HTTP Error 404: Not Found. Retrying fragment 5 (1/8)...",
                     "[download] Got error: HTTP Error 410: Gone. Retrying fragment 12 (3/8)...",
                     "[download] Got error: HTTP Error 404: File not found. Giving up after 8 retries"):
            self.assertTrue(_PIECE_GONE.search(line), line)
        for line in ("[download] Got error: HTTP Error 403: Forbidden. Retrying fragment 5 (1/8)...",
                     "[download] Got error: HTTP Error 503: Service Unavailable. Retrying fragment 5 (1/8)...",
                     "ERROR: [generic] Unable to download webpage: HTTP Error 404: Not Found",
                     "ERROR: write to closed file"):
            self.assertFalse(_PIECE_GONE.search(line), line)

    def test_reasons_people_read(self):
        source, ctx = YtDlpSource(), self.context()
        piece = ("ERROR: [download] Got error: HTTP Error 404: File not found. Giving up after 8 retries\n"
                 "ERROR: fragment 5 not found, unable to continue")
        error = source._error(piece, ctx)
        self.assertIsInstance(error, PermanentError)
        self.assertEqual(error.reason, MISSING)
        self.assertNotIn("does not exist", error.reason)
        page = source._error("ERROR: [generic] Unable to download webpage: HTTP Error 404: Not Found", ctx)
        self.assertEqual(page.reason, "the video does not exist (404)")
        self.assertTrue(is_permanent(page))
        drm = source._error("ERROR: [x] abc: This video is DRM protected", ctx)
        self.assertEqual(drm.reason, "the video is DRM-protected, which is not supported")
        path = source._error("ERROR: unable to open https://cdn.example.com/drm/lecture.mp4: timed out", ctx)
        self.assertNotIn("DRM", path.reason)
        self.assertEqual(source._error("ERROR: This video is not available", ctx).reason, "the video is unavailable")
        self.assertEqual(source._error("[in#0] Invalid data found when processing input", ctx).reason,
                         "the stream data is invalid or encrypted")

    def test_permanent_strings(self):
        for text in ("This video is not available", "Invalid data found when processing input",
                     "aria2c exited with code 3", "aria2c exited with code 24", "errorCode=3 Resource not found",
                     "not successful. status=403", "not successful. status=410", "Server returned 404 Not Found",
                     "Server returned 403 Forbidden", "This video is DRM protected", "blocked on copyright grounds",
                     "a copyright claim by X"):
            self.assertTrue(is_permanent(JobError("x", text)), text)
        for text in ("https://cdn.example.com/drm/a.mp4 HTTP Error 503",
                     "/data/work/copyright-notice/x.ts: Connection reset",
                     "aria2c exited with code 30", "Server returned 5XX Server Error reply",
                     "fragment 5 not found, unable to continue"):  # after a 503 too: worth another try
            self.assertFalse(is_permanent(JobError("x", text)), text)
        self.assertTrue(is_permanent(PermanentError(MISSING)))

    def test_out_of_memory(self):
        self.assertTrue(killed_by_system(-9, "", "linux"))
        self.assertTrue(killed_by_system(137, "", "linux"))
        self.assertFalse(killed_by_system(-9, "total", "linux"))   # our own timeout
        self.assertFalse(killed_by_system(-9, "", "win32"))
        self.assertFalse(killed_by_system(1, "", "linux"))
        self.assertIn("HEAVY_SLOTS", OUT_OF_MEMORY)

    def test_commands(self):
        source, ctx = YtDlpSource(), self.context()
        first = source.command(ctx)
        self.assertNotIn("--enable-file-urls", first)
        self.assertEqual(first[-2:], ["--", ctx.url])
        self.assertIn("fragment:exp=1:20", first)
        self.assertEqual(first[first.index("-P") + 1], str(Path(".").resolve()))
        again = source.command(ctx, url="file:///tmp/work/gapfree/master.m3u8", folder=Path("gapfree"), local=True)
        self.assertIn("--enable-file-urls", again)
        self.assertEqual(again[again.index("-P") + 1], str(Path("gapfree").resolve()))
        self.assertEqual(again[-2:], ["--", "file:///tmp/work/gapfree/master.m3u8"])


class RunTest(CoreTest):
    def context(self, **changes) -> FetchContext:
        job = Job(1, "b", "B", 1, "T", "https://x/a", "f", "720", Lane.HEAVY)
        return FetchContext(job, self.folder, replace(SETTINGS, **changes), None)

    async def test_a_shorter_limit_for_one_run(self):
        ctx = self.context(job_timeout=120)
        with self.assertRaisesRegex(PermanentError, "took longer than 1 minutes"):
            await ctx.run([PYTHON, "-c", "import time; time.sleep(30)"], timeout=1)
        ok = await ctx.run([PYTHON, "-c", "print('fine')"], timeout=10)
        self.assertEqual(ok.out, "fine")

    @unittest.skipIf(sys.platform == "win32", "SIGKILL is POSIX")
    async def test_sigkill_means_out_of_memory(self):
        with self.assertRaisesRegex(PermanentError, "out of memory") as caught:
            await self.context().run([PYTHON, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"])
        self.assertTrue(is_permanent(caught.exception))


# ── the note travels: caption, history, summary ─────────────────────
class NotedSource(FakeSource):
    async def fetch(self, ctx):
        fetched = await super().fetch(ctx)
        if "holey" in ctx.url:
            fetched.note = "Left out 1 piece the server no longer has (3), about 2 s. The video jumps there."
        return fetched


class NoteTest(CoreTest):
    async def test_the_note_reaches_history_and_summary(self):
        async with self.core(source=NotedSource()) as core:
            items = links("fine", "holey")
            items[1] = replace(items[1], title="Week <1> & more")
            run = await core.scheduler.submit(3, "Lectures", items)
            await core.idle()
            self.assertEqual(run.counts[Outcome.UPLOADED], 2)
            self.assertEqual([(p, t) for p, t, _ in run.notes], [(2, "Week <1> & more")])
            events = {e["title"]: e["reason"] for e in await core.store.events(outcome="uploaded")}
            self.assertEqual(events["Title fine"], "")
            self.assertTrue(events["Week <1> & more"].startswith("Left out 1 piece"))
        self.assertIn("⚠️ 1 uploaded with pieces left out", views.summary(run))
        text = views.notes_text(run)
        self.assertIn("Week &lt;1&gt; &amp; more", text)
        self.assertIn("(3), about 2 s", text)
        self.assertNotIn("pieces left out", views.summary(Run(1, "b", "x")))

    async def test_a_rescued_upload_keeps_its_note(self):
        """The library can't record the upload: the rescue journal's event
        says what was left out, as job_uploaded would have."""
        async with self.core(source=NotedSource()) as core:
            real = core.db.write

            async def write(fn):
                if "job_uploaded" in getattr(fn, "__qualname__", ""):
                    raise sqlite3.DatabaseError("database disk image is malformed")
                return await real(fn)
            core.db.write = write
            with self.assertLogs("telebatch.scheduler", "ERROR"):
                await core.scheduler.submit(3, "Lectures", links("holey"))
                await core.idle()
            [line] = core.store.rescue_path.read_text("utf-8").splitlines()
        self.assertTrue(json.loads(line)["event"]["reason"].startswith("Left out 1 piece"))

    def test_caption(self):
        job = Job(1, "b", "Batch", 4, "Intro", "https://x/a", "f", "720", Lane.HEAVY)
        self.assertNotIn("⚠️", TelegramStorage.caption(job, "", {}))
        job.note = "Left out <2> pieces"
        self.assertIn("⚠️ Left out &lt;2&gt; pieces", TelegramStorage.caption(job, "", {}))


# ── against a server on this machine ────────────────────────────────
class Quick(YtDlpSource):
    """One retry per piece and no pauses: a missing piece fails in a second,
    not after a minute and a half of patient retrying. `raw` keeps yt-dlp's
    output as the decrypted pieces one after the other (MPEG-TS)."""

    def __init__(self, raw: bool = False):
        self.commands: list[list[str]] = []
        self.raw = raw

    def command(self, ctx, *args, **kwargs):
        argv = super().command(ctx, *args, **kwargs)
        argv[argv.index("--fragment-retries") + 1] = "1"
        at = argv.index("fragment:exp=1:20")
        del argv[at - 1:at + 1]
        if self.raw:
            argv[argv.index("--"):argv.index("--")] = ["--fixup", "never"]
        self.commands.append(argv)
        return argv


def decrypted(folder: Path, kept: list[int]) -> bytes:
    """The picture pieces `kept`, decrypted with the IV each was made with.
    The exact bytes matter: AES-128 with a wrong IV garbles only the first
    16 bytes of a piece, and the IVs of neighbours differ in one byte, so
    the pictures come out right all the same."""
    try:
        from Cryptodome.Cipher import AES  # comes with yt-dlp[default]
    except ImportError:
        raise unittest.SkipTest("needs pycryptodomex") from None
    out = bytearray()
    for i in kept:
        plain = AES.new(KEY, AES.MODE_CBC, (FIRST + i).to_bytes(16, "big")).decrypt(
            (folder / "video" / f"s{FIRST + i:03d}.ts").read_bytes())
        out += plain[:-plain[-1]]
    return bytes(out)


def run(*argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace", check=True)


def build_stream(folder: Path) -> None:
    """src.mp4, video/ and audio/ as AES-128 HLS without IVs, master.m3u8."""
    (folder / "k.key").write_bytes(KEY)
    (folder / "keyinfo").write_text(f"../k.key\n{(folder / 'k.key').as_posix()}\n")
    run(FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size=160x90:rate={FPS}",
        "-f", "lavfi", "-i", "sine", "-t", str(SECONDS), "-c:v", "libx264", "-preset", "ultrafast",
        "-g", str(FPS * PIECE), "-sc_threshold", "0", "-c:a", "aac", "-shortest", str(folder / "src.mp4"))
    for kind, maps in (("video", ["-map", "0:v", "-c:v", "copy"]), ("audio", ["-map", "0:a", "-c:a", "copy"])):
        (folder / kind).mkdir()
        run(FFMPEG, "-v", "error", "-y", "-i", str(folder / "src.mp4"), *maps, "-f", "hls",
            "-hls_time", str(PIECE), "-hls_list_size", "0", "-start_number", str(FIRST),
            "-hls_key_info_file", str(folder / "keyinfo"), "-hls_segment_filename", str(folder / kind / "s%03d.ts"),
            str(folder / kind / "index.m3u8"))
        playlist = folder / kind / "index.m3u8"
        playlist.write_text(re.sub(r",IV=0x[0-9a-fA-F]+", "", playlist.read_text()))
    (folder / "master.m3u8").write_text(
        '#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="English",LANGUAGE="en",DEFAULT=YES,URI="audio/index.m3u8"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=200000,RESOLUTION=160x90,CODECS="avc1.42c00c,mp4a.40.2",AUDIO="a"\n'
        'video/index.m3u8\n')


def pictures(path: Path) -> list[str]:
    out = run(FFMPEG, "-v", "error", "-i", str(path), "-map", "0:v", "-f", "framemd5", "-").stdout
    return [line.rsplit(",", 1)[-1].strip() for line in out.splitlines() if line and not line.startswith("#")]


def has_sound(path: Path) -> bool:
    probe = subprocess.run([FFMPEG, "-hide_banner", "-i", str(path)], capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
    return "Audio:" in probe.stderr


class ServedTest(CoreTest):
    """A web server on this machine for the stream in self.files."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.files = self.folder / "served"
        self.files.mkdir(exist_ok=True)
        self.hits: list[tuple[str, str]] = []
        self.tokens: list[tuple[str, str]] = []   # (name, X-Token header) of every request
        self.flaky: set[str] = set()       # 404 to downloads until somebody checks with a Range
        self.redirects: dict[str, str] = {}
        app = web.Application()
        app.router.add_get("/{name:.*}", self.serve)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0, shutdown_timeout=0.1)
        await site.start()
        self.base = f"http://127.0.0.1:{self.runner.addresses[0][1]}"
        self.http = make_session(allow_private=True)

    async def asyncTearDown(self):
        await self.http.close()
        await self.runner.cleanup()

    async def serve(self, request: web.Request):
        name, wanted = request.match_info["name"], request.headers.get("Range", "")
        self.hits.append((name, wanted))
        self.tokens.append((name, request.headers.get("X-Token", "")))
        if name in self.redirects:
            raise web.HTTPFound(self.redirects[name])
        if name in self.flaky:
            if not wanted:
                return web.Response(status=404)
            self.flaky.discard(name)  # the pieces came back
        if name == "page":
            return web.Response(text="<html>a lecture page</html>", content_type="text/html")
        if (self.files / name).is_file():
            return web.FileResponse(self.files / name)
        return web.Response(status=404)

    def context(self, url: str, quality: str = "720", **changes) -> FetchContext:
        work = self.folder / "work"
        work.mkdir(exist_ok=True)
        job = Job(1, "b", "B", 1, "Lecture 1", url, "f", quality, Lane.HEAVY)
        settings = replace(SETTINGS, data_dir=self.folder, job_timeout=180, stall_timeout=60, **changes)
        return FetchContext(job, work, settings, self.http)


class CheckTest(ServedTest):
    """The look-up alone, no download tool."""

    async def test_refused_before_any_request(self):
        (self.files / "private.m3u8").write_text("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nhttp://10.0.0.1/v.m3u8\n")
        (self.files / "local.m3u8").write_text("#EXTM3U\n#EXTINF:2,\nok.ts\n#EXTINF:2,\nfile:///etc/passwd\n")
        (self.files / "keyed.m3u8").write_text(
            '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="http://169.254.169.254/k"\n#EXTINF:2,\nok.ts\n')
        for name in ("private.m3u8", "local.m3u8", "keyed.m3u8"):
            with self.assertRaises(hlsgaps.Unsafe, msg=name):
                await hlsgaps.find_gaps(self.http, f"{self.base}/{name}", "720", only_this_machine)
        self.assertNotIn("ok.ts", [h for h, _ in self.hits], "no piece is checked before every address is")
        with self.assertRaises(hlsgaps.NotHLS):
            await hlsgaps.find_gaps(self.http, f"{self.base}/page", "720", only_this_machine)

    async def test_only_404_and_410_are_gone(self):
        (self.files / "v.m3u8").write_text("#EXTM3U\n" + "".join(f"#EXTINF:2,\n{n}.ts\n" for n in range(6)))
        for n in (0, 2, 4):
            (self.files / f"{n}.ts").write_bytes(b"x" * 100)
        self.redirects["4.ts"] = "/elsewhere.ts"         # somewhere: there
        self.redirects["5.ts"] = "/gone-for-good.ts"     # not followed: there
        plan = await hlsgaps.find_gaps(self.http, f"{self.base}/v.m3u8", "720", only_this_machine)
        self.assertEqual(plan.missing, {"video": [1, 3]})
        self.assertEqual(plan.entry, "video.m3u8")
        self.assertTrue(all(r == "bytes=0-0" for h, r in self.hits if h.endswith(".ts")))
        self.assertNotIn("elsewhere.ts", [h for h, _ in self.hits])

    async def test_relative_pieces_follow_the_final_address(self):
        (self.files / "real").mkdir()
        (self.files / "real" / "v.m3u8").write_text("#EXTM3U\n#EXTINF:2,\na.ts\n#EXTINF:2,\nb.ts\n")
        (self.files / "real" / "a.ts").write_bytes(b"x")
        self.redirects["old/v.m3u8"] = "/real/v.m3u8"
        plan = await hlsgaps.find_gaps(self.http, f"{self.base}/old/v.m3u8", "720", only_this_machine)
        self.assertEqual(plan.missing, {"video": [1]})
        self.assertIn(f"{self.base}/real/a.ts", plan.playlists["video.m3u8"])

    async def test_headers_of_each_address(self):
        """The variables' headers reach the look-up, each request with those
        of its own address; the one-byte Range always wins."""
        (self.files / "v.m3u8").write_text("#EXTM3U\n#EXTINF:2,\n0.ts\n#EXTINF:2,\n1.ts\n")
        (self.files / "0.ts").write_bytes(b"x" * 100)

        def headers(url: str) -> dict[str, str]:
            return {"X-Token": "t1"} if url.endswith(".m3u8") else {"range": "bytes=5-"}
        plan = await hlsgaps.find_gaps(self.http, f"{self.base}/v.m3u8", "720", only_this_machine, headers=headers)
        self.assertEqual(plan.missing, {"video": [1]})
        self.assertEqual(sorted(self.tokens), [("0.ts", ""), ("1.ts", ""), ("v.m3u8", "t1")])
        self.assertTrue(all(r == "bytes=0-0" for h, r in self.hits if h.endswith(".ts")))

        class Headed:
            def headers_for(self, user_id: int, url: str) -> dict[str, str]:
                return {"X-Token": "t2"} if urlsplit(url).hostname == "127.0.0.1" else {}
        self.tokens.clear()
        ctx = replace(self.context(f"{self.base}/page"), variables=Headed())
        first = ProcResult(1, "", "ERROR: [download] Got error: HTTP Error 404: Not Found. Giving up after 1 retries")
        with self.assertRaises(PermanentError):
            await Quick()._repair(ctx, first)
        self.assertEqual(self.tokens, [("page", "t2")])

    async def test_the_share_is_live(self):
        self.assertEqual(Settings.from_env({"MISSING_PIECES_MAX_PERCENT": "0"}, demo=True).missing_pieces_max_percent, 0)
        with self.assertRaises(ConfigError):
            Settings.from_env({"MISSING_PIECES_MAX_PERCENT": "101"}, demo=True)
        live = LiveSettings(live_specs(SETTINGS))
        self.assertEqual(live.spec("missing_pieces_max_percent").env, "MISSING_PIECES_MAX_PERCENT")
        live._values["missing_pieces_max_percent"] = 0  # what /control leaves behind
        ctx = replace(self.context(f"{self.base}/master.m3u8"), settings=Runtime(SETTINGS, live))
        first = ProcResult(1, "", "ERROR: [download] Got error: HTTP Error 404: Not Found. Giving up after 1 retries")
        with self.assertRaises(PermanentError) as caught:
            await Quick()._repair(ctx, first)
        self.assertEqual(caught.exception.reason, MISSING)
        self.assertFalse(self.hits, "0 looks nothing up")

    async def test_no_repair_without_a_playlist(self):
        ctx = self.context(f"{self.base}/page")
        first = ProcResult(1, "", "ERROR: [download] Got error: HTTP Error 404: Not Found. Giving up after 1 retries")
        with self.assertRaises(PermanentError) as caught:
            await Quick()._repair(ctx, first)
        self.assertEqual(caught.exception.reason, MISSING)


@unittest.skipUnless(FFMPEG, "needs ffmpeg")
class RepairTest(ServedTest):
    @classmethod
    def setUpClass(cls):
        cls._stream = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.stream = Path(cls._stream.name)
        build_stream(cls.stream)
        cls.source_pictures = pictures(cls.stream / "src.mp4")
        cls.video_pieces = len(list((cls.stream / "video").glob("*.ts")))

    @classmethod
    def tearDownClass(cls):
        cls._stream.cleanup()

    async def asyncSetUp(self):
        await super().asyncSetUp()
        shutil.rmtree(self.files)
        shutil.copytree(self.stream, self.files)

    def take_away(self, *indexes: int) -> list[str]:
        """Delete these picture pieces (from 0); the pictures that remain."""
        for i in indexes:
            (self.files / "video" / f"s{FIRST + i:03d}.ts").unlink()
        per_piece = FPS * PIECE
        return [p for n, p in enumerate(self.source_pictures) if n // per_piece not in indexes]

    async def test_missing_pieces_are_left_out(self):
        """The whole way: scheduler, yt-dlp, the look-up, storage, history."""
        self.assertEqual((len(self.source_pictures), self.video_pieces), (SECONDS * FPS, SECONDS // PIECE))
        want = self.take_away(4, 11)
        note = "Left out 2 pieces the server no longer has (picture: 5, 12), about 4 s. The video jumps there."
        source, stored = Quick(), self.folder / "stored"
        async with self.core(source=source, storage=LocalStorage(stored), job_timeout=180, stall_timeout=60) as core:
            core.scheduler._http = self.http
            run = await core.scheduler.submit(1, "Holes", [Item(1, "Lecture 1", f"{self.base}/master.m3u8")])
            await core.idle(150)
            events = await core.store.events()
        self.assertEqual(dict(run.counts), {Outcome.UPLOADED: 1})
        self.assertEqual([(e["outcome"], e["reason"]) for e in events], [("uploaded", note)])
        self.assertEqual(run.notes, [(1, "Lecture 1", note)])
        self.assertIn("⚠️ 1 uploaded with pieces left out", views.summary(run))
        [got] = [p for p in stored.rglob("*") if p.is_file()]
        self.assertEqual(got.name, "Lecture 1.mp4")
        self.assertEqual(pictures(got), want)   # every other picture, exactly
        self.assertTrue(has_sound(got))
        self.assertEqual(len(source.commands), 2)
        self.assertNotIn("--enable-file-urls", source.commands[0])
        self.assertIn("--enable-file-urls", source.commands[1])
        self.assertTrue(source.commands[1][-1].startswith("file:"))
        self.assertEqual(Path(source.commands[1][source.commands[1].index("-P") + 1]).name, "gapfree")
        checks = [h for h, r in self.hits if r == "bytes=0-0"]
        self.assertEqual(len(checks), len(set(checks)))  # every piece once
        self.assertTrue(any(h.startswith("audio/") for h in checks))

    async def test_media_playlist_behind_a_redirect(self):
        want = self.take_away(2)
        self.redirects["moved/index.m3u8"] = "/video/index.m3u8"
        got = await Quick(raw=True).fetch(self.context(f"{self.base}/moved/index.m3u8"))
        self.assertEqual(pictures(got.path), want)
        kept = [i for i in range(self.video_pieces) if i != 2]
        self.assertTrue(got.path.read_bytes() == decrypted(self.stream, kept), "a piece decrypted with a wrong IV")
        self.assertEqual(got.note, "Left out 1 piece the server no longer has (3), about 2 s. The video jumps there.")

    async def test_too_many_missing(self):
        self.take_away(1, 3, 5, 7, 9)  # 5 of 20 = 25 %
        with self.assertRaisesRegex(PermanentError, r"too many pieces missing on the server \(5 of 20\)"):
            await Quick().fetch(self.context(f"{self.base}/master.m3u8"))

    async def test_leaving_out_can_be_turned_off(self):
        self.take_away(4)
        source = Quick()
        with self.assertRaises(PermanentError) as caught:
            await source.fetch(self.context(f"{self.base}/master.m3u8", missing_pieces_max_percent=0))
        self.assertEqual(caught.exception.reason, MISSING)
        self.assertEqual(len(source.commands), 1)
        self.assertFalse([h for h, r in self.hits if r == "bytes=0-0"], "nothing is looked up")

    async def test_pieces_that_came_back(self):
        self.flaky.add(f"video/s{FIRST + 6:03d}.ts")
        source = Quick()
        got = await source.fetch(self.context(f"{self.base}/master.m3u8"))
        self.assertEqual(pictures(got.path), self.source_pictures)
        self.assertEqual(got.note, "")
        self.assertEqual(len(source.commands), 2)
        self.assertNotIn("--enable-file-urls", source.commands[1])
        self.assertEqual(source.commands[1][-1], f"{self.base}/master.m3u8")

    async def test_a_redirect_to_a_local_file_is_not_followed(self):
        secret = self.folder / "secret.txt"
        secret.write_text("TOP-SECRET-CONTENT")
        self.take_away(4)
        self.redirects[f"video/s{FIRST + 7:03d}.ts"] = secret.resolve().as_uri()
        ctx = self.context(f"{self.base}/master.m3u8")
        with self.assertRaises(JobError) as caught:
            await Quick().fetch(ctx)
        self.assertNotIn("TOP-SECRET", f"{caught.exception.reason} {caught.exception.detail}")
        for path in (self.folder / "work").rglob("*"):
            if path.is_file():
                self.assertNotIn(b"TOP-SECRET", path.read_bytes(), path)

    async def test_cancel_during_the_check(self):
        self.take_away(4)
        started = asyncio.Event()
        ctx = self.context(f"{self.base}/master.m3u8")
        real = hlsgaps.find_gaps

        async def slow(*args, **kwargs):
            started.set()
            await asyncio.sleep(30)
            return await real(*args, **kwargs)
        hlsgaps.find_gaps = slow
        try:
            task = asyncio.create_task(Quick().fetch(ctx))
            async with asyncio.timeout(60):
                await started.wait()
            self.assertEqual(ctx.progress.phase, "Checking for missing pieces")
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        finally:
            hlsgaps.find_gaps = real


if __name__ == "__main__":
    unittest.main()
