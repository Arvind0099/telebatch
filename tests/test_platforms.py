"""Running anywhere: JavaScript runtimes for yt-dlp, where TeleBatch runs,
system numbers that never raise, `check`, and Windows process handling."""
import asyncio
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

import psutil

from telebatch import __main__ as cli
from telebatch import app as app_module
from telebatch.config import ConfigError, Settings
from telebatch.core.models import Job, Lane
from telebatch.sources import FetchContext
from telebatch.sources.ytdlp import YtDlpSource
from telebatch.utils import host, jsruntime, system, winjob
from telebatch.utils.jsruntime import Runtime

NEW, OLD = "2026.07.04", "2025.10.22"
DENO = Runtime("deno", "/usr/bin/deno", "2.5.6")
NODE = Runtime("node", "/usr/bin/node", "22.11.0")
OLD_NODE = Runtime("node", "/usr/bin/node", "20.14.0", supported=False)
BUN = Runtime("bun", "/opt/bun", "1.2.20")
NONE = [Runtime("deno"), Runtime("node"), Runtime("quickjs"), Runtime("bun")]


def runtimes(*found: Runtime) -> list[Runtime]:
    by_name = {r.name: r for r in found}
    return [by_name.get(r.name, r) for r in NONE]


class JsRuntimeSetting(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(jsruntime.parse(""), ["auto"])
        self.assertEqual(jsruntime.parse(" Auto "), ["auto"])
        self.assertEqual(jsruntime.parse("none"), ["none"])
        self.assertEqual(jsruntime.parse("Node, deno,node"), ["node", "deno"])
        self.assertEqual(jsruntime.parse(r"node:C:\Program Files\nodejs\node.exe"),
                         [r"node:C:\Program Files\nodejs\node.exe"])  # a Windows path keeps its colon and spaces
        self.assertEqual(jsruntime.parse("quickjs:/opt/qjs"), ["quickjs:/opt/qjs"])
        for wrong in ("java", "auto,node", "node,", ":/usr/bin/node"):
            with self.assertRaises(ValueError, msg=wrong):
                jsruntime.parse(wrong)

    def test_config(self):
        self.assertEqual(Settings.from_env({}, demo=True).js_runtimes, "auto")
        self.assertEqual(Settings.from_env({"JS_RUNTIMES": "node"}, demo=True).js_runtimes, "node")
        with self.assertRaises(ConfigError) as caught:
            Settings.from_env({"JS_RUNTIMES": "rhino"}, demo=True)
        self.assertIn("JS_RUNTIMES", str(caught.exception))

    def test_auto_takes_what_is_installed(self):
        self.assertEqual(jsruntime.args("auto", runtimes(DENO, NODE), NEW), [])  # yt-dlp's own default
        self.assertEqual(jsruntime.args("auto", runtimes(NODE), NEW), ["--js-runtimes", "node"])
        self.assertEqual(jsruntime.args("auto", runtimes(NODE, BUN), NEW),
                         ["--js-runtimes", "node", "--js-runtimes", "bun"])
        self.assertEqual(jsruntime.args("auto", runtimes(OLD_NODE), NEW), [])  # too old: not offered
        self.assertEqual(jsruntime.args("auto", runtimes(), NEW), [])
        old_deno = Runtime("deno", "/usr/bin/deno", "1.46.0", supported=False)
        self.assertEqual(jsruntime.args("auto", runtimes(old_deno, NODE), NEW), ["--js-runtimes", "node"])

    def test_explicit_and_none(self):
        self.assertEqual(jsruntime.args("none", runtimes(DENO), NEW), ["--no-js-runtimes"])
        self.assertEqual(jsruntime.args("node", runtimes(DENO), NEW), ["--no-js-runtimes", "--js-runtimes", "node"])
        self.assertEqual(jsruntime.args("node:/opt/n/node,deno", runtimes(), NEW),
                         ["--no-js-runtimes", "--js-runtimes", "node:/opt/n/node", "--js-runtimes", "deno"])

    def test_an_old_ytdlp_gets_no_option(self):
        """It would refuse the unknown option, and with it every download."""
        for version in (OLD, ""):
            self.assertEqual(jsruntime.args("node", runtimes(NODE), version), [])
            self.assertFalse(jsruntime.summary("auto", runtimes(NODE), version)[0])
        self.assertTrue(jsruntime.ytdlp_supports("2026.7.4.232000.dev0"))
        self.assertTrue(jsruntime.ytdlp_supports("2025.11.12"))

    def test_summary(self):
        ok, text = jsruntime.summary("auto", runtimes(NODE, BUN), NEW)
        self.assertTrue(ok)
        self.assertIn("node 22.11.0 at /usr/bin/node", text)
        self.assertIn("also bun 1.2.20", text)
        ok, text = jsruntime.summary("auto", runtimes(OLD_NODE), NEW)
        self.assertFalse(ok)
        self.assertIn("node 20.14.0 (too old)", text)
        self.assertFalse(jsruntime.summary("none", runtimes(DENO), NEW)[0])
        self.assertTrue(jsruntime.summary("deno", runtimes(DENO), NEW)[0])
        ok, text = jsruntime.summary("bun", runtimes(DENO), NEW)
        self.assertFalse(ok)
        self.assertIn("none of them is installed", text)
        self.assertTrue(jsruntime.summary("bun:/somewhere/bun", runtimes(), NEW)[0])


def fake_program(folder: Path, name: str, output: str, code: int = 0) -> None:
    """A program that prints `output` (Windows: a .cmd file; elsewhere a shell script)."""
    if sys.platform == "win32":
        lines = "".join(f"echo {line}\r\n" for line in output.splitlines())
        (folder / f"{name}.cmd").write_text(f"@echo off\r\n{lines}exit /b {code}\r\n")
    else:
        path = folder / name
        path.write_text("#!/bin/sh\n" + "".join(f"echo '{line}'\n" for line in output.splitlines()) + f"exit {code}\n")
        path.chmod(0o755)


class JsRuntimeProbe(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.addCleanup(setattr, jsruntime, "_found", None)

    async def test_versions_are_asked_for(self):
        fake_program(self.folder, "deno", "deno 1.46.3 (stable, release, x86_64-unknown-linux-gnu)\nv8 12.9")
        fake_program(self.folder, "node", "v24.1.0")
        fake_program(self.folder, "qjs", "QuickJS-ng version 0.10.1\nusage: qjs [options] [file]", code=1)
        found = {r.name: r for r in await jsruntime.probe(search=str(self.folder))}
        self.assertEqual((found["deno"].version, found["deno"].supported), ("1.46.3", False))
        self.assertEqual((found["node"].version, found["node"].supported), ("24.1.0", True))
        self.assertTrue(found["quickjs"].usable)  # every QuickJS-ng will do, whatever its number
        self.assertIn("(ng)", found["quickjs"].version)
        self.assertEqual(found["bun"].path, "")
        # remembered for the command line: deno is too old, so node and quickjs are offered
        self.assertEqual(jsruntime.args("auto", ytdlp=NEW),
                         ["--js-runtimes", "node", "--js-runtimes", "quickjs"])

    async def test_old_quickjs_and_silent_programs(self):
        fake_program(self.folder, "qjs", "QuickJS version 2021-03-27\nusage: qjs", code=1)
        fake_program(self.folder, "bun", "")
        found = {r.name: r for r in await jsruntime.probe(search=str(self.folder))}
        self.assertFalse(found["quickjs"].usable)
        self.assertTrue(found["bun"].usable)  # found, version unknown: yt-dlp decides
        self.assertEqual(found["bun"].version, "")

    async def test_nothing_installed(self):
        found = await jsruntime.probe(search=str(self.folder))
        self.assertFalse(any(r.path for r in found))
        ok, text = jsruntime.summary("auto", found, NEW)
        self.assertFalse(ok)
        self.assertIn("no JavaScript runtime", text)


class YtDlpHook(unittest.TestCase):
    def command(self, setting: str) -> list[str]:
        settings = replace(Settings.from_env({}, demo=True), js_runtimes=setting)
        job = Job(user_id=1, batch_id="b", batch_name="b", position=1, title="t",
                  url="https://www.youtube.com/watch?v=dQw4w9WgXcQ", file_id="youtube:dQw4w9WgXcQ", quality="720",
                  lane=Lane.HEAVY)
        ctx = FetchContext(job=job, work_dir=Path("work"), settings=settings, http=None)
        return YtDlpSource().command(ctx)

    def test_options_come_before_the_link(self):
        with mock.patch.object(jsruntime, "ytdlp_version", return_value=NEW), \
                mock.patch.object(jsruntime, "_found", runtimes(NODE)):
            argv = self.command("auto")
        self.assertEqual(argv[-2:], ["--", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"])
        self.assertEqual(argv[argv.index("--js-runtimes") + 1], "node")
        self.assertLess(argv.index("--js-runtimes"), argv.index("--"))
        self.assertNotIn("/usr/bin/node", " ".join(argv))  # names only: no home folders in the log
        with mock.patch.object(jsruntime, "ytdlp_version", return_value=NEW):
            self.assertIn("--no-js-runtimes", self.command("none"))
        with mock.patch.object(jsruntime, "ytdlp_version", return_value=OLD):
            self.assertNotIn("--no-js-runtimes", self.command("none"))


class Where(unittest.TestCase):
    def test_detect(self):
        termux_prefix = {"PREFIX": "/data/data/com.termux/files/usr"}
        self.assertEqual(host.detect(termux_prefix, "linux", False), "termux")
        self.assertEqual(host.detect({}, "android", False), "termux")  # Termux on Python 3.13+
        self.assertEqual(host.detect({"TERMUX_VERSION": "0.118.3"}, "linux", False), "termux")
        self.assertEqual(host.detect({"DYNO": "web.1"}, "linux", True), "heroku")
        self.assertEqual(host.detect({"RENDER": "true"}, "linux", True), "render")
        self.assertEqual(host.detect({"VERCEL": "1"}, "linux", False), "vercel")
        self.assertEqual(host.detect({}, "win32", False), "windows")
        self.assertEqual(host.detect({}, "darwin", False), "macos")
        self.assertEqual(host.detect({}, "linux", True), "container")
        self.assertEqual(host.detect({}, "linux", False), "linux")
        self.assertEqual(Settings.from_env({"DYNO": "web.1"}, demo=True).runs_on, "heroku")

    def test_hints(self):
        base = Settings.from_env({}, demo=True)
        serious = [h.text for h in host.hints(replace(base, runs_on="heroku")) if h.serious]
        self.assertTrue(any("MONGO_URI" in t for t in serious))
        self.assertTrue(any("TRUST_PROXY" in t for t in serious))
        done = replace(base, runs_on="heroku", mongo_uri="mongodb://x", trust_proxy=True)
        self.assertFalse([h for h in host.hints(done) if h.serious])
        self.assertTrue(any("sleep" in h.text for h in host.hints(done)))
        render = [h.text for h in host.hints(replace(base, runs_on="render")) if h.serious]
        self.assertTrue(any("persistent disk" in t for t in render))
        termux = " ".join(h.text for h in host.hints(replace(base, runs_on="termux", port=8099)))
        self.assertIn("termux-wake-lock", termux)
        self.assertIn("http://127.0.0.1:8099", termux)
        windows = [h.text for h in host.hints(replace(base, runs_on="windows", host="0.0.0.0"))]
        self.assertTrue(any("autostart.ps1 -OpenPort" in t for t in windows))
        self.assertTrue(host.hints(replace(base, runs_on="vercel"))[0].serious)
        self.assertEqual(host.hints(replace(base, runs_on="container")), [])


def deny(*args, **kwargs):
    raise PermissionError(13, "Permission denied: '/proc/stat'")


class Numbers(unittest.TestCase):
    """Android hides /proc from apps: nothing may raise."""

    def test_snapshot_survives_unreadable_proc(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "telebatch.db"
            with mock.patch.object(psutil, "cpu_percent", deny), \
                    mock.patch.object(system._PROCESS, "children", side_effect=psutil.AccessDenied(1)), \
                    mock.patch.object(system._PROCESS, "memory_info", deny):
                info = system.snapshot(Path(folder), db)
            self.assertEqual((info["cpu"], info["memory_mb"], info["processes"], info["db_size"]), (0.0, 0, 1, 0))
            with mock.patch.object(system, "_PROCESS", None), mock.patch.object(system.shutil, "disk_usage", deny):
                info = system.snapshot(Path(folder), db)
            self.assertEqual((info["disk_free_gb"], info["disk_used_pct"]), (0, 0))
            with mock.patch.object(psutil, "virtual_memory", deny), mock.patch.object(system, "_LIMIT", 0):
                self.assertEqual(system.machine_memory_mb(), 0)
            with mock.patch.object(system, "_LIMIT", 256):
                self.assertEqual(system.machine_memory_mb(), 256)  # the container's limit, if lower

    def test_snapshot_counts_children(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            with tempfile.TemporaryDirectory() as folder:
                info = system.snapshot(Path(folder), Path(folder) / "x.db")
            self.assertGreaterEqual(info["processes"], 2)
            self.assertGreater(info["memory_mb"], 0)
        finally:
            child.kill()
            child.wait()


class Check(unittest.TestCase):
    def run_check(self, **changes) -> tuple[bool, str]:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            settings = replace(Settings.from_env({}, demo=True), data_dir=Path(folder), **changes)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                good = asyncio.run(cli.check(settings))
            return good, out.getvalue()

    def test_termux_without_proc(self):
        with mock.patch.object(psutil, "cpu_percent", deny), mock.patch.object(psutil, "virtual_memory", deny), \
                mock.patch.object(system, "_LIMIT", 0):
            good, out = self.run_check(runs_on="termux")
        self.assertTrue(good)
        self.assertIn("running on Termux (Android)", out)
        self.assertIn("termux-wake-lock", out)
        self.assertIn("JavaScript", out)
        self.assertNotIn("  memory ", out)  # unknown on Android: no line rather than a wrong one

    def test_hints_warn_but_only_vercel_fails(self):
        _, out = self.run_check(runs_on="heroku")
        self.assertIn("WARN", out)
        self.assertIn("MONGO_URI", out)
        good, out = self.run_check(runs_on="vercel")
        self.assertFalse(good)
        self.assertIn("FAIL  running on Vercel", out)

    def test_memory_and_slots(self):
        with mock.patch.object(system, "machine_memory_mb", return_value=512):
            _, out = self.run_check(heavy_slots=2)
            self.assertIn("HEAVY_SLOTS=1 below 1 GB", out)
            _, out = self.run_check(heavy_slots=1)
            self.assertIn("OK    memory 512 MB, HEAVY_SLOTS=1", out)
        with mock.patch.object(system, "machine_memory_mb", return_value=961):  # a "1 GB" server
            _, out = self.run_check(heavy_slots=2)
            self.assertIn("OK    memory 961 MB, HEAVY_SLOTS=2", out)


class Restart(unittest.TestCase):
    def test_exec_where_there_is_exec(self):
        with mock.patch.object(app_module.sys, "platform", "linux"), mock.patch.object(app_module.os, "execv") as execv:
            app_module.restart_process(["/venv/bin/python", "-m", "telebatch", "demo"])
        execv.assert_called_once_with("/venv/bin/python", ["/venv/bin/python", "-m", "telebatch", "demo"])

    def test_windows_asks_start_ps1(self):
        with mock.patch.object(app_module.sys, "platform", "win32"), \
                mock.patch.dict(os.environ, {"TELEBATCH_SUPERVISOR": "start.ps1"}), \
                mock.patch.object(app_module.subprocess, "Popen") as popen:
            with self.assertRaises(SystemExit) as stopped:
                app_module.restart_process(["python.exe", "-m", "telebatch"])
        popen.assert_not_called()
        self.assertEqual(stopped.exception.code, app_module.RESTART_EXIT)
        self.assertIn("$code -eq 3", (Path(__file__).parents[1] / "deploy" / "windows" / "start.ps1").read_text())

    def test_windows_runs_a_child_and_waits_through_ctrl_c(self):
        child = mock.Mock()
        child.wait.side_effect = [KeyboardInterrupt, 3]  # Ctrl+C reaches both; the child stops by itself
        with mock.patch.object(app_module.sys, "platform", "win32"), mock.patch.dict(os.environ), \
                mock.patch.object(app_module.subprocess, "Popen", return_value=child) as popen, \
                mock.patch.object(app_module.os, "execv") as execv:
            os.environ.pop("TELEBATCH_SUPERVISOR", None)  # started by hand or by NSSM
            with self.assertRaises(SystemExit) as stopped:
                app_module.restart_process([r"C:\Program Files\Python\python.exe", "-m", "telebatch"])
        popen.assert_called_once_with([r"C:\Program Files\Python\python.exe", "-m", "telebatch"])
        execv.assert_not_called()
        self.assertEqual(stopped.exception.code, 3)


CHILD = """
import subprocess, sys, time
from telebatch.utils import winjob
print(winjob.kill_children_with_me() or "ok", flush=True)
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
print(child.pid, flush=True)
time.sleep(60)
"""


class WindowsJob(unittest.TestCase):
    @unittest.skipIf(sys.platform == "win32", "elsewhere")
    def test_only_windows(self):
        self.assertTrue(winjob.kill_children_with_me())

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_children_end_when_the_bot_is_killed(self):
        root = str(Path(__file__).resolve().parents[1])
        parent = subprocess.Popen([sys.executable, "-c", CHILD], stdout=subprocess.PIPE, text=True, cwd=root,
                                  env={**os.environ, "PYTHONPATH": root})
        try:
            self.assertEqual(parent.stdout.readline().strip(), "ok")
            pid = int(parent.stdout.readline())
            self.assertTrue(psutil.pid_exists(pid))
            parent.kill()  # what Task Manager and Task Scheduler's Stop do
            parent.wait()
            deadline = time.monotonic() + 10
            while psutil.pid_exists(pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertFalse(psutil.pid_exists(pid), "the child outlived the killed parent")
        finally:
            parent.kill()
            parent.stdout.close()
