"""Variables: {{NAME}} in links, automatic headers, personal and shared
values, write-only panels and redaction."""
import asyncio
import gzip
import json
import logging
import socket
import sqlite3
import time
import unittest
from dataclasses import replace
from urllib.parse import quote, quote_plus

import aiohttp
from aiohttp import web

from telebatch.core.batchfile import parse_batch, title_from_url
from telebatch.core.errors import PermanentError
from telebatch.core.models import Job, Lane, Outcome
from telebatch.core.scheduler import Scheduler
from telebatch.core.variables import (
    SHARED,
    NotSaved,
    VarError,
    VarExists,
    Variables,
    VarSpec,
    host_allowed,
    link_host,
    merge_headers,
    preview,
)
from telebatch.log import LogSystem
from telebatch.sources import FetchContext, Fetched, Registry, Source
from telebatch.sources.direct import DirectSource
from telebatch.sources.ytdlp import YtDlpSource
from telebatch.utils import masking
from tests.helpers import SETTINGS, CoreTest, FakeSource, FakeStorage

JWT = "eyJhbGciOiJIUzI1NiJ9.abc-DEF_123.sig/x+y=="
FILLED = ["https://site.com/v.m3u8?t={{TOK}}", "http://a.b.site.com/{{ TOK }}/x", "https://SITE.com./v?t={{TOK}}"]
NEVER_FILLED = [
    "https://evil.com/?x={{TOK}}", "https://site.com.evil.com/{{TOK}}", "https://notsite.com/{{TOK}}",
    "https://site.com@evil.com/{{TOK}}", "https://evil.com\\@site.com/{{TOK}}", "https://u:p@site.com/{{TOK}}",
    "https://evil.com/https://site.com/{{TOK}}", "https://evil.com#site.com/{{TOK}}",
    "https://evil.com?.site.com/{{TOK}}", "ftp://site.com/{{TOK}}", "//site.com/{{TOK}}", "site.com/{{TOK}}",
    "https://{{TOK}}.site.com/", "https://site.com\t.evil.com/{{TOK}}", "https://[::1]/{{TOK}}", "https://[/{{TOK}}",
    "https://site.com:{{TOK}}/x", " https://site.com/{{TOK}}", "https://1.2.3.4/{{TOK}}",
]


