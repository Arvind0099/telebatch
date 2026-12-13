"""The deploy files: they name real settings, and the scripts are well-formed
for the shell that runs them (line ends, syntax, shellcheck where installed)."""
import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REQUIRED = {"API_ID", "API_HASH", "BOT_TOKEN", "OWNER_ID", "STORAGE_CHAT"}
WINDOWS = sorted((ROOT / "deploy" / "windows").glob("*.ps1")) + sorted((ROOT / "deploy" / "windows").glob("*.bat"))
SHELL = sorted((ROOT / "deploy").rglob("*.sh"))
INSTALLERS = [ROOT / "deploy" / "linux" / "install.sh", ROOT / "deploy" / "linux" / "update.sh",
              ROOT / "deploy" / "termux" / "install.sh"]


def known_settings() -> set[str]:
    """Every variable config.py reads (env-only ones by name, live ones through
    their Setting's `env`), plus the two read outside Python."""
    from telebatch.config import TUNABLES

    source = (ROOT / "telebatch" / "config.py").read_text(encoding="utf-8")
    names = set(re.findall(r'\br\.\w+\(\s*"([A-Z][A-Z0-9_]+)"', source))
    assert len(names) > 20, "config.py reads its settings differently now: update this test"
    live = {t.env for t in TUNABLES if t.env}
    assert len(live) > 10, "live settings are declared differently now: update this test"
    return names | live | {"UPDATE_YTDLP", "DOMAIN"}  # deploy/entrypoint.sh, docker-compose.yml (Caddy)


def render_keys() -> dict[str, str]:
    """`- key: NAME` and what follows it, from render.yaml (no YAML library needed)."""
    text = (ROOT / "render.yaml").read_text(encoding="utf-8")
    keys = {}
    for block in re.split(r"\n\s*- key: ", text)[1:]:
        name, _, rest = block.partition("\n")
        keys[name.strip()] = rest.split("\n")[0].strip()
    return keys


class SettingsFiles(unittest.TestCase):
    def test_app_json(self):
        app = json.loads((ROOT / "app.json").read_text(encoding="utf-8"))
        self.assertEqual(app["stack"], "container")
        self.assertLessEqual(set(app["env"]), known_settings())
        self.assertEqual({k for k, v in app["env"].items() if v.get("required")}, REQUIRED)
        self.assertEqual(app["env"]["SECRET_KEY"]["generator"], "secret")
        self.assertEqual(app["formation"]["web"]["quantity"], 1)

    def test_render_yaml(self):
        keys = render_keys()
        self.assertLessEqual(set(keys), known_settings())
        for name in REQUIRED | {"MONGO_URI", "ADMIN_PASSWORD"}:
            self.assertEqual(keys.get(name), "sync: false", name)  # asked for, never in the repository
        self.assertEqual(keys["SECRET_KEY"], "generateValue: true")
        text = (ROOT / "render.yaml").read_text(encoding="utf-8")
        self.assertIn("healthCheckPath: /health", text)
        self.assertIn("runtime: docker", text)
        self.assertIn("numInstances: 1", text)
        self.assertIn('r.add_get("/health"', (ROOT / "telebatch" / "web" / "server.py").read_text(encoding="utf-8"))

    def test_env_example(self):
        text = (ROOT / ".env.example").read_text(encoding="utf-8")
        names = set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]+)=", text, re.M))
        self.assertLessEqual(names, known_settings() | {"TZ"})
        self.assertLessEqual(REQUIRED | {"JS_RUNTIMES"}, names)

    def test_documented(self):
        configuration = (ROOT / "docs" / "CONFIGURATION.md").read_text(encoding="utf-8")
        self.assertIn("`JS_RUNTIMES`", configuration)
        deploy = (ROOT / "docs" / "DEPLOY.md").read_text(encoding="utf-8")
        for section in ("## Docker Compose", "## Linux VPS", "## Windows", "## Heroku", "## Render",
                        "## Termux", "## Why not Vercel"):
            self.assertIn(section, deploy)
        for path in re.findall(r"\]\(\.\./([^)#]+)\)", deploy):
            self.assertTrue((ROOT / path).exists(), path)

    def test_compose_and_caddy(self):
        compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn("profiles: [https]", compose)
        self.assertIn("./deploy/caddy/Caddyfile:/etc/caddy/Caddyfile:ro", compose)
        self.assertIn("reverse_proxy bot:8080", (ROOT / "deploy" / "caddy" / "Caddyfile").read_text(encoding="utf-8"))

    def test_systemd_unit(self):
        unit = (ROOT / "deploy" / "telebatch.service").read_text(encoding="utf-8")
        self.assertIn("ExecStart=/opt/telebatch/.venv/bin/python -m telebatch", unit)
        self.assertIn("ReadWritePaths=/opt/telebatch/data", unit)
        self.assertNotRegex(unit, r"(?m)^EnvironmentFile=")  # the app reads .env itself; systemd parses it differently
        install = (ROOT / "deploy" / "linux" / "install.sh").read_text(encoding="utf-8")
        self.assertIn("User=telebatch", unit)
        for value in ("s#/opt/telebatch#", "s#^User=.*#"):
            self.assertIn(value, install, "install.sh fills these in: keep both files in step")

    def test_uvloop_only_where_it_runs(self):
        try:
            from packaging.requirements import Requirement
        except ImportError:
            self.skipTest("packaging is not installed")
        line = next(x for x in (ROOT / "requirements.txt").read_text().splitlines() if x.startswith("uvloop"))
        marker = Requirement(line.split("#")[0]).marker
        for platform, wanted in (("linux", True), ("darwin", True), ("win32", False), ("android", False)):
            self.assertEqual(marker.evaluate({"sys_platform": platform}), wanted, platform)


