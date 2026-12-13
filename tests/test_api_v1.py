"""The batch API for programs (/api/v1) and its keys, driven through the
real web server in demo mode."""
import asyncio
import hashlib
import json
import logging
import re
import sqlite3
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

import aiohttp
from aiohttp import web

from telebatch.app import App
from telebatch.config import Settings
from telebatch.core import apibatches
from telebatch.core.models import Job, Lane, Run, State
from telebatch.db.apitables import ApiTables
from telebatch.db.sqlite import STARTING, NotReady
from tests.helpers import CoreTest

ISO = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

PASSWORD = "correct horse"


class ApiTest(CoreTest):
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
                           **changes)
        self.app = App(settings)
        await self.app.start()
        async with asyncio.timeout(10):
            await self.app.resumed.wait()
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

    async def dash(self, method, path, body=None, status=200):
        """The dashboard: session cookie and the custom header."""
        async with self.http.request(method, self.base + path, json=body,
                                     headers={"X-Requested-With": "telebatch"}) as r:
            self.assertEqual(r.status, status, f"{method} {path}: {await r.text()}")
            return await r.json()

    async def v1(self, method, path, key=None, body=None, status=200, headers=None, data=None, session=None):
        """A program: only its key, no cookie needed, no custom header."""
        sent = dict(headers or {})
        if key:
            sent["Authorization"] = f"Bearer {key}"
        async with (session or self.http).request(method, self.base + path, json=body, data=data, headers=sent,
                                                  allow_redirects=False) as r:
            text = await r.text()
            self.assertEqual(r.status, status, f"{method} {path}: {text}")
            self.answer = r
            return json.loads(text) if text else {}

    async def make_key(self, name="Script", user_id=None):
        return (await self.dash("POST", "/api/keys", {"name": name, **({"user_id": user_id} if user_id else {})}))["key"]

    def links(self, *names):
        return [f"{self.files}/{n}" for n in names]

    async def until(self, key, batch_id, *states, timeout=20):
        async with asyncio.timeout(timeout):
            while True:
                batch = (await self.v1("GET", f"/api/v1/batches/{batch_id}", key))["batch"]
                if batch["state"] in states:
                    return batch
                await asyncio.sleep(0.02)

    async def quiet(self):
        await self.wait_for(lambda: not self.app.scheduler.runs and not self.app.scheduler._background, 20)

    # ── keys ────────────────────────────────────────────────────────
    async def test_a_key_is_shown_once_and_stored_hashed(self):
        made = await self.dash("POST", "/api/keys", {"name": "  Nightly \n sync "})
        key = made["key"]
        self.assertRegex(key, r"^tbk_[A-Za-z0-9_-]{43}$")
        self.assertEqual((made["entry"]["name"], made["entry"]["hint"]), ("Nightly sync", key[:8] + "…"))
        digest = hashlib.sha256(key.encode()).hexdigest()
        listing = await self.dash("GET", "/api/keys")
        self.assertEqual([k["name"] for k in listing["keys"]], ["Nightly sync"])
        self.assertEqual(listing["keys"][0]["user"], "Dashboard user (demo)")
        self.assertEqual(listing["users"], [{"id": "0", "label": "Dashboard user (demo)"}])
        for text in (json.dumps(listing), json.dumps(await self.dash("GET", "/api/system"))):
            self.assertNotIn(key, text)
            self.assertNotIn(digest, text)
        stored = await self.app.db.rows("SELECT * FROM api_keys")
        self.assertEqual(stored[0]["digest"], digest)
        self.assertNotIn(key, json.dumps(stored))

        for body, why in (({"name": ""}, "name"), ({"name": "NIGHTLY sync"}, "exists"), ({"name": "x" * 61}, "long"),
                          ({"name": "b", "user_id": "999"}, "no access"), ({"name": "b", "user_id": "x"}, "no access"),
                          ({"name": "tab\x00"}, "name")):
            self.assertIn(why, (await self.dash("POST", "/api/keys", body, status=400))["error"])
        for n in range(19):
            await self.make_key(f"key {n}")
        self.assertIn("At most 20", (await self.dash("POST", "/api/keys", {"name": "one more"}, status=400))["error"])
        self.assertEqual((await self.dash("GET", "/api/system"))["api"], {"enabled": True, "keys": 20, "open": 0})

        await asyncio.sleep(0.3)  # the log is written on its own thread
        log = await asyncio.to_thread(self.app.logs.path.read_text, "utf-8")
        self.assertIn("API key made: Nightly sync (acts as 0)", log)
        for secret in (key, digest, key[:8]):
            self.assertNotIn(secret, log)
            self.assertNotIn(secret, json.dumps(list(self.app.logs.ring.entries)))

        await self.dash("DELETE", f"/api/keys/{made['entry']['id']}")
        await self.dash("DELETE", f"/api/keys/{made['entry']['id']}", status=404)
        row = await self.app.db.row("SELECT deleted, digest FROM api_keys WHERE id = ?", (made["entry"]["id"],))
        self.assertEqual((row["deleted"], row["digest"]), (1, ""), "a mark, and nothing left to match")

    async def test_only_a_key_in_a_header_opens_v1(self):
        key = await self.make_key()
        await self.v1("GET", "/api/v1/me", status=401)  # the dashboard cookie is there, and ignored
        self.assertEqual(self.answer.headers["WWW-Authenticate"], 'Bearer realm="telebatch"')
        for wrong in ("tbk_" + "A" * 43, "nonsense", key[:-1], key + "x"):
            self.assertIn("valid API key", (await self.v1("GET", "/api/v1/me", wrong, status=401))["error"])
        self.assertIn("header", (await self.v1("GET", f"/api/v1/me?api_key={key}", key, status=400))["error"])
        await self.v1("GET", f"/api/v1/me?TOKEN={key}", status=400)
        me = await self.v1("GET", "/api/v1/me", key)
        self.assertEqual((me["key"]["name"], me["acts_as"], me["limits"]["per_minute"]), ("Script", "owner", 60))
        self.assertNotIn(key, json.dumps(me))
        await self.v1("GET", "/api/v1/me", headers={"Authorization": f"bearer {key}"})
        await self.v1("GET", "/api/v1/me", headers={"X-API-Key": key})
        await self.v1("GET", "/api/v1/nothing", key, status=404)
        await self.v1("GET", "/api/v1/nothing", status=401, headers={"X-API-Key": "x"})
        await self.v1("PUT", "/api/v1/batches", key, status=405)
        self.assertIn("POST", self.answer.headers["Allow"])
        self.assertEqual(self.answer.headers["Cache-Control"], "no-store")
        self.assertIn("default-src 'self'", self.answer.headers["Content-Security-Policy"])
        self.assertRegex(me["key"]["created"], ISO)

        async with aiohttp.ClientSession() as stranger:  # no cookie: a key does not open the dashboard
            await self.v1("GET", "/api/status", key, status=401, session=stranger)
            await self.v1("GET", "/api/keys", key, status=401, session=stranger)
        # No X-Requested-With needed: a header key is nothing a foreign page can make a browser send.
        await self.v1("POST", "/api/v1/batches", key, {"name": "N", "links": self.links("a.pdf")}, status=202)

    async def test_wrong_keys_are_braked_and_keys_rate_limited(self):
        key = await self.make_key()
        # A live setting (the Settings page), read at the moment of use.
        changed = await self.dash("PATCH", "/api/settings", {"key": "api_rate_per_minute", "value": 3})
        self.assertEqual((changed["setting"]["group"], changed["setting"]["value"]), ("API", 3))
        for switch in ("api_enabled", "api_cors_origins"):  # security switches stay env-only
            await self.dash("PATCH", "/api/settings", {"key": switch, "value": "x"}, status=404)
        for left in (2, 1, 0):
            await self.v1("GET", "/api/v1/me", key)
            self.assertEqual((self.answer.headers["X-RateLimit-Limit"], self.answer.headers["X-RateLimit-Remaining"]),
                             ("3", str(left)))
        self.assertIn("at most 3", (await self.v1("GET", "/api/v1/me", key, status=429))["error"])
        self.assertGreaterEqual(int(self.answer.headers["Retry-After"]), 1)
        for _ in range(20):
            await self.v1("GET", "/api/v1/me", "tbk_" + "B" * 43, status=401)
        self.assertIn("Wait five minutes", (await self.v1("GET", "/api/v1/me", key, status=429))["error"])
        self.assertEqual(self.answer.headers["Retry-After"], "300")

    async def test_not_before_the_resume_step(self):
        key = await self.make_key()
        self.app.resumed.clear()
        self.assertIn("starting", (await self.v1("GET", "/api/v1/me", key, status=503))["error"])
        self.assertEqual(self.answer.headers["Retry-After"], "5")
        self.app.resumed.set()
        self.app.ready = False  # what stop() does first
        self.assertIn("restarting", (await self.v1("GET", "/api/v1/me", key, status=503))["error"])
        self.assertEqual(self.answer.headers["Retry-After"], "30")
        self.app.ready = True

    async def test_a_library_that_is_not_open_answers_503(self):
        key = await self.make_key()
        with mock.patch.object(self.app.api_tables, "open_count", side_effect=NotReady(STARTING)):
            answer = await self.v1("GET", "/api/v1/me", key, status=503)
        self.assertIn("still loading", answer["error"])
        self.assertEqual(self.answer.headers["Retry-After"], "30")

    async def test_switched_off(self):
        key = await self.make_key()
        await self.shutdown()
        await self.boot(api_enabled=False)
        await self.v1("GET", "/api/v1/me", key, status=404)
        await self.v1("OPTIONS", "/api/v1/batches", status=404)
        self.assertFalse((await self.dash("GET", "/api/system"))["api"]["enabled"])
        self.assertFalse((await self.dash("GET", "/api/keys"))["enabled"])

    # ── sending and following ───────────────────────────────────────
    async def test_send_links_and_follow_them(self):
        key = await self.make_key()
        links = [f"{self.files}/a.pdf", {"url": f"{self.files}/b.pdf", "title": "Notes on http://x"},
                 f"Chapter C: {self.files}/c.pdf", {"link": f"{self.files}/missing.pdf", "name": "Gone"},
                 "not a link", f"{self.files}/a.pdf"]
        sent = await self.v1("POST", "/api/v1/batches", key, {"name": "Lectures", "links": links, "quality": "1080p"},
                             status=202)
        batch = sent["batch"]
        self.assertEqual(self.answer.headers["Location"], f"/api/v1/batches/{batch['id']}")
        self.assertRegex(batch["id"], r"^[0-9a-f]{16}$")
        self.assertEqual((batch["total"], batch["quality"], batch["key"], sent["duplicates"]), (4, "1080", "Script", 1))
        self.assertEqual(sent["problems"], ["entry 5: not a valid link"])
        await self.until(key, batch["id"], "done")
        await self.quiet()  # the finished callback has run too
        done = (await self.v1("GET", f"/api/v1/batches/{batch['id']}", key))["batch"]
        self.assertEqual((done["counts"], done["settled"], done["percent"]),
                         ({"uploaded": 3, "existing": 0, "failed": 1, "cancelled": 0}, 4, 100.0))
        self.assertIsInstance(done["finished_at"], float)
        self.assertRegex(done["created"], ISO)
        self.assertRegex(done["finished"], ISO)
        self.assertEqual(done["created"], apibatches.iso(done["created_at"]))
        self.assertNotIn(self.files, json.dumps(done), "never the links")

        stored = await self.v1("GET", f"/api/v1/batches/{batch['id']}/files?limit=2", key)
        self.assertEqual((stored["total"], len(stored["files"])), (3, 2))
        self.assertEqual([f["title"] for f in stored["files"]], ["a", "Notes on http://x"])
        self.assertNotIn(self.files, json.dumps(stored))
        self.assertGreater(stored["files"][0]["parts"][0]["size"], 100)
        self.assertEqual(set(stored["files"][0]["parts"][0]), {"link", "chat_id", "message_id", "size"})
        self.assertRegex(stored["files"][0]["created"], ISO)

        again = await self.v1("POST", "/api/v1/batches", key, {"name": "lectures", "text": f"A: {self.files}/a.pdf\n"},
                              status=202)
        self.assertEqual(again["batch"]["library_batch_id"], batch["library_batch_id"], "same name, same library batch")
        known = await self.until(key, again["batch"]["id"], "done")
        self.assertEqual(known["counts"]["existing"], 1)
        await self.quiet()

        page = await self.v1("GET", "/api/v1/batches?limit=1", key)
        self.assertEqual((page["total"], [b["id"] for b in page["batches"]]), (2, [again["batch"]["id"]]))
        self.assertEqual((await self.v1("GET", "/api/v1/batches?state=open", key))["total"], 0)
        self.assertEqual((await self.v1("GET", "/api/v1/batches?state=finished", key))["total"], 2)
        await self.v1("GET", "/api/v1/batches?state=nope", key, status=400)
        recent = await self.dash("GET", "/api/apibatches")
        self.assertEqual([b["state"] for b in recent["batches"]], ["done", "done"])

    async def test_check_only_and_bad_input(self):
        key = await self.make_key()
        checked = await self.v1("POST", "/api/v1/batches", key,
                                {"name": "Dry", "links": self.links("a.pdf", "b.pdf"), "check": True})
        self.assertEqual((checked["checked"], checked["total"], checked["quality"]), (True, 2, "720"))
        self.assertEqual(await self.app.db.value("SELECT COUNT(*) FROM api_batches"), 0)
        self.assertEqual((self.app.scheduler.runs, (await self.app.store.totals())["batches"]), ({}, 0))

        async with self.http.post(self.base + "/api/v1/batches", data=b"{nope",
                                  headers={"Authorization": f"Bearer {key}"}) as r:
            self.assertEqual(r.status, 400)
            self.assertIn("JSON object", (await r.json())["error"])
        a = f"{self.files}/a.pdf"
        for body, status, why in (
                ([1, 2], 400, "JSON object"),
                ({}, 400, "name"), ({"name": " "}, 400, "name"),
                ({"name": "x"}, 400, "one of"), ({"name": "x", "text": a, "links": [a]}, 400, "one of"),
                ({"name": "x", "links": []}, 400, "list of 1"), ({"name": "x", "links": a}, 400, "list of 1"),
                ({"name": "x", "links": [a, {"title": "t"}]}, 400, "entry 2"), ({"name": "x", "links": [5]}, 400, "entry 1"),
                ({"name": "x", "links": [{"url": a, "title": 5}]}, 400, "title"),
                ({"name": "x", "text": 5}, 400, "string"), ({"name": "x", "text": a, "format": "csv"}, 400, "format"),
                ({"name": "x", "links": [a], "quality": "9999"}, 400, "quality"),
                ({"name": "x", "links": [a], "quality": True}, 400, "quality"),
                ({"name": "x", "links": [a], "force": "yes"}, 400, "true or false"),
                ({"name": "x", "links": ["no link here"]}, 422, "No usable link"),
                ({"name": "x", "text": "no links here"}, 422, "No usable link"),
                ({"name": "x", "text": f"[[A]]\n{a}\n[[B]]\nb: {a}"}, 422, "one request per batch"),
                ({"name": "x", "text": f"[[A]]\n{a}\n[[B]]\nb: {a}", "check": True}, 422, "one request per batch"),
                ({"name": "x", "text": "x" * (4 * 1024 * 1024 + 1)}, 413, "at most 4 MB")):
            answer = await self.v1("POST", "/api/v1/batches", key, body, status=status)
            self.assertIn(why, answer["error"], body if len(str(body)) < 300 else why)
        several = await self.v1("POST", "/api/v1/batches", key, {"name": "x", "text": f"[[A]]\n{a}\n[[B]]\n{a}"},
                                status=422)
        self.assertEqual(several["batches"], ["A", "B"])
        one = await self.v1("POST", "/api/v1/batches", key, {"name": "x", "text": f"[[A]]\n{a}", "check": True})
        self.assertEqual(one["total"], 1, "one [[batch]] is the request's own batch")
        empty = await self.v1("POST", "/api/v1/batches", key, {"name": "x", "links": ["nope"]}, status=422)
        self.assertEqual((empty["problems"], empty["duplicates"]), (["entry 1: not a valid link"], 0))
        await self.v1("POST", "/api/v1/batches", key, {"name": "x", "links": [a]}, status=400,
                      headers={"Idempotency-Key": "x" * 201})
        await self.v1("POST", "/api/v1/batches", key, {"name": "x", "links": [a] * 2, "quality": 480}, status=202)

        await self.dash("POST", "/api/submit", {"name": "Locked", "text": a})
        await self.quiet()
        library = (await self.dash("GET", "/api/batches"))["batches"]
        locked = next(b["id"] for b in library if b["name"] == "Locked")
        await self.dash("PATCH", f"/api/batches/{locked}", {"locked": True})
        self.assertIn("locked", (await self.v1("POST", "/api/v1/batches", key, {"name": "locked", "links": [a]},
                                               status=409))["error"])
        self.assertEqual(await self.app.db.value("SELECT COUNT(*) FROM api_batches"), 1, "nothing left of the refusal")

    async def test_the_same_idempotency_key_makes_one_batch(self):
        key, other = await self.make_key(), await self.make_key("Other")
        body = {"name": "Once", "links": self.links("a.pdf", "b.pdf")}
        first = await self.v1("POST", "/api/v1/batches", key, body, status=202, headers={"Idempotency-Key": "job-17"})
        again = await self.v1("POST", "/api/v1/batches", key, body, status=200, headers={"Idempotency-Key": "job-17"})
        self.assertEqual((again["batch"]["id"], again["replayed"]), (first["batch"]["id"], True))
        self.assertEqual(self.answer.headers["Location"], f"/api/v1/batches/{first['batch']['id']}")
        await self.v1("POST", "/api/v1/batches", key, body, status=202, headers={"Idempotency-Key": "job-18"})
        await self.v1("POST", "/api/v1/batches", other, body, status=202, headers={"Idempotency-Key": "job-17"})
        await self.v1("POST", "/api/v1/batches", key, body, status=202)
        self.assertEqual(await self.app.db.value("SELECT COUNT(*) FROM api_batches"), 4)
        refs = await self.app.db.rows("SELECT client_ref FROM api_batches WHERE client_ref != ''")
        self.assertNotIn("job-17", json.dumps(refs), "stored as a digest")
        await self.quiet()

    async def test_cancel_and_other_keys_see_nothing(self):
        key, other = await self.make_key(), await self.make_key("Other")
        self.gate.clear()
        sent = await self.v1("POST", "/api/v1/batches", key, {"name": "Slow", "links": self.links(
            *[f"s{i}.pdf" for i in range(30)])}, status=202)
        batch_id = sent["batch"]["id"]
        await self.wait_for(lambda: self.app.scheduler._downloading)
        running = (await self.v1("GET", f"/api/v1/batches/{batch_id}", key))["batch"]
        self.assertEqual(running["state"], "running")
        self.assertEqual(running["active"]["downloading"], 4)
        self.assertIn("eta_seconds", running)
        for method, path in (("GET", ""), ("DELETE", ""), ("GET", "/files")):
            self.assertEqual((await self.v1(method, f"/api/v1/batches/{batch_id}{path}", other, status=404))["error"],
                             "No such batch.")
        self.assertEqual((await self.v1("GET", "/api/v1/batches", other))["total"], 0)
        for bad in ("nope", "ABCDEF0123456789", batch_id + "0", "../" + batch_id):
            await self.v1("GET", f"/api/v1/batches/{bad}", key, status=404)
        me = await self.v1("GET", "/api/v1/me", key)
        self.assertEqual(me["open"], {"batches": 1, "files": 30})

        dropped = await self.v1("DELETE", f"/api/v1/batches/{batch_id}", key)
        self.assertEqual((dropped["result"], dropped["cancelled"], dropped["batch"]["state"]), ("cancelled", 30, "cancelled"))
        self.assertIn("over already", (await self.v1("DELETE", f"/api/v1/batches/{batch_id}", key, status=409))["error"])
        self.gate.set()
        await self.quiet()
        row = await self.app.db.row("SELECT state, cancelled, total FROM api_batches WHERE id = ?", (batch_id,))
        self.assertEqual(dict(row), {"state": "cancelled", "cancelled": 30, "total": 30})
        await self.dash("POST", f"/api/apibatches/{batch_id}/cancel", status=409)
        await self.dash("POST", "/api/apibatches/0123456789abcdef/cancel", status=404)

    async def test_dashboard_cancel_and_queue_chip(self):
        key = await self.make_key()
        self.gate.clear()
        sent = await self.v1("POST", "/api/v1/batches", key, {"name": "Via", "links": self.links("v1.pdf", "v2.pdf")},
                             status=202)
        await self.dash("POST", "/api/submit", {"name": "Plain", "text": f"p: {self.files}/p.pdf"})
        runs = {r["name"]: r["via"] for r in (await self.dash("GET", "/api/status"))["runs"]}
        self.assertEqual(runs, {"Via": "api", "Plain": ""})
        recent = (await self.dash("GET", "/api/apibatches?limit=5"))["batches"]
        self.assertEqual([(b["name"], b["key"]) for b in recent], [("Via", "Script")])
        self.assertEqual((await self.dash("POST", f"/api/apibatches/{sent['batch']['id']}/cancel"))["cancelled"], 2)
        self.gate.set()
        await self.quiet()
        self.assertEqual((await self.v1("GET", f"/api/v1/batches/{sent['batch']['id']}", key))["batch"]["state"],
                         "cancelled")

    async def test_a_deleted_key_stops_at_once_but_its_batches_run_on(self):
        key = await self.make_key()
        self.gate.clear()
        sent = await self.v1("POST", "/api/v1/batches", key, {"name": "Orphan", "links": self.links("o1.pdf", "o2.pdf")},
                             status=202)
        key_id = (await self.dash("GET", "/api/keys"))["keys"][0]["id"]
        await self.dash("DELETE", f"/api/keys/{key_id}")
        await self.v1("GET", "/api/v1/me", key, status=401)
        self.gate.set()
        await self.quiet()
        row = await self.app.db.row("SELECT state, uploaded FROM api_batches WHERE id = ?", (sent["batch"]["id"],))
        self.assertEqual(dict(row), {"state": "done", "uploaded": 2})

    async def test_the_acting_user_loses_access(self):
        await self.dash("POST", "/api/users", {"id": "42", "note": "Anna"})
        key = await self.make_key("Anna's script", user_id="42")
        listing = await self.dash("GET", "/api/keys")
        self.assertIn({"id": "42", "label": "Anna"}, listing["users"])
        self.assertEqual((listing["keys"][0]["user_id"], listing["keys"][0]["user"]), ("42", "Anna"))
        self.assertEqual((await self.v1("GET", "/api/v1/me", key))["acts_as"], "user")
        self.gate.clear()
        sent = await self.v1("POST", "/api/v1/batches", key, {"name": "Anna", "links": self.links("n1.pdf", "n2.pdf")},
                             status=202)
        self.assertEqual(self.app.scheduler.runs_of(42)[0].tag, sent["batch"]["id"])
        self.assertEqual((await self.dash("DELETE", "/api/users/42"))["cancelled"], 2)
        self.assertIn("no access", (await self.v1("GET", "/api/v1/me", key, status=403))["error"])
        self.gate.set()
        await self.quiet()
        row = await self.app.db.row("SELECT state FROM api_batches WHERE id = ?", (sent["batch"]["id"],))
        self.assertEqual(row["state"], "cancelled")
        self.assertEqual((await self.dash("GET", "/api/keys"))["keys"][0]["user"], "no access")

    async def test_open_work_is_capped(self):
        key = await self.make_key()
        self.gate.clear()
        await self.app.live.set("api_max_open_files", 5, by="test")  # live: no restart
        self.assertEqual((await self.v1("GET", "/api/v1/me", key))["limits"]["max_open_files"], 5)
        await self.v1("POST", "/api/v1/batches", key, {"name": "Four", "links": self.links("a.pdf", "b.pdf", "c.pdf",
                                                                                          "d.pdf")}, status=202)
        full = await self.v1("POST", "/api/v1/batches", key, {"name": "Two", "links": self.links("e.pdf", "f.pdf")},
                             status=429)
        self.assertIn("Too many files", full["error"])
        self.assertEqual(self.answer.headers["Retry-After"], "60")
        with mock.patch.object(apibatches, "OPEN_PER_KEY", 1):
            self.assertIn("1 batches open", (await self.v1("POST", "/api/v1/batches", key,
                                                           {"name": "One", "links": self.links("g.pdf")}, status=429))["error"])
        self.assertEqual(await self.app.db.value("SELECT COUNT(*) FROM api_batches"), 1)
        self.gate.set()
        await self.quiet()

    # ── restarts ────────────────────────────────────────────────────
    async def test_an_upload_in_the_rescue_journal_is_counted_at_the_next_start(self):
        key = await self.make_key()
        real = self.app.db.write

        async def write(fn):  # the library can't record an upload (a damaged page, a full disk)
            if "job_uploaded" in getattr(fn, "__qualname__", ""):
                raise sqlite3.DatabaseError("database disk image is malformed")
            return await real(fn)
        self.app.db.write = write
        sent = await self.v1("POST", "/api/v1/batches", key, {"name": "Kept", "links": self.links("k1.pdf", "k2.pdf")},
                             status=202)
        batch_id = sent["batch"]["id"]
        with self.assertLogs("telebatch.scheduler", "ERROR"):
            await self.quiet()
        self.assertEqual(self.app.store.rescued_tags, {batch_id})
        lines = self.app.store.rescue_path.read_text("utf-8").splitlines()
        self.assertEqual([json.loads(line)["event"]["tag"] for line in lines], [batch_id, batch_id])
        batch = (await self.v1("GET", f"/api/v1/batches/{batch_id}", key))["batch"]
        self.assertEqual((batch["state"], batch["settled"]), ("paused", 0), "open, not interrupted: counted later")
        await self.shutdown()
        await self.boot()
        batch = (await self.v1("GET", f"/api/v1/batches/{batch_id}", key))["batch"]
        self.assertEqual((batch["state"], batch["counts"]["uploaded"], batch["settled"]), ("done", 2, 2))
        self.assertFalse(self.app.store.rescue_path.exists())

    async def test_counts_are_exact_through_a_restart(self):
        key = await self.make_key()
        self.gate.clear()
        sent = await self.v1("POST", "/api/v1/batches", key, {"name": "Long", "links": self.links(
            *[f"r{i}.pdf" for i in range(12)])}, status=202)
        await self.wait_for(lambda: len(self.app.scheduler._downloading) == 4)
        await self.shutdown()
        self.gate.set()
        await self.boot()
        done = await self.until(key, sent["batch"]["id"], "done")
        self.assertEqual((done["counts"]["uploaded"], done["settled"], done["total"]), (12, 12, 12))
        self.assertEqual((await self.app.store.totals())["items"], 12)

    async def test_paused_without_auto_resume_and_lost_without_a_saved_queue(self):
        key = await self.make_key()
        self.gate.clear()
        paused = await self.v1("POST", "/api/v1/batches", key, {"name": "Paused", "links": self.links("p1.pdf", "p2.pdf")},
                               status=202)
        lost = await self.v1("POST", "/api/v1/batches", key, {"name": "Lost", "links": self.links("l1.pdf", "l2.pdf")},
                             status=202)
        await self.wait_for(lambda: len(self.app.scheduler._downloading) == 4)
        await self.shutdown()
        self.gate.set()
        # The saved files of one batch are gone (a wiped disk without MongoDB).
        conn = sqlite3.connect(self.folder / "data" / "telebatch.db")
        conn.execute("DELETE FROM queue WHERE batch_name = 'Lost'")
        conn.commit()
        conn.close()
        await self.boot(auto_resume=False)
        state = (await self.v1("GET", f"/api/v1/batches/{paused['batch']['id']}", key))["batch"]
        self.assertEqual(state["state"], "paused")
        self.assertIn("paused", (await self.v1("DELETE", f"/api/v1/batches/{paused['batch']['id']}", key,
                                               status=409))["error"])
        gone = (await self.v1("GET", f"/api/v1/batches/{lost['batch']['id']}", key))["batch"]
        self.assertEqual((gone["state"], gone["note"]), ("interrupted", apibatches.LOST_AT_RESTART))
        self.assertEqual(await self.app.resume(), 1)
        done = await self.until(key, paused["batch"]["id"], "done")
        self.assertEqual(done["counts"]["uploaded"], 2)

    async def test_clearing_its_saved_files_on_the_dashboard_cancels_it(self):
        key = await self.make_key()
        self.gate.clear()
        sent = await self.v1("POST", "/api/v1/batches", key, {"name": "Saved", "links": self.links("s1.pdf", "s2.pdf")},
                             status=202)
        await self.wait_for(lambda: len(self.app.scheduler._downloading) == 2)
        await self.shutdown()
        self.gate.set()
        await self.boot(auto_resume=False)
        self.assertEqual((await self.v1("GET", f"/api/v1/batches/{sent['batch']['id']}", key))["batch"]["state"], "paused")
        self.assertEqual((await self.dash("POST", "/api/clear", {"what": "queue"}))["removed"], 2)
        batch = (await self.v1("GET", f"/api/v1/batches/{sent['batch']['id']}", key))["batch"]
        self.assertEqual((batch["state"], batch["counts"]["cancelled"], batch["settled"]), ("cancelled", 2, 2),
                         "counted as cancelled, and over: not paused for ever")
        history = (await self.dash("GET", "/api/history"))["events"]
        self.assertEqual([e["outcome"] for e in history], ["cancelled", "cancelled"])

    # ── browsers ────────────────────────────────────────────────────
    async def test_cors_is_off_unless_origins_are_listed(self):
        key = await self.make_key()
        origin = {"Origin": "https://app.example"}
        await self.v1("OPTIONS", "/api/v1/batches", status=204, headers=origin)
        self.assertNotIn("Access-Control-Allow-Origin", self.answer.headers)
        await self.v1("GET", "/api/v1/me", key, headers=origin)
        self.assertFalse({"Access-Control-Allow-Origin", "Vary"} & set(self.answer.headers))
        await self.shutdown()
        await self.boot(api_cors_origins=("https://app.example",))
        await self.v1("OPTIONS", "/api/v1/batches", status=204,
                      headers={**origin, "Access-Control-Request-Method": "POST",
                               "Access-Control-Request-Headers": "authorization,content-type"})
        h = self.answer.headers
        self.assertEqual((h["Access-Control-Allow-Origin"], h["Vary"]), ("https://app.example", "Origin"))
        self.assertIn("Authorization", h["Access-Control-Allow-Headers"])
        self.assertIn("DELETE", h["Access-Control-Allow-Methods"])
        self.assertNotIn("Access-Control-Allow-Credentials", h)
        await self.v1("OPTIONS", "/api/v1/batches", status=204, headers={"Origin": "https://evil.example"})
        self.assertNotIn("Access-Control-Allow-Origin", self.answer.headers)
        await self.v1("POST", "/api/v1/batches", key, {"name": "Web", "links": self.links("w.pdf")}, status=202,
                      headers=origin)
        self.assertEqual(self.answer.headers["Access-Control-Allow-Origin"], "https://app.example")
        self.assertIn("Location", self.answer.headers["Access-Control-Expose-Headers"])
        await self.v1("GET", "/api/v1/me", status=401, headers=origin)
        self.assertEqual(self.answer.headers["Access-Control-Allow-Origin"], "https://app.example",
                         "a page can read why it was refused")
        await self.quiet()