class VariablesTest(CoreTest):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.c = self.core()
        await self.c.__aenter__()
        self.v = await self.fresh()

    async def asyncTearDown(self):
        await self.c.__aexit__()

    async def fresh(self, specs=()) -> Variables:
        """A new process on the same database."""
        v = Variables(self.c.store)
        v.declare(specs)
        self.assertTrue(await v.load())
        self.assertTrue(v.ready.is_set())
        return v

    async def refused(self, coro, words: str):
        with self.assertRaises(VarError) as caught:
            await coro
        self.assertIn(words.lower(), str(caught.exception).lower())
        return caught.exception

    # ── storing ─────────────────────────────────────────────────────
    async def test_add_normalise_reload_delete(self):
        v = self.v
        name = await v.put(SHARED, "site token", value=JWT, hosts="https://site.com/x, *.cdn.site.net", by="t")
        self.assertEqual(name, "SITE_TOKEN")
        await v.put(SHARED, "MY-KEY", value="  padded-value-1  ", hosts=["Files.Site.com."], header="x-key:")
        self.assertEqual((v.get(0, "SITE_TOKEN"), v.get(0, "MY_KEY"), v.get(0, "NOPE")), (JWT, "padded-value-1", ""))
        again = await self.fresh()
        rows = {e["name"]: e for e in again.describe()}
        self.assertEqual(rows["SITE_TOKEN"]["hosts"], ["site.com", "cdn.site.net"])
        self.assertEqual((rows["MY_KEY"]["hosts"], rows["MY_KEY"]["header"]), (["files.site.com"], "x-key"))
        self.assertEqual(again.get(0, "SITE_TOKEN"), JWT)
        self.assertGreater(rows["SITE_TOKEN"]["updated"], 1e9)
        self.assertTrue(await again.delete(SHARED, "site_token"))
        self.assertFalse(await again.delete(SHARED, "SITE_TOKEN"))
        self.assertEqual(again.get(0, "SITE_TOKEN"), "")
        self.assertTrue(await again.delete(SHARED, "MY_KEY"))
        self.assertIsNone(await self.c.store.get("secret:vars"), "the last one gone: the row is unset")
        self.assertEqual((await self.fresh()).describe(), [])

    async def test_validation(self):
        v = self.v
        for name in ("", "1ABC", "A", "a b c!", "X" * 41, None, {"a": 1}, "Ä_TOKEN", "A.B", "ſITE"):
            await self.refused(v.put(SHARED, name, value="value-123"), "name")
        for value in ("", "  ", None, 'a"b', "a\\b", "a\nb", "a\r\nInjected: 1", "x" * 4097, "a{{B}}", 5, ["x"]):
            await self.refused(v.put(SHARED, "TOK", value=value), "value")
        for hosts in ("com", "http://", "site", "site.com:80 x", "1.2.3.4", "-a.com", "a..com", "http://[x",
                      " ".join(f"a{i}.com" for i in range(11))):
            await self.refused(v.put(SHARED, "TOK", value="value-123", hosts=hosts), "domain")
        for header in ("Bad Header", "X:Y: Z", "Host", "content-length", "Häder", "a" * 61, "Range", "Cookie"):
            await self.refused(v.put(SHARED, "TOK", value="value-123", hosts="site.com", header=header), "header")
        await self.refused(v.put(SHARED, "TOK", value="value-123", header="X-A"), "domain")
        await self.refused(v.put(SHARED, "TOK", value="टोकन-value", hosts="site.com", header="X-A"), "ascii")
        self.assertIsNone(await self.c.store.get("secret:vars"))
        for i in range(100):
            await v.put(SHARED, f"V{i:03d}", value="value-123")
        await self.refused(v.put(SHARED, "ONE_MORE", value="value-123"), "at most 100")
        await v.put(SHARED, "V001", value="value-456")  # changing one still works
        for i in range(20):
            await v.put(7, f"P{i:02d}", value="value-123")
        await self.refused(v.put(7, "ONE_MORE", value="value-123"), "at most 20")
        with self.assertRaises(VarExists):
            await v.put(SHARED, "V002", value="value-789", new=True)
        self.assertEqual(v.get(0, "V002"), "value-123")

    async def test_repointing_needs_the_value(self):
        v = self.v
        await v.put(SHARED, "TOK", value=JWT, hosts="site.com", note="n1")
        await self.refused(v.put(SHARED, "TOK", hosts="evil.com"), "again")
        await self.refused(v.put(SHARED, "TOK", hosts="site.com evil.com", value=""), "again")
        await self.refused(v.put(SHARED, "TOK", header="X-Steal"), "again")
        await self.refused(v.put(SHARED, "NEW_ONE", hosts="site.com"), "empty")
        await v.put(SHARED, "TOK", note="n2", hosts=["SITE.com"], header="")  # the same target: fine without
        self.assertEqual((v.get(0, "TOK"), v.describe()[0]["note"]), (JWT, "n2"))
        await v.put(SHARED, "TOK", value=JWT, hosts="other.com")
        self.assertEqual(v.describe()[0]["hosts"], ["other.com"])

    async def test_a_failed_save_changes_nothing(self):
        v = self.v
        await v.put(SHARED, "TOK", value="first-value", hosts="site.com")
        store = self.c.store
        real = store.set

        async def down(*_):
            raise sqlite3.OperationalError("disk I/O error near first-value")
        store.set = store.unset = down
        try:
            with self.assertLogs("telebatch.variables", "ERROR") as logs:
                for call in (v.put(SHARED, "TOK", value="second-value"), v.put(SHARED, "NEW", value="x-value"),
                             v.delete(SHARED, "TOK"), v.put(5, "MINE", value="mine-value")):
                    with self.assertRaisesRegex(NotSaved, "Nothing was changed"):
                        await call
            self.assertNotIn("first-value", "\n".join(logs.output))
        finally:
            store.set = real
            del store.unset
        self.assertEqual((v.get(0, "TOK"), v.get(0, "NEW"), v.get(5, "MINE")), ("first-value", "", ""))
        self.assertEqual(v.redact("x first-value second-value"), "x <TOK> second-value")
        self.assertEqual((await self.fresh()).get(0, "TOK"), "first-value")

    async def test_junk_rows_are_skipped(self):
        store = self.c.store
        await store.set("secret:vars", {"GOOD": {"value": "good-value", "hosts": ["site.com"]},
                                        "BAD": {"value": 'has"quote', "hosts": []}, "lower x": "junk",
                                        "HDR": {"value": "v-123456", "header": "X-A", "hosts": []}})
        await store.set("secret:vars:12", "not a dict")
        await store.set("secret:vars:abc", {"X": {"value": "value-123"}})
        await store.set("secret:varsity", {"X": {"value": "value-123"}})
        with self.assertLogs("telebatch.variables", "WARNING") as logs:
            v = await self.fresh()
        self.assertEqual([e["name"] for e in v.describe()], ["GOOD"])
        self.assertEqual(v.count(12), 0)
        text = "\n".join(logs.output)
        self.assertIn("BAD", text)
        self.assertNotIn('has"quote', text)

    async def test_loading_waits_for_the_first_pull(self):
        v = Variables(self.c.store)
        self.c.sync.ready.clear()
        task = asyncio.create_task(v.load())
        await asyncio.sleep(0.05)
        self.assertFalse(v.ready.is_set())
        with self.assertRaisesRegex(NotSaved, "still loading"):
            await v.put(SHARED, "TOK", value="value-123")  # would overwrite what is not read yet
        self.c.sync.ready.set()
        self.assertTrue(await task)
        self.assertTrue(v.ready.is_set() and v.loaded)
        await v.put(SHARED, "TOK", value="value-123")

    async def test_rows_that_come_late_are_kept(self):
        v = self.v
        await v.put(SHARED, "MINE", value="mine-value-1")
        # MongoDB's first pull came late (an outage at start) and merged a newer row
        await self.c.store.set("secret:vars", {"LATE": {"value": "late-value-1", "hosts": ["site.com"]}})
        self.assertEqual(v.get(0, "LATE"), "")
        self.c.sync.last_pull = time.time()
        self.assertTrue(await v.usable())
        self.assertEqual((v.get(0, "LATE"), v.get(0, "MINE")), ("late-value-1", ""), "the newer row wins")
        self.assertEqual(v.expand(0, "https://site.com/{{LATE}}"), "https://site.com/late-value-1")
        # a change never writes an older picture from memory over a row it has not seen
        await self.c.store.set("secret:vars", {"LATE": {"value": "late-value-1"}, "LATER": {"value": "later-value-1"}})
        await v.put(SHARED, "NEW", value="new-value-1")
        self.assertEqual(sorted(await self.c.store.get("secret:vars")), ["LATE", "LATER", "NEW"])
        self.assertEqual([e["name"] for e in v.describe()], ["LATE", "LATER", "NEW"])

    async def test_unreadable_variables_fail_the_file_clearly(self):
        store = self.c.store

        async def down(prefix):
            raise sqlite3.OperationalError("disk I/O error")
        store.items = down
        v = Variables(store)
        with self.assertLogs("telebatch.variables", "ERROR"):
            self.assertFalse(await v.load())
        self.assertTrue(v.ready.is_set())
        source = FakeSource()
        scheduler = Scheduler(self.c.settings, store, Registry([source]), FakeStorage(), http=None, variables=v)
        await scheduler.start()
        try:
            with self.assertLogs("telebatch.variables", "ERROR"):
                run = await scheduler.submit(5, "Down", parse_batch("A: http://x.com/a").items)
                await self.wait_for(lambda: not scheduler.runs and not scheduler._background)
            self.assertEqual((dict(run.counts), source.started), ({Outcome.FAILED: 1}, []))
            failures, _ = await store.failures_page()
            self.assertEqual(failures[0]["reason"], "the variables could not be read from the database")
            del store.items  # the database is back: the next download reads them
            await v.put(SHARED, "TOK", value="value-123", hosts="x.com")
            await scheduler.retry(user_id=5)
            await self.wait_for(lambda: not scheduler.runs and not scheduler._background)
            self.assertEqual(source.started, ["http://x.com/a"])
        finally:
            await scheduler.stop()

    async def test_store_items_reads_a_prefix(self):
        store = self.c.store
        for key in ("secret:vars", "secret:vars:5", "SECRET:VARS:6", "secretXvars", "secret:var", "other"):
            await store.set(key, {"k": key})
        await store.set("secret:vars:7", {"k": 1})
        await store.unset("secret:vars:7")
        self.assertEqual(sorted(await store.items("secret:vars")), ["secret:vars", "secret:vars:5"])
        self.assertEqual(await store.items("secret_"), {})

    async def test_backups_never_hold_variables(self):
        await self.v.put(SHARED, "TOK", value=JWT, hosts="site.com")
        await self.v.put(9, "MINE", value="personal-secret-value", hosts="site.com")
        target = await self.c.store.make_backup(self.folder / "b.db.gz")
        raw = gzip.decompress(target.read_bytes())
        self.assertNotIn(JWT.encode(), raw)
        self.assertNotIn(b"personal-secret-value", raw)
        self.assertNotIn(b"secret:vars", raw)

    # ── links ───────────────────────────────────────────────────────
    async def test_links_only_to_listed_domains(self):
        v = self.v
        await v.put(SHARED, "TOK", value=JWT, hosts="site.com")
        for link in FILLED:
            self.assertIn(JWT, v.expand(0, link), link)
            self.assertEqual(v.problem(0, link), "", link)
        for link in NEVER_FILLED:
            self.assertNotIn(JWT, v.expand(0, link), f"sent to {link!r}")
            self.assertIn("TOK", v.problem(0, link), link)
        self.assertTrue(v.problem(0, "https://site.com/{{OTHER}}").startswith("variable OTHER is not set"))
        self.assertIn("its domains: site.com", v.problem(0, "https://evil.com/{{TOK}}"))
        self.assertIn("may not be sent to evil.com", v.problem(0, "https://evil.com/{{TOK}}"))
        for plain in ("https://x.com/{{lower}}", "https://x.com/{{}}", "https://x.com/{TOK}", "", None, "UNCD-12"):
            self.assertEqual((v.expand(0, plain), v.problem(0, plain)), (plain, ""))
        await v.put(SHARED, "CODE_ONLY", value="only-for-code")
        self.assertNotIn("only-for-code", v.expand(0, "https://site.com/{{CODE_ONLY}}"))
        self.assertIn("domains: none", v.problem(0, "https://site.com/{{CODE_ONLY}}"))
        self.assertEqual(v.expand(0, "https://site.com/a/{{TOK}}/{{TOK}}?b={{ TOK }}"),
                         f"https://site.com/a/{JWT}/{JWT}?b={JWT}")
        self.assertEqual(link_host("https://SITE.com.:8443/x"), "site.com")
        self.assertTrue(host_allowed("a.site.com", ["site.com"]))
        self.assertFalse(host_allowed("asite.com", ["site.com"]) or host_allowed(None, ["site.com"]))

    async def test_personal_beats_shared_for_its_owner_only(self):
        v = self.v
        await v.put(SHARED, "TOK", value="shared-value-1", hosts="site.com")
        await v.put(5, "TOK", value="anna-value-12", hosts="anna.org")
        await v.put(5, "ANNA_ONLY", value="anna-only-value", hosts="site.com")
        link = "https://site.com/{{TOK}}/{{ANNA_ONLY}}"
        self.assertEqual(v.expand(6, link), "https://site.com/shared-value-1/{{ANNA_ONLY}}")
        self.assertIn("ANNA_ONLY is not set", v.problem(6, link))
        # Anna's own TOK replaces the shared one entirely, its domains as well
        self.assertIn("TOK may not be sent to site.com (its domains: anna.org)", v.problem(5, link))
        self.assertEqual(v.expand(5, "https://anna.org/{{TOK}}"), "https://anna.org/anna-value-12")
        self.assertEqual((v.get(5, "TOK"), v.get(6, "TOK"), v.get(0, "TOK"), v.get(6, "ANNA_ONLY")),
                         ("anna-value-12", "shared-value-1", "shared-value-1", ""))
        self.assertEqual(v.redact("anna-value-12 anna-only-value"), "<TOK> <ANNA_ONLY>")
        self.assertEqual([e["scope"] for e in v.describe(5)], ["personal", "personal"])
        self.assertEqual(await self.c.store.get("user:5"), None, "never in the backed-up user options")
        again = await self.fresh()
        self.assertEqual(again.get(5, "TOK"), "anna-value-12")
        self.assertEqual(await again.drop_scope(5), 2)
        self.assertEqual((again.get(5, "TOK"), await again.drop_scope(5)), ("shared-value-1", 0))
        self.assertIsNone(await self.c.store.get("secret:vars:5"))

    # ── headers ─────────────────────────────────────────────────────
    async def test_headers_for(self):
        v = self.v
        await v.put(SHARED, "AUTH", value="Bearer shared-aaaa", hosts="site.com", header="Authorization:")
        await v.put(SHARED, "B_TOKEN", value="secret-bbbb", hosts="site.com other.net", header="x-token")
        await v.put(SHARED, "C_TOKEN", value="secret-cccc", hosts="site.com", header="X-TOKEN")
        await v.put(SHARED, "PLAIN", value="secret-dddd", hosts="site.com")
        self.assertEqual(v.headers_for(1, "https://cdn.site.com/a.m3u8"),
                         {"Authorization": "Bearer shared-aaaa", "x-token": "secret-bbbb"})
        self.assertEqual(v.headers_for(1, "https://other.net/a"), {"x-token": "secret-bbbb"})
        for url in ("https://evil.com/a", "https://notsite.com/a", "https://u:p@site.com/a", "http://1.2.3.4/a", "", None):
            self.assertEqual(v.headers_for(1, url), {}, url)
        await v.put(3, "MINE", value="Bearer mine-eeee", hosts="site.com", header="authorization")
        self.assertEqual(v.headers_for(3, "https://site.com/a"),
                         {"authorization": "Bearer mine-eeee", "x-token": "secret-bbbb"})
        self.assertEqual(merge_headers({"Authorization": "a", "X-A": "1"}, {"authorization": "own", "Range": "x"}),
                         {"X-A": "1", "authorization": "own", "Range": "x"})

    # ── never shown ─────────────────────────────────────────────────
    async def test_values_are_never_shown(self):
        specs = [VarSpec("SITE_KEY", "Site key", "help"), VarSpec("PAGE_URL", "Page", "h", secret=False)]
        v = await self.fresh(specs)
        values = {"TOK": JWT, "SHORT_ONE": "abc12", "MID": "0123456789abcdef", "SITE_KEY": "site-key-long-value"}
        for name, value in values.items():
            await v.put(SHARED, name, value=value, hosts="site.com")
        await v.put(SHARED, "PAGE_URL", value="https://my.site/page")
        shown = json.dumps(v.describe())
        self.assertFalse([value for value in values.values() if value in shown])
        self.assertIn("https://my.site/page", shown)
        rows = {e["name"]: e for e in v.describe()}
        self.assertEqual((rows["SHORT_ONE"]["preview"], rows["MID"]["preview"]), ("••••", "••••cdef"))
        self.assertEqual((rows["TOK"]["length"], preview("short")), (len(JWT), "••••"))
        log = (f"GET https://site.com/?t={JWT} and {quote(JWT, safe='')} and {quote_plus(JWT)} "
               f"site-key-long-value abc12 https://my.site/page")
        out = v.redact(log)
        for form in (JWT, quote(JWT, safe=""), quote_plus(JWT), "site-key-long-value"):
            self.assertNotIn(form, out)
        self.assertIn("<TOK>", out)
        self.assertIn("<SITE_KEY>", out)
        self.assertIn("abc12", out)  # too short to hide
        self.assertIn("https://my.site/page", out)  # not a secret
        for odd in (None, "", 5):
            self.assertEqual(v.redact(odd), odd)

    async def test_one_masker_for_logs_and_job_text(self):
        v = self.v
        await v.put(SHARED, "TOK", value=JWT, hosts="site.com")
        masker = masking.Masker(["deployment-secret"])
        masker.add_redactor(v.redact)
        masker.add_redactor(v.redact)  # once is enough
        masked = masker(f'yt-dlp "https://site.com/{JWT}" --add-header "x-jwt-token: zzz" -N 8 deployment-secret')
        self.assertEqual(masked.count("<TOK>"), 1)
        self.assertNotIn(JWT, masked)
        self.assertNotIn("zzz", masked)
        self.assertIn("-N 8", masked)
        self.assertNotIn("deployment-secret", masked)

        def broken(text):
            raise RuntimeError("no")
        masker.add_redactor(broken)
        self.assertNotIn(JWT, masker(JWT))
        masker.remove_redactor(v.redact)
        masker.remove_redactor(broken)
        self.assertIn(JWT, masker(JWT))
        # the log ring, through the module-wide masker the app uses
        handlers = logging.getLogger().handlers[:]
        level = logging.getLogger().level
        masking.mask.add_redactor(v.redact)
        logs = LogSystem(self.folder / "logs", "INFO", masking.mask)
        try:
            logging.getLogger("telebatch.test").info("fetching https://site.com/v?t=%s", JWT)
            await v.put(SHARED, "TOK", value="a-new-value-here", hosts="site.com")
            logging.getLogger("telebatch.test").info("old %s new %s", JWT, "a-new-value-here")
        finally:
            logs.stop()
            masking.mask.remove_redactor(v.redact)
            logging.getLogger().handlers[:] = handlers
            logging.getLogger().setLevel(level)
        lines = [e["msg"] for e in logs.ring.entries if e["src"] == "test"]
        self.assertEqual(lines, ["fetching https://site.com/v?t=<TOK>", "old <TOK> new <TOK>"],
                         "a replaced value stays hidden: a running download may still print it")
        self.assertNotIn(JWT, logs.path.read_text(encoding="utf-8"))

    async def test_declared_variables(self):
        def clean(raw):
            if not raw.lower().startswith("key-"):
                raise ValueError("Value: a site key starts with key-.")
            return raw.lower()
        specs = [VarSpec("SITE_KEY", "Site key", "From your account page", clean=clean), VarSpec("1 bad"),
                 VarSpec("SITE_KEY", "again")]
        with self.assertLogs("telebatch.variables", "WARNING"):
            v = await self.fresh(specs)
        self.assertEqual(list(v.specs), ["SITE_KEY"])
        self.assertEqual(v.describe(), [{
            "name": "SITE_KEY", "scope": "shared", "declared": True, "set": False, "secret": True,
            "label": "Site key", "help": "From your account page", "preview": "", "length": 0, "hosts": [],
            "header": "", "note": "", "updated": 0}])
        await self.refused(v.put(SHARED, "SITE_KEY", value="nope-123"), "starts with key-")
        await v.put(SHARED, "SITE_KEY", value="KEY-ABCDEF", hosts="site.com", header="X-Key")
        row = v.describe()[0]
        self.assertEqual((row["hosts"], row["header"], v.get(1, "SITE_KEY")), ([], "", "key-abcdef"))
        self.assertNotIn("key-abcdef", v.expand(1, "https://site.com/{{SITE_KEY}}"))
        self.assertEqual(v.headers_for(1, "https://site.com/"), {})
        await v.put(4, "SITE_KEY", value="key-personal")  # a user's own key for the same plugin
        self.assertEqual((v.get(4, "SITE_KEY"), v.get(1, "SITE_KEY")), ("key-personal", "key-abcdef"))

    # ── the scheduler ───────────────────────────────────────────────
    async def test_filled_only_for_the_download(self):
        v = self.v
        await v.put(SHARED, "TOK", value="first-token-value", hosts="x.com")
        source = FakeSource()
        core = self.c
        scheduler = Scheduler(core.settings, core.store, Registry([source]), FakeStorage(), http=None, variables=v)
        await scheduler.start()
        try:
            items = parse_batch("A: http://x.com/a?t={{ TOK }}\nB: http://x.com/b/{{MISSING}}\n"
                                "C: http://evil.com/c?t={{TOK}}").items
            run = await scheduler.submit(5, "Vars", items)
            await self.wait_for(lambda: not scheduler.runs and not scheduler._background)
            self.assertEqual(dict(run.counts), {Outcome.UPLOADED: 1, Outcome.FAILED: 2})
            self.assertEqual(source.started, ["http://x.com/a?t=first-token-value"], "no source for a broken link")
            failures, _ = await core.store.failures_page()
            reasons = {f["url"]: f["reason"] for f in failures}
            self.assertEqual(reasons, {
                "http://x.com/b/{{MISSING}}": "variable MISSING is not set (add it with /var or on the dashboard)",
                "http://evil.com/c?t={{TOK}}": "variable TOK may not be sent to evil.com (its domains: x.com)"})
            rows, _ = await core.store.items_page(run.batch_id)
            self.assertEqual(rows[0]["url"], "http://x.com/a?t={{TOK}}")
            text = json.dumps([rows, failures])
            self.assertNotIn("first-token-value", text)
            # a new token: the same file (already in the library), and a retry uses the new value
            await v.put(SHARED, "TOK", value="second-token-value", hosts="x.com")
            run = await scheduler.submit(5, "Vars", items[:1])
            await self.wait_for(lambda: not scheduler.runs and not scheduler._background)
            self.assertEqual(dict(run.counts), {Outcome.EXISTING: 1})
            await v.put(SHARED, "MISSING", value="now-it-is-set", hosts="x.com")
            await scheduler.retry(user_id=5)
            await self.wait_for(lambda: not scheduler.runs and not scheduler._background)
            self.assertIn("http://x.com/b/now-it-is-set", source.started)
            self.assertNotIn("http://evil.com/c?t=second-token-value", source.started)
        finally:
            await scheduler.stop()

    async def test_jobs_wait_until_the_variables_are_loaded(self):
        v = Variables(self.c.store)
        source = FakeSource()
        core = self.c
        scheduler = Scheduler(core.settings, core.store, Registry([source]), FakeStorage(), http=None, variables=v)
        await scheduler.start()
        try:
            await self.v.put(SHARED, "TOK", value="loaded-later", hosts="x.com")
            await scheduler.submit(5, "Wait", parse_batch("A: http://x.com/a/{{TOK}}").items)
            await asyncio.sleep(0.1)
            self.assertEqual(source.started, [])
            await v.load()
            await self.wait_for(lambda: not scheduler.runs and not scheduler._background)
            self.assertEqual(source.started, ["http://x.com/a/loaded-later"])
        finally:
            await scheduler.stop()

    # ── batch files ─────────────────────────────────────────────────
    def test_batch_files_keep_placeholders_whole(self):
        parsed = parse_batch("Intro: https://site.com/v.m3u8?t={{ TOK }}&x=1\n"
                             "https://site.com/a/{{TOK}}\nhttps://site.com/{{  TOK }}/\nhttps://site.com/{{ low }}")
        self.assertEqual([i.url for i in parsed.items], ["https://site.com/v.m3u8?t={{TOK}}&x=1",
                                                         "https://site.com/a/{{TOK}}", "https://site.com/{{TOK}}/",
                                                         "https://site.com/{{"])
        self.assertEqual([i.title for i in parsed.items[:3]], ["Intro", "a", "site.com"])
        self.assertEqual(title_from_url("https://site.com/{{TOK}}/lecture-1.mp4?t={{TOK}}"), "lecture-1")


