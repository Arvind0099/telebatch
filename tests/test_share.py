"""Shared links, Clear per user and the dashboard's chart data, through the
real web server in demo mode."""
import asyncio
import base64
import hashlib
import logging
import re
import time
from dataclasses import replace
from unittest import mock

import aiohttp
from aiohttp import web

from telebatch.app import App
from telebatch.config import Settings
from telebatch.core.models import Item
from telebatch.utils import clock
from telebatch.web import share
from tests.helpers import CoreTest

PASSWORD = "correct horse"
EVIL = "<script>alert(1)</script>"


class ShareTest(CoreTest):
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
        await self.boot()

    async def boot(self, **changes):
        settings = replace(Settings.from_env({}, demo=True), data_dir=self.folder / "data", port=0, host="127.0.0.1",
                           plugins_dir=self.folder / "none", admin_password=PASSWORD, attempts=1, log_level="INFO",
                           owner_ids=(5,), **changes)
        self.app = App(settings)
        await self.app.start()
        self.base = f"http://127.0.0.1:{self.app.web.port}"
        self.http = aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True))
        async with self.http.post(self.base + "/login", data={"user": "admin", "password": PASSWORD}) as r:
            self.assertEqual(r.status, 200)

    async def shutdown(self):
        await self.http.close()
        await self.app.stop()
        logging.getLogger().handlers[:] = self.handlers

    async def asyncTearDown(self):
        await self.shutdown()
        await self.file_runner.cleanup()

    async def serve(self, request):
        await self.gate.wait()
        if "missing" in request.path:
            return web.Response(status=404)
        return web.Response(body=b"%PDF " + request.path.encode() * 50, content_type="application/pdf")

    async def call(self, method, path, body=None, status=200, header=True):
        async with self.http.request(method, self.base + path, json=body, allow_redirects=False,
                                     headers={"X-Requested-With": "telebatch"} if header else {}) as r:
            self.assertEqual(r.status, status, f"{method} {path}: {await r.text()}")
            return await r.json() if r.content_type == "application/json" else await r.text()

    async def submit(self, name, *files):
        text = "\n".join(f"{f}: {self.files}/{f}?token=s3cr3t" for f in files)
        return await self.call("POST", "/api/submit", {"name": name, "text": text})

    async def quiet(self):
        await self.wait_for(lambda: not self.app.scheduler.runs and not self.app.scheduler._background, 20)

    async def share(self, kind, status=200, **body):
        return await self.call("POST", "/api/share", {"kind": kind, **body}, status=status)

    async def open(self, url, status=200, **headers):
        """As a stranger: no cookie."""
        async with aiohttp.ClientSession() as stranger, stranger.get(url, headers=headers) as r:
            self.assertEqual(r.status, status, url)
            return r, await r.text()

    # ── shared links ────────────────────────────────────────────────
    async def test_every_page_can_be_shared(self):
        await self.submit(EVIL, "a.pdf", "b.pdf", "missing.pdf")
        await self.quiet()
        batch = (await self.call("GET", "/api/batches"))["batches"][0]
        failure = (await self.call("GET", "/api/failures"))["failures"][0]
        logging.getLogger("telebatch.test").warning("see %s/x?token=s3cr3t", self.files)
        await asyncio.sleep(0.2)
        self.gate.clear()
        await self.submit("Running", "slow.pdf")
        await self.wait_for(lambda: self.app.scheduler._downloading)
        for kind, params in (("queue", {}), ("library", {}), ("batch", {"id": batch["id"]}), ("failures", {}),
                             ("failure", {"id": failure["id"]}), ("logs", {}), ("history", {}), ("system", {})):
            made = await self.share(kind, params=params, links=True)
            self.assertRegex(made["live"], r"^http://127\.0\.0\.1:\d+/s/[A-Za-z0-9_-]{24}$", kind)
            self.assertTrue(made["local"], "a link only this machine can open says so")
            r, page = await self.open(made["live"])
            self.assertEqual(r.headers["Content-Type"], "text/html; charset=utf-8")
            self.assertNotIn(EVIL, page, kind)
            self.assertNotIn(PASSWORD, page, kind)
            _, text = await self.open(made["text"])
            self.assertNotIn(PASSWORD, text, kind)
            if kind in ("queue", "logs", "system", "library", "history"):  # never source links
                self.assertNotIn("s3cr3t", page + text, kind)
        self.gate.set()

    async def test_page_headers_and_script_hash(self):
        await self.submit("A", "a.pdf")
        await self.quiet()
        made = await self.share("library")
        r, page = await self.open(made["live"])
        csp = r.headers["Content-Security-Policy"]
        self.assertIn("sandbox allow-scripts", csp)
        self.assertIn("default-src 'none'", csp)
        script = re.search(r"<script>(.*?)</script>", page, re.S).group(1)
        digest = "sha256-" + base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
        self.assertIn(f"script-src '{digest}'", csp)
        for name, value in (("X-Robots-Tag", "noindex, nofollow"), ("Referrer-Policy", "no-referrer"),
                            ("Cache-Control", "no-store"), ("X-Frame-Options", "DENY"), ("X-Content-Type-Options", "nosniff")):
            self.assertEqual(r.headers[name], value)
        self.assertEqual(r.headers["Content-Encoding"], "gzip", "the stored bytes, as they are")
        async with aiohttp.ClientSession(auto_decompress=False) as plain:
            async with plain.get(made["live"], headers={"Accept-Encoding": "identity"}) as r2:
                self.assertNotIn("Content-Encoding", r2.headers)
                self.assertEqual((await r2.read()).decode(), page)
        r, text = await self.open(made["text"] + "?download=1")
        self.assertIn("attachment", r.headers["Content-Disposition"])
        self.assertTrue(r.headers["Content-Type"].startswith("text/plain"))
        self.assertIn("A — 1 file(s)", text)

    async def test_links_only_when_asked(self):
        await self.submit("Links", "a.pdf", "missing.pdf")
        await self.quiet()
        batch = (await self.call("GET", "/api/batches"))["batches"][0]
        failure = (await self.call("GET", "/api/failures"))["failures"][0]
        for kind, params in (("batch", {"id": batch["id"]}), ("failures", {}), ("failure", {"id": failure["id"]})):
            without = await self.share(kind, params=params)
            content = (await self.open(without["live"]))[1] + (await self.open(without["text"]))[1]
            self.assertNotIn(self.files, content, kind)
            self.assertNotIn("s3cr3t", content, kind)
            made = await self.share(kind, params=params, links=True)
            content = (await self.open(made["live"]))[1] + (await self.open(made["text"]))[1]
            self.assertIn(self.files, content, kind)
        made = await self.share("batch", params={"id": batch["id"]}, links=True)
        self.assertEqual((await self.open(made["text"]))[1], f"a.pdf: {self.files}/a.pdf?token=s3cr3t\n",
                         "a batch file the bot reads again")

    async def test_expiry_revoke_and_mistakes(self):
        await self.submit("A", "a.pdf")
        await self.quiet()
        made = await self.share("library", expires="1h")
        self.assertAlmostEqual(made["expires_at"], time.time() + 3600, delta=30)
        self.assertEqual((await self.share("library"))["expires"], "7d", "SHARE_EXPIRY")
        self.assertEqual((await self.share("logs"))["expires"], "24h", "a log is shared for a day")
        self.assertEqual((await self.share("library", expires="never"))["expires"], "7d")
        listed = (await self.call("GET", "/api/shares"))["shares"]
        self.assertEqual(len(listed), 4)
        self.assertNotIn("html", listed[0])
        self.assertNotIn(made["live"].rsplit("/", 1)[1], str(listed), "the token is never stored")
        await self.app.db.write(lambda c: c.execute("UPDATE shares SET expires_at = 5 WHERE id = ?", (made["id"],)) and None)
        _, page = await self.open(made["live"], 410)
        self.assertIn("expired", page)
        other = listed[0]["id"]
        await self.call("DELETE", f"/api/shares/{other}")
        await self.call("DELETE", f"/api/shares/{other}", status=404)
        await self.call("DELETE", "/api/shares/nonsense", status=404)
        r, page = await self.open(f"{self.base}/s/{'x' * 24}", 404)
        self.assertIn("revoked", page)
        self.assertIn("sandbox", r.headers["Content-Security-Policy"])
        await self.open(f"{self.base}/s/short", 404)
        await self.open(f"{self.base}/s/{'y' * 30}.txt", 404)
        for body, status in (({"kind": "nope"}, 404), ({"kind": "library", "params": [1]}, 400),
                             ({"kind": "batch", "params": {"id": "x"}}, 400), ({"kind": "failure", "params": {}}, 400)):
            self.assertFalse((await self.call("POST", "/api/share", body, status=status))["ok"])
        self.assertEqual((await self.share("queue", status=400))["error"], "Nothing is running.")
        await self.call("POST", "/api/share", {"kind": "library"}, status=403, header=False)
        await self.http.post(self.base + "/logout", headers={"X-Requested-With": "telebatch"})
        await self.call("POST", "/api/share", {"kind": "library"}, status=401)

    async def test_a_broken_builder_answers_with_a_message(self):
        async def broken(s):
            raise TypeError("unexpected argument")
        with mock.patch.dict(share.BUILDERS, {"library": broken}), self.assertLogs("telebatch.web", "ERROR"):
            answer = await self.share("library", status=500)
        self.assertEqual(answer["error"], "That page could not be made (TypeError). The details are in the log.")

    async def test_too_big_and_switched_off(self):
        for n in range(3000):
            self.app.logs.ring.entries.append({"n": n, "t": time.time(), "level": "INFO", "src": "x", "msg": "some words " * 100})
        self.assertIn("too much", (await self.share("logs", status=413))["error"])
        made = await self.share("logs", params={"q": "nothing like this"}, status=400)
        self.assertEqual(made["error"], "No log line matches.")
        await self.shutdown()
        await self.boot(share_links=False)
        self.assertIn("off", (await self.share("logs", status=409))["error"])
        self.assertIn('<meta name="share" content="off" data-expiry="7d">', await self.call("GET", "/queue"))
        async with aiohttp.ClientSession() as stranger, stranger.get(f"{self.base}/s/{'z' * 24}") as r:
            self.assertEqual(r.status, 404)

    async def test_variable_values_are_masked(self):
        # The one masker (utils/masking.mask): deployment secrets AND the
        # variables' values, also in text people typed (a batch name).
        secret = "shared-page-secret-0123456789"
        await self.call("PUT", "/api/vars", {"name": "SITE_TOKEN", "value": secret, "new": True, "hosts": "example.org"})
        await self.submit(f"Notes {secret}", "a.pdf")
        await self.quiet()
        made = await self.share("library")
        content = (await self.open(made["live"]))[1] + (await self.open(made["text"]))[1]
        self.assertNotIn(secret, content)
        self.assertIn("Notes &lt;SITE_TOKEN&gt;", content)

    async def test_share_settings_are_live(self):
        await self.submit("A", "a.pdf")
        await self.quiet()
        await self.call("PATCH", "/api/settings", {"key": "share_expiry", "value": "1h"})
        self.assertEqual((await self.share("library"))["expires"], "1h", "read when a link is made")
        self.assertEqual((await self.call("GET", "/api/system"))["share"]["expiry"], "1h")
        self.assertIn('data-expiry="1h"', await self.call("GET", "/queue"))
        await self.call("PATCH", "/api/settings", {"key": "share_max_mb", "value": 9}, status=400)
        await self.call("PATCH", "/api/settings", {"key": "share_links", "value": False}, status=404)  # env-only
        await self.call("PATCH", "/api/settings", {"key": "share_max_mb", "value": 1})
        for n in range(3000):
            self.app.logs.ring.entries.append({"n": n, "t": time.time(), "level": "INFO", "src": "x", "msg": "word " * 100})
        self.assertIn("too much", (await self.share("logs", status=413))["error"])

    async def test_names_not_ids(self):
        await self.submit("Mine", "missing.pdf")  # the dashboard submits as the first owner (id 5)
        await self.quiet()
        made = await self.share("failures")
        _, page = await self.open(made["live"])
        self.assertIn('data-label="User">owner</td>', page)

    # ── clear per user ──────────────────────────────────────────────
    async def test_clear_failures_and_history(self):
        await self.call("POST", "/api/users", {"id": "42", "note": "Anna"})
        for user, name in ((5, "O1"), (42, "A1"), (42, "A2")):
            await self.app.scheduler.submit(user, name, [_item(f"{self.files}/missing-{name}.pdf")])
        await self.quiet()
        counts = await self.call("GET", "/api/clear?what=failures")
        self.assertEqual(counts["total"], 3)
        self.assertEqual(counts["users"], [{"user_id": "42", "name": "Anna", "count": 2},
                                           {"user_id": "5", "name": "owner", "count": 1}])
        self.assertEqual((await self.call("POST", "/api/clear", {"what": "failures", "user_id": "42"}))["removed"], 2)
        self.assertEqual((await self.call("GET", "/api/failures"))["total"], 1)
        self.assertEqual((await self.call("GET", "/api/clear?what=history"))["total"], 3)
        self.assertEqual((await self.call("POST", "/api/clear", {"what": "history", "user_id": None}))["removed"], 3)
        self.assertEqual((await self.call("GET", "/api/history"))["events"], [])
        await self.call("POST", "/api/clear", {"what": "history", "user_id": "x"}, status=400)
        await self.call("POST", "/api/clear", {"what": "files"}, status=400)
        await self.call("GET", "/api/clear?what=files", status=400)
        self.assertEqual((await self.call("POST", "/api/clear", {"what": "failures", "user_id": "all"}))["removed"], 1)

    async def test_clear_the_queue(self):
        self.gate.clear()
        await self.app.scheduler.submit(42, "Slow", [_item(f"{self.files}/s{i}.pdf", i) for i in range(1, 8)])
        await self.wait_for(lambda: self.app.scheduler._downloading)
        # what an earlier run left for /resume
        await self.app.db.write(lambda c: c.execute(
            "INSERT INTO queue (id, user_id, batch_id, batch_name, position, payload, updated_at) "
            "VALUES ('old1', 42, 'b', 'Old', 1, '{}', 1), ('old2', 9, 'b', 'Old', 2, '{}', 1)") and None)
        counts = await self.call("GET", "/api/clear?what=queue")
        self.assertEqual({u["user_id"]: u["count"] for u in counts["users"]}, {"42": 8, "9": 1})
        self.assertEqual((await self.call("POST", "/api/clear", {"what": "queue", "user_id": "42"}))["removed"], 8)
        self.gate.set()
        await self.quiet()
        history = (await self.call("GET", "/api/history"))["events"]
        self.assertEqual({e["outcome"] for e in history}, {"cancelled"})
        self.assertEqual([r["id"] for r in await self.app.db.rows("SELECT id FROM queue")], ["old2"])
        self.assertEqual((await self.call("POST", "/api/clear", {"what": "queue"}))["removed"], 1)

    async def test_clear_the_log(self):
        logging.getLogger("telebatch.test").warning("something to clear")
        await asyncio.sleep(0.3)
        counts = await self.call("GET", "/api/clear?what=logs")
        self.assertGreater(counts["total"], 0)
        self.assertEqual(counts["users"], [])
        await self.call("POST", "/api/clear", {"what": "logs", "user_id": "5"}, status=400)
        before = (await self.call("GET", "/api/logs?since=0"))["last"]
        await self.call("POST", "/api/clear", {"what": "logs"})
        await asyncio.sleep(0.3)
        left = [e["msg"] for e in (await self.call("GET", "/api/logs?since=0"))["entries"]]
        self.assertFalse([m for m in left if "something to clear" in m], left)
        logging.getLogger("telebatch.test").warning("after")
        await asyncio.sleep(0.3)
        after = await self.call("GET", f"/api/logs?since={before}")
        self.assertGreater(after["last"], before, "the numbering goes on")
        self.assertIn("after", [e["msg"] for e in after["entries"]])
        self.assertNotIn("something to clear", await self.call("GET", "/api/logs/download"))

    # ── chart data ──────────────────────────────────────────────────
    async def test_failures_by_kind_and_system(self):
        await self.submit("K", "missing.pdf", "a.pdf")
        await self.quiet()
        found = await self.call("GET", "/api/failures?kind=missing")
        self.assertEqual((found["total"], found["failures"][0]["kind"]), (1, "missing"))
        self.assertEqual((await self.call("GET", "/api/failures?kind=network"))["total"], 0)
        self.assertEqual((await self.call("GET", "/api/failures?kind=nonsense"))["total"], 1, "an unknown kind is no filter")
        summary = found["summary"]
        self.assertEqual(summary["days"][-1]["count"], 1)
        self.assertEqual(summary["batches"], [{"batch": "K", "count": 1}])
        self.assertEqual(summary["stages"], {"download": 1})
        info = await self.call("GET", "/api/system")
        self.assertEqual(info["share"], {"on": True, "active": 0, "expiry": "7d"})
        self.assertIn("work_mb", info["system"])
        self.assertIsNone(info["system"]["restart"])
        await self.shutdown()
        await self.boot(dyno="web.1")
        restart = (await self.call("GET", "/api/system"))["system"]["restart"]
        self.assertEqual((restart["dyno"], restart["latest"] - restart["earliest"]), ("web.1", 216 * 60))
        self.addCleanup(clock.set_zone, "UTC")


def _item(url, position=1):
    return Item(position, url.rsplit("/", 1)[1], url)
