"""The whole bot in demo mode, driven through its real web server."""
import asyncio
import gzip
import json
import logging
import re
import shutil
import sqlite3
import subprocess
import time
from dataclasses import replace
from unittest import mock

import aiohttp
from aiohttp import web

from telebatch.app import App
from telebatch.config import Settings, live_specs
from telebatch.core.live import KV_PREFIX, LiveSettings, Setting
from telebatch.db.sqlite import STARTING, NotReady
from telebatch.postprocess import pdfmark
from telebatch.utils import clock
from telebatch.web.security import ATTEMPTS, Sessions, same
from tests.helpers import CoreTest, damage, fill

PASSWORD = "correct horse"


def real_pdf() -> bytes:
    import io

    import pikepdf
    pdf, out = pikepdf.new(), io.BytesIO()
    pdf.add_blank_page()
    pdf.save(out)
    return out.getvalue()


class WebTest(CoreTest):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.handlers = logging.getLogger().handlers[:]
        files = web.Application()
        files.router.add_get("/{name:.*}", self.serve)
        self.file_runner = web.AppRunner(files)
        await self.file_runner.setup()
        await web.TCPSite(self.file_runner, "127.0.0.1", 0, shutdown_timeout=0.1).start()
        self.files = f"http://127.0.0.1:{self.file_runner.addresses[0][1]}"
        self.gate = asyncio.Event()
        self.gate.set()
        self.served = []
        await self.boot()

    async def boot(self, **changes):
        settings = replace(Settings.from_env({}, demo=True), data_dir=self.folder / "data", port=0, host="127.0.0.1",
                           plugins_dir=self.folder / "none", admin_password=PASSWORD, attempts=1, log_level="WARNING", **changes)
        self.app = App(settings)
        await self.app.start()
        self.base = f"http://127.0.0.1:{self.app.web.port}"
        self.http = aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True))

    async def shutdown(self):
        await self.http.close()
        await self.app.stop()
        logging.getLogger().handlers[:] = self.handlers

    async def asyncTearDown(self):
        await self.shutdown()
        await self.file_runner.cleanup()

    async def serve(self, request):
        self.served.append(request.path)
        await self.gate.wait()
        if "missing" in request.path:
            return web.Response(status=404)
        if "real" in request.path:  # a PDF pikepdf can read
            return web.Response(body=await asyncio.to_thread(real_pdf), content_type="application/pdf")
        return web.Response(body=b"%PDF " + request.path.encode() * 50, content_type="application/pdf")

    async def call(self, method, path, body=None, header=True, status=200):
        async with self.http.request(method, self.base + path, json=body, allow_redirects=False,
                                     headers={"X-Requested-With": "telebatch"} if header else {}) as r:
            self.assertEqual(r.status, status, f"{method} {path}: {await r.text()}")
            self.assertEqual(r.headers["X-Frame-Options"], "DENY")
            return await r.json() if r.content_type == "application/json" else await r.text()

    async def login(self):
        async with self.http.post(self.base + "/login", data={"user": "admin", "password": PASSWORD}) as r:
            self.assertEqual(r.status, 200)
            cookie = r.headers["Set-Cookie"]
            self.assertIn("HttpOnly", cookie)
            self.assertIn("SameSite=Lax", cookie)

    async def submit(self, name, *files, **extra):
        text = "\n".join(f"{f}: {self.files}/{f}" for f in files)
        return await self.call("POST", "/api/submit", {"name": name, "text": text, **extra})

    async def quiet(self):
        await self.wait_for(lambda: not self.app.scheduler.runs and not self.app.scheduler._background, 20)

    # ── access ──────────────────────────────────────────────────────
    async def test_everything_needs_a_sign_in(self):
        health = await self.call("GET", "/health")
        self.assertEqual((health["status"], health["database"]), ("ok", "ok"))
        for page in ("/", "/queue", "/library", "/system"):
            await self.call("GET", page, status=302)
        routes = [(r.method, re.sub(r"{\w+}", "x", r.resource.canonical)) for r in self.app.web._runner.app.router.routes()
                  if r.resource and r.resource.canonical.startswith("/api/") and r.method != "HEAD"
                  and not r.resource.canonical.startswith("/api/v1/")]  # keys, not the cookie: test_api_v1.py
        self.assertGreater(len(routes), 18)
        for method, path in routes:
            self.assertFalse((await self.call(method, path, status=401))["ok"], path)
        await self.login()
        for method, path in routes:
            if method not in ("GET", "HEAD"):
                await self.call(method, path, header=False, status=403)
        await self.call("POST", "/logout")
        await self.call("GET", "/api/status", status=401)

    async def test_forged_and_expired_cookies(self):
        sessions = Sessions(self.app.settings)
        good = sessions.create()
        expiry, signature = good.split(".")
        self.assertTrue(sessions.valid(good))
        for bad in (None, "", ".", "abc", f"{int(expiry) + 1}.{signature}", f"1.{sessions._sign(1)}", f"{expiry}.",
                    "٣.x", f"{expiry}.é"):
            self.assertFalse(sessions.valid(bad), bad)
        self.assertFalse(Sessions(replace(self.app.env, admin_password="another one")).valid(good))
        self.assertTrue(same("a", "a"))
        self.assertFalse(same("", "") or same("x", "") or same("a", "b"))

    async def test_brute_force_is_stopped(self):
        async def attempt(password):
            async with self.http.post(self.base + "/login", data={"user": "admin", "password": password}) as r:
                return r.status
        results = [await attempt("wrong") for _ in range(ATTEMPTS)]
        self.assertEqual(set(results), {403})
        self.assertEqual(await attempt(PASSWORD), 429)

    async def test_no_password_means_no_dashboard(self):
        await self.shutdown()
        await self.boot(auto_resume=False)
        self.app.web.sessions  # exists
        await self.shutdown()
        settings = replace(self.app.env, admin_password="")
        self.app = App(settings)
        await self.app.start()
        self.base = f"http://127.0.0.1:{self.app.web.port}"
        self.http = aiohttp.ClientSession()
        async with self.http.get(self.base + "/health") as r:
            self.assertEqual(r.status, 200)
        for path in ("/login", "/queue", "/api/status", "/static/app.css"):
            async with self.http.get(self.base + path, allow_redirects=False) as r:
                self.assertIn(r.status, (302, 401, 404), path)
                self.assertNotIn("telebatch", (await r.text()).lower()[:200] if r.status == 200 else "")

    async def test_pages_and_assets(self):
        await self.login()
        html = await self.call("GET", "/queue")
        for asset in re.findall(r'(?:src|href)="(/static/[^"]+)"', html):
            async with self.http.get(self.base + asset) as r:
                self.assertEqual(r.status, 200, asset)
                self.assertTrue("immutable" in r.headers["Cache-Control"] or "icon" in asset)
        self.assertNotIn("{{", html)
        async with self.http.get(self.base + "/static/js/core.js") as r:
            self.assertEqual(r.headers["Cache-Control"], "no-cache")
        async with self.http.get(self.base + "/static/../server.py") as r:
            self.assertEqual(r.status, 404)
        async with self.http.get(self.base + "/static/%2e%2e/server.py") as r:
            self.assertIn(r.status, (403, 404))

    async def test_times_follow_the_zone(self):
        self.addCleanup(clock.set_zone, "UTC")
        await self.login()
        self.assertIn('<meta name="tz" content="UTC" data-label="UTC">', await self.call("GET", "/queue"))
        await self.shutdown()
        await self.boot(timezone="Asia/Kolkata")
        await self.login()
        self.assertIn('<meta name="tz" content="Asia/Kolkata" data-label="IST">', await self.call("GET", "/logs"))
        system = await self.call("GET", "/api/system")
        self.assertEqual((system["clock"]["zone"], system["clock"]["label"], system["clock"]["offset"]),
                         ("Asia/Kolkata", "IST", "UTC+05:30"))
        self.assertEqual(system["settings"]["timezone"], "Asia/Kolkata")
        self.assertIsInstance(system["clock"]["now"], float)  # times for programs stay numbers
        await self.call("POST", "/api/submit", {"text": f"a: {self.files}/a.pdf"})
        await self.quiet()
        names = [b["name"] for b in (await self.call("GET", "/api/batches"))["batches"]]
        self.assertEqual(names, [clock.fmt(None, "Links %Y-%m-%d")], "the day of the zone")

    # ── work ────────────────────────────────────────────────────────
    async def test_submit_to_library(self):
        await self.login()
        r = await self.submit("My batch", "a.pdf", "b.pdf", "missing.pdf")
        self.assertEqual(r["total"], 3)
        await self.quiet()
        page = await self.call("GET", "/api/batches")
        self.assertEqual((page["total"], page["batches"][0]["items"], page["totals"]["items"]), (1, 2, 2))
        batch_id = page["batches"][0]["id"]
        items = await self.call("GET", f"/api/batches/{batch_id}/items?limit=1&offset=1")
        self.assertEqual((items["total"], items["items"][0]["title"]), (2, "b.pdf"))
        self.assertEqual((await self.call("GET", "/api/search?q=a.pdf"))["files"][0]["batch_name"], "My batch")
        self.assertEqual(await self.call("GET", f"/api/batches/{batch_id}/export"),
                         f"a.pdf: {self.files}/a.pdf\nb.pdf: {self.files}/b.pdf\n")
        failed = await self.call("GET", "/api/failures")
        self.assertIn("404", failed["failures"][0]["reason"])
        self.assertEqual((await self.call("POST", "/api/failures/retry", {"ids": [failed["failures"][0]["id"]]}))["queued"], 1)
        await self.quiet()
        await self.call("POST", "/api/failures/retry", {"ids": [failed["failures"][0]["id"]]}, status=409)
        await self.call("POST", "/api/failures/retry", {"ids": []}, status=400)
        outcomes = [e["outcome"] for e in (await self.call("GET", "/api/history"))["events"]]
        self.assertEqual(sorted(outcomes), ["failed", "failed", "uploaded", "uploaded"])
        # again: everything is known
        await self.submit("My batch", "a.pdf", "b.pdf")
        await self.quiet()
        status = await self.call("GET", "/api/status")
        self.assertEqual(status["finished"][0]["counts"], {"existing": 2})

    async def raw(self, method, path, data: bytes, status=200, content_type="image/png"):
        async with self.http.request(method, self.base + path, data=data,
                                     headers={"X-Requested-With": "telebatch", "Content-Type": content_type}) as r:
            self.assertEqual(r.status, status, f"{method} {path}: {await r.text()}")
            return await r.json()

    async def test_new_batch_check_then_start(self):
        await self.login()
        f = self.files
        text = (f"Intro: {f}/i.pdf\nTHUMBNAIL: {f}/cover.jpg\n[[Polity]]\nC1: {f}/p1.pdf\nC2: {f}/s.pdf\n"
                f"[[History]] C1: {f}/s.pdf\nnope <b>\nC3: {f}/p3.pdf\nC3 again: {f}/p3.pdf\n")
        check = await self.call("POST", "/api/submit/check", {"text": text, "name": " My  file "})
        self.assertEqual({k: check[k] for k in ("files", "unique", "shared", "duplicates", "default_name", "problem_count")},
                         {"files": 5, "unique": 4, "shared": 1, "duplicates": 1, "default_name": "My file", "problem_count": 1})
        self.assertEqual(check["batches"], [{"name": "My file", "files": 1}, {"name": "Polity", "files": 3},
                                            {"name": "History", "files": 1}])
        self.assertEqual(check["problems"], [{"line": 7, "where": "Line 7", "text": "nope <b>", "reason": "no link"}])
        self.assertEqual((await self.app.store.totals())["batches"], 0, "a check writes nothing")
        self.assertEqual(await self.app.db.value("SELECT COUNT(*) FROM queue"), 0)
        empty = await self.call("POST", "/api/submit/check", {})
        self.assertEqual((empty["files"], empty["default_name"]), (0, clock.fmt(None, "Links %Y-%m-%d")))
        self.assertEqual(empty["max_mb"], self.app.settings.max_batch_file_mb)
        json_check = await self.call("POST", "/api/submit/check",
                                     {"text": json.dumps({"A": {"x": f"{f}/x.pdf"}}), "kind": "json"})
        self.assertEqual((json_check["format"], json_check["batches"]), ("json", [{"name": "A", "files": 1}]))
        self.assertIn("not valid JSON", (await self.call("POST", "/api/submit/check", {"text": "[[A]]", "kind": "json"},
                                                         status=400))["error"])

        r = await self.call("POST", "/api/submit", {"text": text, "name": "My file", "quality": "480"})
        self.assertEqual((len(r["ids"]), r["id"], r["total"], r["unique"], r["problems"], r["duplicates"]),
                         (3, r["ids"][0], 5, 4, ["line 7: no link"], 1))
        await self.quiet()
        page = await self.call("GET", "/api/batches?order=name")
        self.assertEqual(sorted((b["name"], b["items"]) for b in page["batches"]),
                         [("History", 1), ("My file", 1), ("Polity", 3)])
        self.assertEqual(sum(1 for path in self.served if path == "/s.pdf"), 1, "a file in two batches is fetched once")
        history = next(b for b in page["batches"] if b["name"] == "History")
        export = await self.call("GET", f"/api/batches/{history['id']}/export")
        self.assertEqual(export, f"C1: {f}/s.pdf\n")

    async def test_new_batch_refusals(self):
        await self.login()
        await self.app.live.set("max_batch_file_mb", 1, by="test")  # live: read at the moment of use
        big = "a: https://x/y\n" * 70_000  # 1.05 MB
        for body in ({"text": big}, {"text": big + "x" * 1_200_000}):
            self.assertIn("at most 1 MB", (await self.call("POST", "/api/submit/check", body, status=400))["error"])
            self.assertIn("at most 1 MB", (await self.call("POST", "/api/submit", body, status=400))["error"])
        for body, error in (({"text": "  "}, "Choose a .txt"), ({"text": "nothing"}, "No links found"),
                            ({"text": "{", "kind": "json"}, "not valid JSON"),
                            ({"text": "a: https://x/y", "quality": "9999"}, "Unknown quality")):
            self.assertIn(error, (await self.call("POST", "/api/submit", body, status=400))["error"])
        await self.call("POST", "/api/submit", {"name": "Kept", "text": f"a: {self.files}/k.pdf"})
        await self.quiet()
        kept = (await self.call("GET", "/api/batches"))["batches"][0]
        await self.call("PATCH", f"/api/batches/{kept['id']}", {"locked": True})
        text = f"[[Fresh]]\nb: {self.files}/b.pdf\n[[kept]]\nc: {self.files}/c.pdf"
        self.assertIn("locked", (await self.call("POST", "/api/submit", {"text": text}, status=400))["error"])
        self.assertEqual((await self.call("GET", "/api/batches"))["total"], 1, "nothing of the file was made")
        self.assertEqual(self.app.scheduler.runs, {})

    async def test_default_thumbnails(self):
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg is not installed")
        await self.login()
        png = self.folder / "wide.png"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=800x400", "-frames:v", "1",
                        "-y", str(png)], check=True)
        info = await self.call("GET", "/api/thumbs")
        self.assertEqual((info["thumbs"]["video"]["set"], info["own"]), (False, 0))
        r = await self.raw("PUT", "/api/thumbs/video", png.read_bytes())
        video = r["thumbs"]["video"]
        self.assertEqual((video["set"], video["width"], video["height"]), (True, 320, 160))
        self.assertFalse(r["thumbs"]["document"]["set"])
        async with self.http.get(self.base + "/api/thumbs/video.jpg") as picture:
            self.assertEqual((picture.status, picture.content_type), (200, "image/jpeg"))
            self.assertEqual((await picture.read())[:3], b"\xff\xd8\xff")
        options = await self.app.user_options(42)
        self.assertTrue(options["default_thumbs"]["video"].endswith(".jpg"))
        self.assertEqual(options["default_thumbs"]["document"], "")
        copies = list((self.app.settings.data_dir / "thumbs").glob("default-video-*.jpg"))
        self.assertEqual(len(copies), 1)
        copies[0].unlink()  # a wiped disk: written again from the database
        self.assertTrue((await self.app.user_options(42))["default_thumbs"]["video"])
        await self.raw("PUT", "/api/thumbs/video", png.read_bytes())  # a new one replaces the old copy
        await self.app.user_options(42)
        self.assertEqual(len(list((self.app.settings.data_dir / "thumbs").glob("default-video-*.jpg"))), 1)
        for data, error in ((b"", "No picture"), (b"GIF89a....", "not a picture"), (b"\x89PNG\r\n\x1a\nbroken", "not a picture"),
                            (b"\x89PNG\r\n\x1a\n" + b"\0" * (8 * 1024 * 1024), "too large")):
            self.assertIn(error, (await self.raw("PUT", "/api/thumbs/document", data, status=400))["error"])
        await self.raw("PUT", "/api/thumbs/audio", png.read_bytes(), status=404)
        await self.app.store.set("thumb:5", "x")
        self.assertEqual((await self.call("GET", "/api/thumbs"))["own"], 1)
        original = self.app.store.set

        async def down(*args):
            raise sqlite3.OperationalError("disk I/O error")
        self.app.store.set = down
        try:
            self.assertIn("Nothing was changed", (await self.raw("PUT", "/api/thumbs/document", png.read_bytes(),
                                                                 status=503))["error"])
        finally:
            self.app.store.set = original
        self.assertFalse((await self.call("GET", "/api/thumbs"))["thumbs"]["document"]["set"])
        r = await self.call("DELETE", "/api/thumbs/video")
        self.assertFalse(r["thumbs"]["video"]["set"])
        self.assertEqual((await self.call("DELETE", "/api/thumbs/video", status=404))["error"], "There is none.")
        await self.call("GET", "/api/thumbs/video.jpg", status=404)
        self.assertEqual(list((self.app.settings.data_dir / "thumbs").glob("default-video-*.jpg")), [])
        self.assertEqual((await self.app.user_options(42))["default_thumbs"]["video"], "")

    async def test_library_changes(self):
        await self.login()
        await self.submit("One", "a.pdf", "b.pdf", "c.pdf")
        await self.submit("Two", "a.pdf")
        await self.quiet()
        by_name = {b["name"]: b["id"] for b in (await self.call("GET", "/api/batches"))["batches"]}
        one = by_name["One"]
        r = await self.call("PATCH", f"/api/batches/{one}", {"name": "Uno", "note": "<b>hi</b>", "locked": True})
        self.assertEqual((r["batch"]["name"], r["batch"]["note"], r["batch"]["locked"]), ("Uno", "<b>hi</b>", 1))
        self.assertIn("exists", (await self.call("PATCH", f"/api/batches/{one}", {"name": "two"}, status=400))["error"])
        self.assertIn("locked", (await self.call("POST", "/api/submit", {"name": "Uno", "text": "https://a/b"}, status=400))["error"])
        await self.call("PATCH", "/api/batches/nope", {"name": "x"}, status=404)
        ids = [i["file_id"] for i in (await self.call("GET", f"/api/batches/{one}/items"))["items"]]
        self.assertEqual((await self.call("DELETE", f"/api/batches/{one}/items", {"ids": ids[:2]}))["removed"], 2)
        self.assertEqual(await self.app.store.known_files(ids), {ids[0], ids[2]}, "a.pdf is still in Two")
        self.assertEqual((await self.call("DELETE", f"/api/batches/{one}"))["removed"], 1)
        self.assertEqual((await self.call("GET", "/api/batches"))["total"], 1)
        await self.call("GET", f"/api/batches/{one}/items", status=404)

    async def test_cancel_from_the_dashboard(self):
        await self.login()
        self.gate.clear()
        run = await self.submit("Slow", *[f"f{i}.pdf" for i in range(30)])
        await self.wait_for(lambda: self.app.scheduler._downloading)
        status = await self.call("GET", "/api/status")
        self.assertEqual(status["slots"]["light"]["busy"], 4)
        job = status["runs"][0]["jobs"][0]
        await self.call("POST", f"/api/jobs/{job['id']}/cancel")
        await self.call("POST", f"/api/jobs/{job['id']}/cancel", status=404)
        self.assertEqual((await self.call("POST", f"/api/runs/{run['id']}/cancel"))["cancelled"], 29)
        await self.call("POST", f"/api/runs/{run['id']}/cancel", status=404)
        await self.quiet()

    async def test_remaining_files_and_time_left(self):
        await self.login()
        self.gate.clear()
        run = await self.submit("Big <one>", *[f"d{i}.pdf" for i in range(70)], *[f"v{i}.mp4" for i in range(5)])
        await self.wait_for(lambda: len(self.app.scheduler._downloading) == 6)
        await self.wait_for(lambda: len(set(self.served)) >= 6)  # every one in its source: "preparing" before that
        base = f"/api/runs/{run['id']}/remaining"
        page = await self.call("GET", base)
        self.assertEqual((page["total"], page["offset"], page["limit"], len(page["files"])), (75, 0, 50, 50))
        self.assertEqual((page["name"], page["counts"]), ("Big <one>", {"heavy": 5, "light": 70}))
        self.assertEqual([f["position"] for f in page["files"]][:3], [1, 2, 3], "in the order of the batch")
        first = page["files"][0]
        self.assertEqual(set(first), {"id", "position", "title", "lane", "quality", "state", "stage"}, "no links")
        self.assertEqual((first["title"], first["lane"], first["state"], first["stage"]), ("d0.pdf", "light", "downloading", "downloading"))
        self.assertEqual(page["files"][-1]["stage"], "queued")
        self.assertNotIn(self.files, json.dumps(page))
        self.assertEqual(len((await self.call("GET", base + "?offset=50"))["files"]), 25)
        videos = await self.call("GET", base + "?lane=heavy")
        self.assertEqual((videos["total"], [f["title"] for f in videos["files"]][:2], videos["counts"]),
                         (5, ["v0.mp4", "v1.mp4"], {"heavy": 5, "light": 70}))
        self.assertEqual((await self.call("GET", base + "?q=D1"))["total"], 11, "d1, d10 … d19")
        self.assertEqual((await self.call("GET", base + "?q=d1&lane=heavy"))["total"], 0)
        self.assertEqual((await self.call("GET", base + "?q=%3Cone%3E&limit=500"))["limit"], 200, "the batch name counts")
        self.assertEqual((await self.call("GET", base + "?limit=0&offset=-3"))["files"][0]["position"], 1)
        await self.call("POST", f"/api/jobs/{page['files'][-1]['id']}/cancel")
        self.assertEqual((await self.call("GET", base))["total"], 74)
        status = await self.call("GET", "/api/status")
        live = status["runs"][0]
        self.assertEqual((live["left"], live["eta"], live["eta_rough"]), ({"total": 74, "heavy": 5, "light": 69}, None, True))
        self.assertEqual(status["estimate"], {"eta": None, "rough": True, "left": {"total": 74, "heavy": 5, "light": 69}})
        job = next(j for j in live["jobs"] if j["state"] == "downloading")
        self.assertEqual((job["stage"], job["part"], job["parts"]), ("downloading", 0, 0))
        self.app.scheduler.measure(time.monotonic())
        self.assertEqual((await self.call("GET", "/api/status"))["estimate"]["eta"], None, "nothing moved yet")
        await self.call("POST", f"/api/runs/{run['id']}/cancel")
        await self.quiet()
        self.assertIn("not running", (await self.call("GET", base, status=404))["error"])
        status = await self.call("GET", "/api/status")
        self.assertEqual(status["estimate"], {"eta": 0, "rough": False, "left": {"total": 0, "heavy": 0, "light": 0}})

    async def test_live_stream(self):
        await self.login()
        async with self.http.get(self.base + "/api/stream") as r:
            self.assertEqual(r.headers["Content-Type"], "text/event-stream")

            async def event():
                async with asyncio.timeout(8):
                    while True:
                        line = (await r.content.readline()).decode()
                        if line.startswith("data: "):
                            return json.loads(line[6:])
            self.assertEqual((await event())["runs"], [])
            self.gate.clear()
            await self.submit("Live", "x.pdf")
            for _ in range(6):
                data = await event()
                if data["runs"]:
                    break
            self.assertEqual(data["runs"][0]["name"], "Live")
            self.assertEqual(len(self.app.web.streams), 1)
            self.gate.set()
        await self.wait_for(lambda: not self.app.web.streams)

    async def test_stopping_is_quick_with_open_streams(self):
        await self.login()
        response = await self.http.get(self.base + "/api/stream")
        await response.content.readline()
        async with asyncio.timeout(8):
            await self.app.stop()
        response.close()
        await self.boot()  # for tearDown

    async def test_restart_in_the_middle(self):
        await self.login()
        self.gate.clear()
        await self.submit("Interrupted", *[f"r{i}.pdf" for i in range(12)])
        await self.wait_for(lambda: len(self.app.scheduler._downloading) == 4)
        await self.shutdown()
        self.gate.set()
        await self.boot()
        await self.wait_for(lambda: self.app.scheduler.finished, 20)
        self.assertEqual((await self.app.store.totals())["items"], 12)
        self.assertEqual((await self.app.store.failure_summary())["total"], 0)

    async def test_system_users_logs_backup(self):
        await self.login()
        logging.getLogger("telebatch.test").warning("hello %s", PASSWORD)
        await asyncio.sleep(0.2)
        logs = await self.call("GET", "/api/logs?since=0")
        text = json.dumps(logs)
        self.assertIn("hello", text)
        self.assertNotIn(PASSWORD, text)
        self.assertEqual((await self.call("GET", f"/api/logs?since={logs['last']}"))["entries"], [])
        self.assertIn("hello", await self.call("GET", "/api/logs/download"))
        await self.call("POST", "/api/users", {"id": "42", "note": "Anna"})
        await self.call("POST", "/api/users", {"id": "x"}, status=400)
        await self.submit("B", "a.pdf")
        await self.quiet()
        self.assertGreater((await self.call("POST", "/api/backup"))["size"], 100)
        system = await self.call("GET", "/api/system")
        self.assertEqual(system["users"], [{"id": "42", "note": "Anna"}])
        self.assertEqual(system["backup"]["items"], 1)
        self.assertNotIn(PASSWORD, json.dumps(system))
        await self.call("DELETE", "/api/users/42")
        await self.call("DELETE", "/api/users/42", status=404)

    async def test_variables(self):
        await self.login()
        secret = "web-secret-value-0123456789"
        self.assertEqual((await self.call("GET", "/api/vars"))["entries"], [])
        await self.call("PUT", "/api/vars", {"name": "X", "value": secret}, header=False, status=403)
        made = await self.call("PUT", "/api/vars", {"name": "site token", "value": secret, "new": True, "note": "<b>n</b>",
                                                    "hosts": "https://cdn.example.com/x, example.org", "header": "Authorization:"})
        self.assertEqual(made["name"], "SITE_TOKEN")
        row = made["entries"][0]
        self.assertEqual((row["preview"], row["length"], row["hosts"], row["header"], row["note"], row["set"]),
                         ("••••6789", len(secret), ["cdn.example.com", "example.org"], "Authorization", "<b>n</b>", True))
        problems = (
            ({"name": "SITE_TOKEN", "value": "other-value-1", "new": True}, 409, "exists"),
            ({"name": "SITE_TOKEN", "hosts": "evil.com"}, 400, "Enter the value again"),
            ({"name": "SITE_TOKEN", "value": "", "header": "X-Other"}, 400, "Enter the value again"),
            ({"name": "HDR", "value": "value-1234", "header": "X-A"}, 400, "needed for a header"),
            ({"name": "BAD", "value": 'a"b'}, 400, "Value:"),
            ({"name": "BAD", "value": "value-1234", "hosts": "127.0.0.1"}, 400, "not a domain"),
            ({"name": "1BAD", "value": "value-1234"}, 400, "Name:"),
            ({"value": "value-1234"}, 400, "Name:"),
        )
        for body, status, words in problems:
            self.assertIn(words, (await self.call("PUT", "/api/vars", body, status=status))["error"], body)
        changed = await self.call("PUT", "/api/vars", {"name": "SITE_TOKEN", "value": "", "note": "changed",
                                                       "hosts": "example.org cdn.example.com", "header": "authorization"})
        self.assertEqual(changed["entries"][0]["note"], "changed")
        self.assertEqual(self.app.variables.get(0, "SITE_TOKEN"), secret, "no value: the saved one stays")
        # a link whose host is not listed fails at once and keeps its placeholder
        await self.call("POST", "/api/submit", {"name": "V", "text": f"A: {self.files}/a.pdf?t={{{{ SITE_TOKEN }}}}"})
        await self.quiet()
        failure = (await self.call("GET", "/api/failures"))["failures"][0]
        self.assertEqual(failure["url"], f"{self.files}/a.pdf?t={{{{SITE_TOKEN}}}}")
        self.assertIn("variable SITE_TOKEN may not be sent to this link (its domains: example.org", failure["reason"])
        logging.getLogger("telebatch.test").warning("leaked %s", secret)
        await asyncio.sleep(0.2)
        everything = [await self.call("GET", "/api/vars"), await self.call("GET", "/api/logs?since=0"),
                      await self.call("GET", "/api/failures"), await self.call("GET", "/api/system")]
        self.assertNotIn(secret, json.dumps(everything) + await self.call("GET", "/api/logs/download"))
        self.assertIn("leaked <SITE_TOKEN>", json.dumps(everything[1]))
        # the database does not answer: nothing changes
        real = self.app.store.set

        async def down(*_):
            raise OSError("disk")
        self.app.store.set = down
        try:
            self.assertIn("Nothing was changed", (await self.call("PUT", "/api/vars", {"name": "NEW", "value": "value-1234"},
                                                                  status=503))["error"])
        finally:
            self.app.store.set = real
        self.assertEqual([e["name"] for e in (await self.call("GET", "/api/vars"))["entries"]], ["SITE_TOKEN"])
        await self.call("DELETE", "/api/vars/site_token")
        self.assertEqual((await self.call("DELETE", "/api/vars/SITE_TOKEN", status=404))["error"], "That one is already gone.")
        await self.call("DELETE", "/api/vars/1bad", status=400)
        # a user's own variables go with their access
        await self.call("POST", "/api/users", {"id": "42", "note": "Anna"})
        await self.app.variables.put(42, "MINE", value="mine-value-1234")
        await self.call("DELETE", "/api/users/42")
        self.assertEqual(self.app.variables.count(42), 0)

    # ── live settings ───────────────────────────────────────────────
    async def test_settings_page_changes_live_values(self):
        await self.call("GET", "/settings", status=302)
        await self.login()
        self.assertIn('href="/settings"', await self.call("GET", "/settings"))
        async with self.http.get(self.base + "/static/js/settings.js") as r:
            self.assertEqual(r.status, 200)
        listed = (await self.call("GET", "/api/settings"))["settings"]
        keys = {s["key"] for s in listed}
        self.assertTrue({"heavy_slots", "upload_slots", "job_timeout", "fragment_connections", "log_level", "timezone"} <= keys)
        for env_only in ("allow_private_urls", "trust_proxy", "admin_password", "secret_key", "sudo_ids", "owner_ids",
                         "storage_chat", "mongo_uri", "port", "data_dir", "db_check"):
            self.assertNotIn(env_only, keys)
            r = await self.call("PATCH", "/api/settings", {"key": env_only, "value": 1}, status=404)
            self.assertEqual(r["error"], "Unknown setting.")
        heavy = next(s for s in listed if s["key"] == "heavy_slots")
        self.assertEqual((heavy["value"], heavy["changed"], heavy["env"], heavy["lo"], heavy["hi"], heavy["group"]),
                         (2, False, "HEAVY_SLOTS", 1, 32, "Speed"))

        r = await self.call("PATCH", "/api/settings", {"key": "heavy_slots", "value": 3.0})  # JSON numbers may be 3.0
        self.assertEqual((r["setting"]["value"], r["setting"]["changed"], r["changed"]), (3, True, 1))
        self.assertEqual((self.app.settings.heavy_slots, self.app.scheduler.slots()["heavy"]["limit"]), (3, 3))
        for value, message in ((99, "allowed range is 1 to 32"), (True, "whole number"), (1.5, "whole number"),
                               ("two", "whole number"), ([3], "whole number")):
            r = await self.call("PATCH", "/api/settings", {"key": "heavy_slots", "value": value}, status=400)
            self.assertIn(message, r["error"])
        self.assertEqual((await self.call("PATCH", "/api/settings", {"key": "heavy_slots"}, status=400))["error"],
                         "No value given.")
        for key in ("nope", ["heavy_slots"], None):
            await self.call("PATCH", "/api/settings", {"key": key, "value": 1}, status=404)
        await self.call("PATCH", "/api/settings", {"key": "heavy_slots", "value": 4}, header=False, status=403)
        self.assertEqual(self.app.settings.heavy_slots, 3, "nothing refused was applied")
        await self.call("PATCH", "/api/settings", {"key": "job_timeout", "value": "45"})
        self.assertEqual(self.app.settings.job_timeout, 45 * 60, "minutes on the page, seconds in the code")

        system = await self.call("GET", "/api/system")
        self.assertEqual((system["settings"]["heavy_slots"], sorted(system["changed"])), (3, ["heavy_slots", "job_timeout"]))
        self.assertEqual((system["shown"]["backup_hours"], system["shown"]["job_timeout"]), ("24 h", "45 min"))

        # Stored: a restart keeps it, and "Back to default" is a tombstone.
        await self.shutdown()
        await self.boot()
        await self.login()
        self.assertEqual(self.app.settings.heavy_slots, 3)
        r = await self.call("PATCH", "/api/settings", {"key": "heavy_slots", "reset": True})
        self.assertEqual((r["setting"]["value"], r["setting"]["changed"], r["changed"]), (2, False, 1))
        row = await self.app.db.row("SELECT deleted FROM kv WHERE id = ?", (KV_PREFIX + "heavy_slots",))
        self.assertEqual(row["deleted"], 1)

        # The database does not answer: refused, and nothing changed.
        with mock.patch.object(self.app.store, "set", mock.AsyncMock(side_effect=sqlite3.OperationalError("disk I/O"))):
            r = await self.call("PATCH", "/api/settings", {"key": "attempts", "value": 3}, status=503)
        self.assertIn("Not saved", r["error"])
        self.assertNotIn("disk", r["error"])
        self.assertFalse(self.app.live.is_changed("attempts"))
        self.assertEqual(self.app.settings.attempts, 1)

    async def test_live_log_level_and_zone(self):
        self.addCleanup(clock.set_zone, "UTC")
        await self.login()
        root = logging.getLogger()
        self.assertEqual(root.level, logging.WARNING)
        await self.call("PATCH", "/api/settings", {"key": "log_level", "value": "DEBUG"})
        self.assertEqual(root.level, logging.DEBUG)
        await self.call("PATCH", "/api/settings", {"key": "log_level", "value": "debug"}, status=400)
        await self.call("PATCH", "/api/settings", {"key": "log_level", "reset": True})
        self.assertEqual(root.level, logging.WARNING)

        r = await self.call("PATCH", "/api/settings", {"key": "timezone", "value": " Asia/Kolkata "})
        self.assertEqual((r["setting"]["value"], r["clock"]["zone"], r["clock"]["label"]), ("Asia/Kolkata", "Asia/Kolkata", "IST"))
        self.assertIn('<meta name="tz" content="Asia/Kolkata" data-label="IST">', await self.call("GET", "/queue"))
        self.assertIn("unknown time zone", (await self.call("PATCH", "/api/settings", {"key": "timezone", "value": "IST"},
                                                            status=400))["error"])
        self.assertEqual(clock.name(), "Asia/Kolkata")
        await self.shutdown()
        clock.set_zone("UTC")
        await self.boot()
        self.assertEqual(clock.name(), "Asia/Kolkata", "a stored zone applies at the start")
        await self.login()
        await self.call("PATCH", "/api/settings", {"key": "timezone", "reset": True})
        self.assertEqual(clock.name(), "UTC")

    async def test_bot_only_settings_stay_off_the_dashboard(self):
        await self.login()
        hidden = Setting("helpers", "Helpers", "Access", "ids", [], web=False)
        live = LiveSettings([*live_specs(self.app.env), hidden])
        live.attach_store(lambda: self.app.store.items(KV_PREFIX, strip=True),
                          lambda key, value: self.app.store.set(KV_PREFIX + key, value),
                          lambda key: self.app.store.unset(KV_PREFIX + key))
        await live.set("helpers", "5 6")
        self.app.live = live
        self.assertNotIn("helpers", [s["key"] for s in (await self.call("GET", "/api/settings"))["settings"]])
        for change in ({"key": "helpers", "value": "7"}, {"key": "helpers", "reset": True}):
            self.assertEqual((await self.call("PATCH", "/api/settings", change, status=404))["error"], "Unknown setting.")
        self.assertEqual(live.get("helpers"), [5, 6])
        system = await self.call("GET", "/api/system")
        self.assertNotIn("helpers", system["shown"])
        self.assertNotIn("helpers", system["changed"])

    async def test_cookie_jar(self):
        await self.login()
        state = await self.call("GET", "/api/cookies")
        self.assertEqual((state["set"], state["valid"], state["rejected_at"]), (False, False, None))
        self.assertEqual(set(state["tools"]), {"yt_dlp", "ejs", "js"})
        await self.call("DELETE", "/api/cookies", status=404)
        for body, status in (({}, 400), ({"text": 5}, 400), ({"text": "  "}, 400), ({"text": "hello"}, 400),
                             ({"text": "x" * (1024 * 1024 + 1)}, 413)):
            self.assertFalse((await self.call("PUT", "/api/cookies", body, status=status))["ok"])
        async with self.http.put(self.base + "/api/cookies", data=b"x" * (3 * 1024 * 1024 + 1),
                                 headers={"X-Requested-With": "telebatch", "Content-Type": "application/json"}) as r:
            self.assertEqual(r.status, 413, "refused before it is read")
        expiry = int(time.time()) + 10 * 86400 + 3600
        jar = (f"\ufeff.youtube.com TRUE / TRUE {expiry} SID topsecret-value\r\n"
               ".example.org\tTRUE\t/\tFALSE\t0\ttheme\tdark-secret\r\n")
        state = await self.call("PUT", "/api/cookies", {"text": jar})
        self.assertEqual({k: state[k] for k in ("set", "valid", "total", "youtube", "login", "expires_at", "days_left")},
                         {"set": True, "valid": True, "total": 2, "youtube": 1, "login": 1, "expires_at": expiry,
                          "days_left": 10})
        system = await self.call("GET", "/api/system")
        self.assertEqual((system["cookies"]["total"], set(system["tools"])), (2, {"yt_dlp", "ejs", "js"}))
        logs = await self.call("GET", "/api/logs?since=0")
        for answer in (state, system, logs, await self.call("GET", "/api/cookies")):
            self.assertNotIn("secret", json.dumps(answer), "never a value")
        stored = await self.app.store.get("secret:cookies")
        self.assertTrue(stored.startswith("# Netscape HTTP Cookie File\n"), "cleaned before it was saved")
        self.assertIn(".youtube.com\tTRUE\t/\tTRUE", stored)
        self.assertFalse((await self.call("DELETE", "/api/cookies"))["set"])
        self.assertIsNone(await self.app.store.get("secret:cookies"))

    async def test_holds_are_shown(self):
        await self.login()
        scheduler = self.app.scheduler
        self.assertEqual((await self.call("GET", "/api/status"))["holds"], [])
        scheduler.holds.refused("youtube", 1, 600)
        status = await self.call("GET", "/api/status")
        self.assertEqual([(h["key"], h["site"], h["held"], h["streak"]) for h in status["holds"]], [("youtube", "youtube", 0, 1)])
        self.assertTrue(590 < status["holds"][0]["left"] <= 600)
        self.assertGreater(status["holds"][0]["until"], time.time())

    async def test_watermark_settings(self):
        await self.login()
        got = await self.call("GET", "/api/postprocess")
        by = {o["key"]: o for o in got["options"]}
        self.assertEqual((by["pdf_mark_enabled"]["value"], by["pdf_mark_text"]["value"]), (False, ""))
        self.assertEqual(by["pdf_mark_style"]["choices"], list(pdfmark.STYLES))
        self.assertEqual((by["pdf_mark_opacity"]["lo"], by["pdf_mark_opacity"]["hi"]), (3, 100))
        self.assertEqual(got["colors"]["red"], [0.8, 0.05, 0.05])
        self.assertEqual(got["processors"], ["pdf-watermark"])
        for change, why in (({"pdf_mark_text": "हिंदी"}, "Latin letters"), ({"pdf_mark_text": "x" * 81}, "80"),
                            ({"pdf_mark_text": "two\nlines"}, "line breaks"), ({"pdf_mark_text": 5}, "text is needed"),
                            ({"pdf_mark_opacity": 101}, "3 to 100"), ({"pdf_mark_opacity": 1.5}, "whole number"),
                            ({"pdf_mark_size": True}, "whole number"), ({"pdf_mark_size": 20}, "25 to 200"),
                            ({"pdf_mark_style": "sideways"}, "choose one of"), ({"pdf_mark_color": ["red"]}, "choose one of"),
                            ({"pdf_mark_enabled": "maybe"}, "on or off"), ({}, "Nothing to change"),
                            ({"pdf_mark_opacity": 50, "pdf_mark_style": "sideways"}, "choose one of")):
            self.assertIn(why, (await self.call("PUT", "/api/postprocess", change, status=400))["error"], change)
        self.assertEqual(await self.call("PUT", "/api/postprocess", {"<b>x</b>": 1}, status=404),
                         {"ok": False, "error": "Unknown setting."})
        await self.call("PUT", "/api/postprocess", {"pdf_mark_enabled": True}, header=False, status=403)
        again = {o["key"]: o for o in (await self.call("GET", "/api/postprocess"))["options"]}
        self.assertFalse(any(o["changed"] for o in again.values()), "a refused request stores nothing, not even its good half")

        saved = await self.call("PUT", "/api/postprocess", {"pdf_mark_enabled": True, "pdf_mark_text": "  <Library> & co  ",
                                                            "pdf_mark_opacity": "40%", "pdf_mark_style": "Tiled"})
        by = {o["key"]: o for o in saved["options"]}
        self.assertEqual([by[k]["value"] for k in ("pdf_mark_enabled", "pdf_mark_text", "pdf_mark_opacity", "pdf_mark_style")],
                         [True, "<Library> & co", 40, "tiled"])
        self.assertTrue(by["pdf_mark_text"]["changed"] and not by["pdf_mark_size"]["changed"])
        await self.shutdown()
        await self.boot()  # a change survives a restart
        await self.login()
        by = {o["key"]: o for o in (await self.call("GET", "/api/postprocess"))["options"]}
        self.assertEqual((by["pdf_mark_text"]["value"], by["pdf_mark_opacity"]["value"]), ("<Library> & co", 40))
        await self.call("PUT", "/api/postprocess", {"pdf_mark_opacity": None})  # back to the environment's value
        by = {o["key"]: o for o in (await self.call("GET", "/api/postprocess"))["options"]}
        self.assertEqual((by["pdf_mark_opacity"]["value"], by["pdf_mark_opacity"]["changed"]), (20, False))
        # The same live settings as the Settings page and /control: one store, one set of values.
        listed = {s["key"]: s for s in (await self.call("GET", "/api/settings"))["settings"]}
        self.assertEqual((listed["pdf_mark_text"]["value"], listed["pdf_mark_text"]["group"]), ("<Library> & co", "PDF watermark"))
        self.assertIn("process_slots", listed)
        await self.call("PATCH", "/api/settings", {"key": "pdf_mark_size", "value": 150})
        by = {o["key"]: o for o in (await self.call("GET", "/api/postprocess"))["options"]}
        self.assertEqual((by["pdf_mark_size"]["value"], self.app.settings.pdf_mark_size), (150, 150))
        with mock.patch.object(self.app.store, "set", mock.AsyncMock(side_effect=sqlite3.OperationalError("disk I/O"))):
            r = await self.call("PUT", "/api/postprocess", {"pdf_mark_size": 175}, status=503)
        self.assertIn("Not saved", r["error"])
        self.assertEqual(self.app.settings.pdf_mark_size, 150, "nothing changed")

        if not pdfmark.available():
            return
        await self.submit("Notes", "real.pdf", "fake.pdf")
        await self.quiet()
        stored = {p.name.split(".")[0]: p.read_bytes() for p in (self.app.settings.data_dir / "storage").rglob("*.pdf")}
        self.assertIn(b"/TbMark", stored["real"], "marked on the way through")
        self.assertEqual(stored["fake"], b"%PDF " + b"/fake.pdf" * 50, "unreadable: uploaded as it came")
        self.assertEqual((await self.call("GET", "/api/status"))["finished"][0]["counts"], {"uploaded": 2})

    async def test_odd_input(self):
        await self.login()
        for body in ({}, {"text": "no links"}, {"text": "a: https://x/y", "quality": "9999"}):
            self.assertFalse((await self.call("POST", "/api/submit", body, status=400))["ok"])
        await self.call("GET", "/api/batches?offset=-5&limit=abc&order=x%27;drop")
        await self.call("GET", "/api/failures?q=%25&reason='")
        await self.call("GET", "/api/nope", status=404)
        async with self.http.post(self.base + "/api/submit", data=b"{not json", headers={"X-Requested-With": "telebatch"}) as r:
            self.assertEqual(r.status, 400)

    # ── the library file ────────────────────────────────────────────
    async def test_a_damaged_library_is_repaired_at_start(self):
        await fill(self.app, 3000)
        path = self.app.settings.db_path
        await self.shutdown()
        damage(path)
        await self.boot()
        await self.login()
        system = await self.call("GET", "/api/system")
        self.assertEqual(system["database"]["state"], "ok")
        self.assertIn("rows copied into a fresh file", system["database"]["last_repair"]["note"])
        self.assertEqual(system["totals"]["items"], 3000)
        self.assertGreater(await self.app.db.value("SELECT COUNT(*) FROM files"), 2500)
        self.assertTrue([p for p in path.parent.iterdir() if p.name.startswith("telebatch.db.damaged-")],
                        "the damaged file is kept")
        self.assertEqual((await self.call("GET", "/health"))["database"], "ok")

    async def test_a_bad_backup_never_stops_the_start(self):
        await self.login()
        await fill(self.app, 3000)
        await self.call("POST", "/api/backup")
        data = self.app.settings.data_dir
        [packed] = (data / "storage" / "backups").glob("*.db.gz")
        await self.shutdown()

        def new_disk(backup: bytes):
            for old in data.glob("telebatch.db*"):
                old.unlink()
            packed.write_bytes(gzip.compress(backup))
        plain = self.folder / "plain.db"
        plain.write_bytes(gzip.decompress(packed.read_bytes()))
        damage(plain)
        new_disk(plain.read_bytes())
        await self.boot()  # damaged: what can be read is restored
        await self.login()
        system = await self.call("GET", "/api/system")
        self.assertIn("The restored backup was damaged", system["database"]["last_repair"]["note"])
        self.assertEqual((system["database"]["restore_pending"], system["totals"]["items"]), ("", 3000))
        await self.shutdown()

        new_disk(b"SQLite format 3\x00" + b"\xff" * 9000)
        await self.boot()  # unusable: an empty library, and the boot goes on
        await self.login()
        database = (await self.call("GET", "/api/system"))["database"]
        self.assertIn("can't be read", database["restore_pending"])
        self.assertEqual(await self.app.db.value("SELECT COUNT(*) FROM files"), 0)
        self.assertEqual(len(list(data.glob("restore-failed-*.db.gz"))), 1, "the backup is kept")
        self.assertIn("did not work", (await self.call("POST", "/api/backup", status=400))["error"])
        await self.call("POST", "/api/backup", {"force": True})
        self.assertEqual((await self.call("GET", "/api/system"))["database"]["restore_pending"], "")

    async def test_a_library_that_is_not_open_answers_503(self):
        await self.login()

        async def loading():
            raise NotReady(STARTING)
        self.app.store.totals = loading
        self.assertIn("still loading", (await self.call("GET", "/api/system", status=503))["error"])
        del self.app.store.totals
