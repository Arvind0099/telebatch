"""The cookie jar: cleaning, the summary, rejection by generation, secrecy."""
import asyncio
import gzip
import http.cookiejar
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path

from telebatch import cookies
from telebatch.config import Settings
from telebatch.cookies import CookieError, CookieJar, clean, parse
from telebatch.utils import clock
from tests.helpers import CoreTest

NOW = 1_800_000_000
ROW = ".youtube.com\tTRUE\t/\tTRUE\t{exp}\t{name}\t{value}"


def row(name="SID", value="s3cr3t-value", exp=NOW + 40 * 86400, domain=".youtube.com"):
    return ROW.format(exp=exp, name=name, value=value).replace(".youtube.com", domain)


class CleanTest(unittest.TestCase):
    def test_what_yt_dlp_needs(self):
        text = "\ufeff\r\n\r\n" + row() + "\r\n#HttpOnly_" + row("HSID") + "\r" + row("theme", "") + "\n"
        jar = clean(text)
        lines = jar.split("\n")
        self.assertEqual(lines[0], "# Netscape HTTP Cookie File", "header inserted, BOM and empty lines gone")
        self.assertNotIn("\r", jar)
        self.assertTrue(jar.endswith("\n") and not jar.endswith("\n\n"))
        self.assertIn("#HttpOnly_" + row("HSID"), jar, "#HttpOnly_ rows are cookies, kept as they are")
        self.assertIn(row("theme", "") + "\n", jar, "the trailing tab of an empty value stays")
        self.assertEqual(len(row("theme", "").split("\t")), 7)
        self.assertEqual(clean(jar), jar, "idempotent")

    def test_existing_header_and_pasted_spaces(self):
        jar = clean("# HTTP Cookie File\n" + row().replace("\t", "  ") + "\n# a comment\n")
        self.assertTrue(jar.startswith("# HTTP Cookie File\n"), "an existing header is kept")
        self.assertIn(row(), jar, "spaces became tabs")
        self.assertIn("# a comment", jar)
        self.assertEqual(clean(""), "# Netscape HTTP Cookie File\n")

    def test_mozilla_cookie_jar_loads_it(self):
        """The loader yt-dlp uses refuses a file without the header."""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "c.txt"
            path.write_text(clean("\ufeff" + row().replace("\t", " ") + "\r\n" + row("theme", "")), encoding="utf-8")
            loaded = http.cookiejar.MozillaCookieJar(str(path))
            loaded.load(ignore_discard=True, ignore_expires=True)
            self.assertEqual(sorted(c.name for c in loaded), ["SID", "theme"])


class ParseTest(unittest.TestCase):
    def test_counts_and_expiry(self):
        text = clean("\n".join([
            row("SID", exp=NOW + 90 * 86400), "#HttpOnly_" + row("__Secure-3PSID", exp=NOW + 10 * 86400),
            row("PREF", exp=NOW + 5 * 86400),                 # YouTube, not a login cookie
            row("LOGIN_INFO", exp=0),                         # a session cookie: no date
            row("SAPISID", exp="soon"),                       # nonsense date: counted, no date
            row("sid", domain=".example.com"),                # another site
            "too\tfew\tfields", "# comment"]))
        info = parse(text)
        self.assertEqual((info["ok"], info["total"], info["youtube"], info["login"]), (True, 6, 5, 4))
        self.assertEqual(info["expires_at"], NOW + 10 * 86400, "the earliest login cookie")
        self.assertEqual(parse(clean(row("a", domain=".google.com")))["youtube"], 1)

    def test_nothing_usable(self):
        for text in ("", "hello", "# Netscape HTTP Cookie File\n# only comments", "a\tb\tc"):
            info = parse(clean(text))
            self.assertFalse(info["ok"], text)
            self.assertIn("Netscape format", info["error"])

    def test_any_site_is_accepted(self):
        info = parse(clean(row("session", domain=".example.org")))
        self.assertEqual((info["ok"], info["youtube"], info["login"]), (True, 0, 0))