class _MapResolver(aiohttp.abc.AbstractResolver):
    """Every name is this machine: lets tests use real domain names."""

    async def resolve(self, host, port=0, family=socket.AF_INET):
        return [{"hostname": host, "host": "127.0.0.1", "port": port, "family": socket.AF_INET, "proto": 0,
                 "flags": 0}]

    async def close(self):
        pass


class SourceHeadersTest(CoreTest):
    """The direct source and yt-dlp against a server on this machine."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.seen: list[tuple[str, str, dict]] = []
        app = web.Application()
        app.router.add_get("/{name:.*}", self.serve)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        await web.TCPSite(self.runner, "127.0.0.1", 0, shutdown_timeout=0.1).start()
        self.port = self.runner.addresses[0][1]
        self.http = aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=_MapResolver()))
        self.c = self.core()
        await self.c.__aenter__()
        self.v = Variables(self.c.store)
        await self.v.load()
        self.served = self.folder / "served"
        self.served.mkdir()

    async def asyncTearDown(self):
        await self.c.__aexit__()
        await self.http.close()
        await self.runner.cleanup()

    async def serve(self, request: web.Request):
        name = request.match_info["name"]
        host = request.headers.get("Host", "").split(":")[0]
        self.seen.append((host, name, dict(request.headers)))
        if name == "away":
            raise web.HTTPFound(f"http://other.test:{self.port}/notes.pdf")
        if name == "back":
            raise web.HTTPFound(f"http://cdn.site.test:{self.port}/notes.pdf")
        if name.startswith("auth/"):
            if request.headers.get("X-Api-Key") != "sekrit-key-123":
                return web.Response(status=403)
            name = name.removeprefix("auth/")
        if (self.served / name).is_file():
            return web.FileResponse(self.served / name)
        if host == "site.test" and request.headers.get("Authorization") != "Bearer sekrit-value-123":
            return web.Response(status=401)
        return web.Response(body=b"%PDF " * 1000, content_type="application/pdf")

    def context(self, url: str, user: int = 1) -> FetchContext:
        work = self.folder / "work"
        work.mkdir(exist_ok=True)
        job = Job(user, "b", "B", 1, "Notes", url, "f", "720", Lane.LIGHT)
        problem = self.v.problem(user, url)
        self.assertEqual(problem, "")
        return FetchContext(job, work, replace(SETTINGS, data_dir=self.folder), self.http,
                            filled_url=self.v.expand(user, url), variables=self.v)

    async def test_direct_sends_headers_to_listed_hosts_only(self):
        await self.v.put(SHARED, "AUTH", value="Bearer sekrit-value-123", hosts="site.test", header="Authorization")
        await self.v.put(SHARED, "ENC", value="gzip", hosts="site.test", header="Accept-Encoding")
        await self.v.put(SHARED, "QV", value="query-value-1", hosts="site.test")
        ctx = self.context(f"http://site.test:{self.port}/notes.pdf?q={{{{QV}}}}")
        got = await DirectSource().fetch(ctx)
        self.assertEqual(got.path.read_bytes(), b"%PDF " * 1000)
        host, name, headers = self.seen[-1]
        self.assertEqual((host, headers["Authorization"]), ("site.test", "Bearer sekrit-value-123"))
        self.assertEqual(headers["Accept-Encoding"], "identity", "the source's own header wins")
        self.assertEqual(ctx.job.url, f"http://site.test:{self.port}/notes.pdf?q={{{{QV}}}}")
        # a redirect to a host that is not listed loses the header, one back gets it again
        self.seen.clear()
        await DirectSource().fetch(self.context(f"http://site.test:{self.port}/away"))
        self.assertEqual([(h, "Authorization" in hd) for h, _, hd in self.seen],
                         [("site.test", True), ("other.test", False)])
        self.seen.clear()
        await DirectSource().fetch(self.context(f"http://other.test:{self.port}/back"))
        self.assertEqual([(h, "Authorization" in hd) for h, _, hd in self.seen],
                         [("other.test", False), ("cdn.site.test", True)])
        # without the variable the server says no
        await self.v.delete(SHARED, "AUTH")
        with self.assertRaisesRegex(PermanentError, "401"):
            await DirectSource().fetch(self.context(f"http://site.test:{self.port}/notes.pdf"))

    async def test_context_helpers(self):
        await self.v.put(SHARED, "KEY", value="shared-key-1")
        await self.v.put(7, "KEY", value="own-key-123")
        await self.v.put(SHARED, "AUTH", value="Bearer x-123456", hosts="site.test", header="Authorization")
        ctx = self.context("http://site.test/a.pdf", user=7)
        self.assertEqual((ctx.var("KEY"), ctx.var("NOPE")), ("own-key-123", ""))
        self.assertEqual(ctx.headers_for(), {"Authorization": "Bearer x-123456"})
        self.assertEqual(ctx.headers_for("http://elsewhere.test/"), {})
        plain = FetchContext(ctx.job, ctx.work_dir, ctx.settings, self.http)
        self.assertEqual((plain.url, plain.var("KEY"), plain.headers_for()), ("http://site.test/a.pdf", "", {}))

    def test_ytdlp_gets_headers_in_a_private_file(self):
        work = self.folder / "w"
        work.mkdir()
        self.assertEqual(YtDlpSource.header_config(work, {}), [])
        extra = YtDlpSource.header_config(work, {"Authorization": "Bearer a-b.c/d=", "X-Key": "k$`#1 2"})
        self.assertEqual(extra, ["--config-locations", str((work / ".vars.conf").resolve())])
        self.assertEqual((work / ".vars.conf").read_text(encoding="utf-8"),
                         '--add-header "Authorization:Bearer a-b.c/d="\n--add-header "X-Key:k$`#1 2"\n')
        import shlex
        self.assertEqual(shlex.split((work / ".vars.conf").read_text(), comments=True),
                         ["--add-header", "Authorization:Bearer a-b.c/d=", "--add-header", "X-Key:k$`#1 2"])
        ctx = FetchContext(Job(1, "b", "B", 1, "T", "https://x.com/v", "f", "720", Lane.HEAVY), work, SETTINGS, None)
        command = YtDlpSource().command(ctx, extra)
        self.assertEqual(command[-4:], ["--config-locations", extra[1], "--", "https://x.com/v"])

    @unittest.skipUnless(__import__("shutil").which("ffmpeg"), "needs ffmpeg")
    async def test_ytdlp_sends_the_headers(self):
        import shutil
        import subprocess
        ffmpeg = shutil.which("ffmpeg")
        clip = self.served / "clip.mp4"
        subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=10",
                        "-t", "2", "-c:v", "libx264", "-preset", "ultrafast", "-g", "10", "-pix_fmt", "yuv420p", "-y",
                        str(clip)], check=True)
        subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-i", str(clip), "-c", "copy", "-hls_time", "1",
                        "-hls_list_size", "0", str(self.served / "live.m3u8")], check=True)
        # yt-dlp resolves names itself, so this runs against 127.0.0.1: an IP
        # address never gets variables, the headers are handed over directly.
        url = f"http://127.0.0.1:{self.port}/auth/live.m3u8"
        job = Job(1, "b", "B", 1, "Clip", url, "f", "720", Lane.HEAVY)
        work = self.folder / "yt"
        work.mkdir()
        ctx = FetchContext(job, work, replace(SETTINGS, data_dir=self.folder), self.http)
        ctx.headers_for = lambda url=None: {"X-Api-Key": "sekrit-key-123"}
        masking.mask.add_redactor(self.v.redact)
        try:
            await self.v.put(SHARED, "API_KEY", value="sekrit-key-123", hosts="site.test", header="X-Api-Key")
            got = await YtDlpSource().fetch(ctx)
        finally:
            masking.mask.remove_redactor(self.v.redact)
        self.assertEqual((got.kind, got.path.suffix), ("video", ".mp4"))
        self.assertIn("--config-locations", ctx.job.command)
        self.assertNotIn("sekrit-key-123", ctx.job.command)
        fragments = [hd.get("X-Api-Key") for _, name, hd in self.seen if name.endswith(".ts")]
        self.assertTrue(fragments and set(fragments) == {"sekrit-key-123"}, fragments)
        work2 = self.folder / "yt2"
        work2.mkdir()
        with self.assertRaisesRegex(Exception, "403"):
            await YtDlpSource().fetch(FetchContext(job, work2, ctx.settings, self.http))


class RegistryTest(unittest.TestCase):
    def test_sources_declare_variables(self):
        class One(Source):
            name = "one"
            variables = (VarSpec("ONE_KEY", "One"), VarSpec("SHARED_KEY", "first"))

            def score(self, url):
                return 0

            async def fetch(self, ctx) -> Fetched:
                raise NotImplementedError

        class Two(One):
            name = "two"
            variables = (VarSpec("SHARED_KEY", "second"), "junk")

        with self.assertLogs("telebatch.sources", "WARNING"):
            found = Registry([One(), Two(), DirectSource()]).declared()
        self.assertEqual([(s.name, s.label) for s in found], [("ONE_KEY", "One"), ("SHARED_KEY", "first")])


if __name__ == "__main__":
    unittest.main()