class EndingsTest(CoreTest):
    """The finished callback and the start-up check, on the core alone."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.c = self.core()
        await self.c.__aenter__()
        self.tables = ApiTables(self.c.store)
        app = SimpleNamespace(scheduler=self.c.scheduler, sync=self.c.sync, store=self.c.store, api_tables=self.tables,
                              settings=self.c.settings, client=None)
        self.batches = apibatches.ApiBatches(app)

    async def asyncTearDown(self):
        await self.c.__aexit__()

    async def row(self, batch_id, total, **counts):
        now = time.time()
        await self.tables.add_batch({"id": batch_id, "key_id": "k1", "key_name": "Script", "user_id": 1, "name": "B",
                                     "batch_id": "", "quality": "720", "forced": 0, "total": total, "client_ref": "",
                                     "created_at": now, "updated_at": now})
        for column, n in counts.items():
            await self.c.db.write(lambda c, col=column, n=n: c.execute(
                f"UPDATE api_batches SET {col} = ? WHERE id = ?", (n, batch_id)) and None)
        return await self.tables.batch(batch_id)

    async def test_a_short_run_stays_open_while_its_files_are_saved(self):
        await self.row("0123456789abcdef", 2, uploaded=1)
        saved = Job(user_id=1, batch_id="b", batch_name="B", position=2, title="t", url="http://x/2", file_id="f2",
                    quality="720", lane=Lane.LIGHT, tag="0123456789abcdef")
        await self.c.store.queue_add([saved])
        run = Run(user_id=1, batch_id="b", name="B", tag="0123456789abcdef")
        await self.batches.finished(run)  # an outcome could not be written: the file comes back at the next start
        row = await self.tables.batch("0123456789abcdef")
        self.assertEqual((row["state"], self.batches.state(row, None)), ("open", "paused"))
        await self.c.store.queue_drop([saved.id])
        await self.batches.finished(run)
        row = await self.tables.batch("0123456789abcdef")
        self.assertEqual((row["state"], row["note"]), ("interrupted", apibatches.LOST_WHILE_RUNNING))
        self.assertGreater(row["finished_at"], 0)
        await self.batches.finished(run)  # only once
        self.assertEqual((await self.tables.batch("0123456789abcdef"))["finished_at"], row["finished_at"])

    async def test_the_start_check_waits_for_the_first_pull(self):
        await self.row("1111111111111111", 3, uploaded=2, cancelled=1)
        await self.row("2222222222222222", 3, uploaded=1)
        self.c.sync.ready.clear()  # on a fresh disk the rows and the queue are still coming from MongoDB
        check = asyncio.create_task(self.batches.reconcile())
        await asyncio.sleep(0.05)
        self.assertFalse(check.done())
        self.c.sync.ready.set()
        await check
        first, second = await self.tables.batch("1111111111111111"), await self.tables.batch("2222222222222222")
        self.assertEqual(first["state"], "cancelled")
        self.assertEqual((second["state"], second["note"]), ("interrupted", apibatches.LOST_AT_RESTART))

    def test_times_for_programs(self):
        self.assertEqual(apibatches.iso(1797156900.4), "2026-12-13T10:15:00Z")
        self.assertIsNone(apibatches.iso(0))

    def test_the_state_a_program_sees(self):
        row = {"state": "open", "total": 2, "uploaded": 0, "existing": 0, "failed": 0, "cancelled": 0}
        run = Run(user_id=1, batch_id="b", name="B", tag="t")
        job = Job(user_id=1, batch_id="b", batch_name="B", position=1, title="t", url="http://x/1", file_id="f1",
                  quality="720", lane=Lane.LIGHT)
        run.jobs[job.id] = job
        state = self.batches.state
        self.assertEqual((state(row, run), state(row, None)), ("queued", "paused"))
        job.state = State.DOWNLOADING
        self.assertEqual(state(row, run), "running")
        run.jobs.clear()
        run.recording = 1  # uploaded, not yet written down
        self.assertEqual(state(row, run), "running")
        self.assertEqual(state({**row, "uploaded": 1, "cancelled": 1}, run), "cancelled", "before the callback ran")
        self.assertEqual(state({**row, "uploaded": 1, "failed": 1}, None), "done")
        self.assertEqual(state({**row, "state": "interrupted"}, run), "interrupted")