class ToolsTest(unittest.TestCase):
    def test_lines(self):
        found = {"yt_dlp": "2026.07.04", "ejs": "0.8.0", "js": "deno 2.5.6"}
        self.assertEqual(cookies.tools_line(found),
                         "YouTube: yt-dlp 2026.07.04, challenge solver yt-dlp-ejs 0.8.0, JS runtime deno 2.5.6")
        self.assertFalse(cookies.tools_missing(found))
        self.assertIn("JS runtime node 22.11.0", cookies.tools_text({**found, "js": "node 22.11.0"}))
        missing = {"yt_dlp": "2026.07.04", "ejs": "", "js": ""}
        self.assertIn("yt-dlp-ejs MISSING, JS runtime MISSING (some or all formats missing", cookies.tools_line(missing))
        self.assertIn("— YouTube gives only some formats", cookies.tools_text(missing))
        self.assertTrue(cookies.tools_missing({**found, "js": ""}))
        self.assertEqual(set(cookies.tools()), {"yt_dlp", "ejs", "js"})

    def test_runtime_comes_from_jsruntime(self):
        """One lookup (utils/jsruntime.py): node counts when deno is missing,
        JS_RUNTIMES is followed, and no path reaches the dashboard or the API."""
        from unittest import mock

        from telebatch.utils import jsruntime
        from telebatch.utils.jsruntime import Runtime
        node = [Runtime("deno"), Runtime("node", "/usr/bin/node", "22.11.0"), Runtime("quickjs"), Runtime("bun")]
        with mock.patch.object(jsruntime, "_found", node):
            self.assertEqual(cookies.tools()["js"], "node 22.11.0")
            self.assertEqual(cookies.tools("none")["js"], "")
            self.assertEqual(cookies.tools("deno")["js"], "")
            self.assertEqual(cookies.tools("deno:/opt/deno/deno,node")["js"], "deno, node 22.11.0")
            self.assertNotIn("/", json.dumps(cookies.tools("node:/opt/node/bin/node")))
        old = [Runtime("deno", "/usr/bin/deno", "1.46.0", supported=False), *node[1:2]]
        self.assertEqual(jsruntime.in_use("auto", old), "node 22.11.0")
        self.assertEqual(jsruntime.in_use("auto", old[:1]), "")

    def test_check_names_them(self):
        """`python -m telebatch check`: listed, but optional (no FAIL of the whole check)."""
        from telebatch.__main__ import check
        from telebatch.utils import jsruntime
        self.addCleanup(clock.set_zone, "UTC")
        with tempfile.TemporaryDirectory() as folder:
            settings = replace(Settings.from_env({}, demo=True), data_dir=Path(folder))
            out = io.StringIO()
            with redirect_stdout(out):
                asyncio.run(check(settings))
        text = out.getvalue()
        self.assertIn("challenge solver yt-dlp-ejs", text)
        ok, line = jsruntime.summary("auto")
        self.assertIn(line, text)
        if not cookies.tools()["ejs"]:
            self.assertIn('optional, YouTube needs it: pip install "yt-dlp[default,deno]"', text)
        if not ok:
            self.assertIn("optional: install deno, or node 22 or newer", text)