class Scripts(unittest.TestCase):
    def test_windows_scripts_are_crlf_and_ascii(self):
        self.assertEqual({p.name for p in WINDOWS}, {"install.ps1", "start.ps1", "autostart.ps1", "run.bat"})
        for path in WINDOWS:
            data = path.read_bytes()
            self.assertTrue(data.isascii(), f"{path.name}: Windows PowerShell 5.1 misreads UTF-8 without a BOM")
            self.assertNotIn(b"\n", data.replace(b"\r\n", b""), f"{path.name}: bare LF (cmd.exe misreads .bat files)")
            if path.suffix == ".ps1":
                self.assertNotRegex(data.decode(), r"\?\?|&&|\|\|", f"{path.name}: not in PowerShell 5.1")

    def test_shell_scripts_are_lf(self):
        for path in SHELL:
            data = path.read_bytes()
            self.assertNotIn(b"\r", data, path.name)
            self.assertTrue(data.startswith(b"#!/"), path.name)
        for path in INSTALLERS:
            self.assertIn("set -euo pipefail", path.read_text(encoding="utf-8"), path.name)

    def test_termux_leaves_deno_out(self):
        """requirements.txt asks for yt-dlp's deno extra, which has no build for
        Android: the Termux installer drops it (node runs the JavaScript there)."""
        script = (ROOT / "deploy" / "termux" / "install.sh").read_text(encoding="utf-8")
        self.assertIn("sed -E 's/^(yt-dlp\\[[^]]*),deno\\]/\\1]/'", script)
        line = next(x for x in (ROOT / "requirements.txt").read_text().splitlines() if x.startswith("yt-dlp"))
        self.assertIn(",deno]", line)
        self.assertEqual(re.sub(r"^(yt-dlp\[[^]]*),deno\]", r"\1]", line), "yt-dlp[default]")

    def test_installers_are_executable_in_git(self):
        if not shutil.which("git") or not (ROOT / ".git").exists():
            self.skipTest("not a git checkout")
        out = subprocess.run(["git", "ls-files", "-s", "--", *[p.relative_to(ROOT).as_posix() for p in INSTALLERS]],
                             cwd=ROOT, capture_output=True, text=True).stdout
        if not out.strip():
            self.skipTest("not committed yet")
        for line in out.splitlines():
            self.assertTrue(line.startswith("100755"), line)

    def test_bash_syntax(self):
        bash = shutil.which("bash")
        if not bash or (sys.platform == "win32" and "system32" in bash.lower()):  # WSL's stub, maybe no Linux
            self.skipTest("no bash")
        for path in SHELL:
            done = subprocess.run([bash, "-n", path.name], cwd=path.parent, capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, f"{path.name}: {done.stderr}")

    def test_shellcheck(self):
        shellcheck = shutil.which("shellcheck")
        if not shellcheck:
            self.skipTest("shellcheck is not installed")
        for path in SHELL:
            done = subprocess.run([shellcheck, "--format=gcc", path.name], cwd=path.parent,
                                  capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_powershell_parses(self):
        shell = shutil.which("powershell") or shutil.which("pwsh")
        if not shell:
            self.skipTest("no PowerShell")
        files = ", ".join("'" + str(p).replace("'", "''") + "'" for p in WINDOWS if p.suffix == ".ps1")
        script = (f"$bad = 0; foreach ($f in @({files})) {{ $e = $null; "
                  "[void][System.Management.Automation.Language.Parser]::ParseFile($f, [ref]$null, [ref]$e); "
                  "foreach ($x in $e) { Write-Output \"$f $($x.Extent.StartLineNumber): $($x.Message)\"; $bad++ } }; "
                  "exit $bad")
        done = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", script],
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