class JarTest(CoreTest):
    async def test_save_describe_copy_and_reject(self):
        async with self.core() as core:
            now = [float(NOW)]
            jar = CookieJar(core.store, now=lambda: now[0])
            state = await jar.describe()
            self.assertEqual((state["set"], state["valid"], state["rejected_at"]), (False, False, None))
            self.assertIsNone(await jar.copy_for(self.folder))
            state = await jar.save(row().replace("\t", " ") + "\n" + row("HSID", exp=NOW + 3 * 86400))
            self.assertEqual((state["set"], state["valid"], state["total"], state["login"]), (True, True, 2, 2))
            self.assertEqual((state["expires_at"], state["days_left"]), (NOW + 3 * 86400, 3))
            self.assertNotIn("s3cr3t", json.dumps(state), "never a value")
            self.assertNotIn("SID", json.dumps(state), "never a name")
            stored = await core.store.get(cookies.KEY)
            self.assertTrue(stored.startswith("# Netscape HTTP Cookie File\n"), "stored cleaned")

            grant = await jar.copy_for(self.folder)
            self.assertEqual(grant.path.read_bytes().count(b"\r"), 0)
            self.assertIn("s3cr3t-value", grant.path.read_text())
            old = await jar.copy_for(self.folder)
            await jar.save(row(exp=NOW + 100 * 86400))           # a new jar …
            old.rejected()                                        # … a run with the OLD one fails later
            self.assertIsNone((await jar.describe())["rejected_at"], "an old jar never marks the new one")
            grant = await jar.copy_for(self.folder)
            now[0] += 60
            grant.rejected()
            self.assertEqual((await jar.describe())["rejected_at"], NOW + 60)
            self.assertIn("Rejected by YouTube", await jar.status_text())
            await jar.save(row())
            self.assertIsNone((await jar.describe())["rejected_at"], "a new jar clears it")
            grant = await jar.copy_for(self.folder)
            self.assertTrue(await jar.clear())
            grant.rejected()
            self.assertIsNone((await jar.describe())["rejected_at"], "clearing starts a new generation too")
            self.assertFalse(await jar.clear())
            self.assertFalse((await jar.describe())["set"])

    async def test_refusals(self):
        async with self.core() as core:
            jar = CookieJar(core.store)
            for text, status in ((None, 400), ("   ", 400), (["x"], 400), ("hello", 400),
                                 ("x" * (cookies.MAX_BYTES + 1), 413)):
                with self.assertRaises(CookieError) as caught:
                    await jar.save(text)
                self.assertEqual(caught.exception.status, status, repr(text)[:20])
            self.assertIsNone(await core.store.get(cookies.KEY), "nothing was saved")

            async def broken(*args):
                raise OSError("disk on fire: s3cr3t")
            core.store.set = broken
            with self.assertLogs("telebatch.cookies", "ERROR") as logged:
                with self.assertRaises(CookieError) as caught:
                    await jar.save(row())
            self.assertEqual(caught.exception.status, 503)
            self.assertNotIn("s3cr3t", "\n".join(logged.output), "only the type of the error is logged")

    async def test_status_text(self):
        async with self.core() as core:
            self.addCleanup(clock.set_zone, "UTC")
            clock.set_zone("Asia/Kolkata")
            jar = CookieJar(core.store, now=lambda: float(NOW))
            self.assertIn("not set", await jar.status_text())
            await jar.save(row(exp=NOW - 86400))
            self.assertIn("expired on", await jar.status_text())
            await jar.save(row(exp=NOW + 3 * 86400 + 60))
            self.assertIn("expire soon", await jar.status_text())
            await jar.save(row(exp=NOW + 30 * 86400))
            text = await jar.status_text()
            self.assertIn("valid until " + clock.fmt(NOW + 30 * 86400, "%d %b %Y"), text)
            self.assertIn("<b>1</b> cookie (1 YouTube/Google, 1 login)", text)
            await jar.save(row("theme", exp=NOW + 30 * 86400))
            self.assertIn("No YouTube login cookies", await jar.status_text())
            await core.store.set(cookies.KEY, "garbage")
            self.assertIn("invalid", await jar.status_text())
            self.assertIn("challenge solver", await jar.status_text())
            self.assertIn("robots.txt", cookies.howto_html())

    async def test_backups_leave_the_jar_out(self):
        async with self.core() as core:
            await CookieJar(core.store).save(row())
            path = self.folder / "b.db.gz"
            await core.store.make_backup(path)
            self.assertNotIn(b"s3cr3t-value", gzip.decompress(path.read_bytes()))


if __name__ == "__main__":
    unittest.main()
