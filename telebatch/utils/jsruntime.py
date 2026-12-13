"""JavaScript runtimes for yt-dlp.

Since November 2025 yt-dlp needs a JavaScript runtime to solve YouTube's
challenges (the scripts come with the yt-dlp-ejs package); without one
YouTube gives only some formats, or none. yt-dlp turns on only deno by
itself, but many machines have node instead (Termux, Windows desktops, most
Linux servers with a web stack). The JS_RUNTIMES setting decides:

    auto        every runtime yt-dlp supports that is installed (default)
    none        no JavaScript at all
    node,deno   exactly these; each may name its program: node:/opt/node/bin/node

`probe()` runs once at start (the versions need the programs started); the
yt-dlp command is built from its result by `args()`, which never blocks.
"""
from __future__ import annotations

import asyncio
import re
import shutil
import sysconfig
from dataclasses import dataclass
from functools import lru_cache
from importlib import metadata

from telebatch.utils import proc

# yt-dlp's names in its order of priority, and the program each one is.
PROGRAMS = {"deno": "deno", "node": "node", "quickjs": "qjs", "bun": "bun"}
# The oldest versions yt-dlp accepts (yt_dlp/utils/_jsruntime.py).
MINIMUM = {"deno": (2, 3, 0), "node": (22, 0, 0), "quickjs": (2023, 12, 9), "bun": (1, 2, 11)}
# How each program tells its version: arguments, pattern.
_VERSION = {
    "deno": (["--version"], r"^deno (\S+)"),
    "node": (["--version"], r"^v(\S+)"),
    "bun": (["--version"], r"^(\S+)"),
    "quickjs": (["--help"], r"^QuickJS(?:-ng)?\s+version\s+(\S+)"),  # no --version; --help exits 1
}
SINCE = (2025, 11, 12)  # the first yt-dlp with --js-runtimes


@dataclass(frozen=True)
class Runtime:
    name: str          # yt-dlp's name
    path: str = ""     # empty: not installed
    version: str = ""  # empty: not asked (or it didn't say)
    supported: bool = True

    @property
    def usable(self) -> bool:
        return bool(self.path) and self.supported

    def label(self) -> str:
        return f"{self.name} {self.version}".strip()


def parse(setting: str) -> list[str]:
    """JS_RUNTIMES as a list of yt-dlp arguments ('node' or 'node:/path');
    ["auto"] and ["none"] stand for themselves. ValueError if it is wrong."""
    text = (setting or "").strip()
    if text.lower() in ("", "auto"):
        return ["auto"]
    if text.lower() in ("none", "off"):
        return ["none"]
    out = []
    for part in text.split(","):  # not on spaces: "C:\Program Files\nodejs\node.exe"
        name, _, path = part.strip().partition(":")
        name = name.strip().lower()
        if name not in PROGRAMS:
            raise ValueError(f"{name or part.strip()!r} is not a JavaScript runtime yt-dlp knows "
                             f"(auto, none, or a list of {', '.join(PROGRAMS)})")
        out.append(f"{name}:{path.strip()}" if path.strip() else name)
    return list(dict.fromkeys(out))


def find(program: str, search: str | None = None) -> str:
    """Where yt-dlp would find a program: this Python's scripts folder first
    (a virtual environment's bin, where `pip install deno` puts it, even when
    the environment is not activated), then PATH."""
    if search is not None:
        return shutil.which(program, path=search) or ""
    scripts = sysconfig.get_path("scripts")
    return (scripts and shutil.which(program, path=scripts)) or shutil.which(program) or ""


def scan(search: str | None = None) -> list[Runtime]:
    """What is installed, without starting anything (versions unknown)."""
    return [Runtime(name, find(program, search)) for name, program in PROGRAMS.items()]


def _numbers(version: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", version)[:3])


async def _version(runtime: Runtime, timeout: float) -> Runtime:
    if not runtime.path:
        return runtime
    args, pattern = _VERSION[runtime.name]
    try:
        result = await proc.run([runtime.path, *args], timeout=timeout)
    except OSError:  # a program for another machine, or no longer there
        return Runtime(runtime.name, runtime.path, "", supported=False)
    found = re.search(pattern, result.out or result.err, re.M)
    if not found:
        return runtime
    version = found.group(1)
    if runtime.name == "quickjs" and "QuickJS-ng" in (result.out + result.err):
        return Runtime(runtime.name, runtime.path, f"{version} (ng)")  # every QuickJS-ng will do
    return Runtime(runtime.name, runtime.path, version, _numbers(version) >= MINIMUM[runtime.name])


_found: list[Runtime] | None = None


async def probe(timeout: float = 10, search: str | None = None) -> list[Runtime]:
    """Find the runtimes and ask each for its version. Remembered for `args()`."""
    global _found
    found = await asyncio.to_thread(scan, search)
    _found = list(await asyncio.gather(*(_version(r, timeout) for r in found)))
    return _found


def current() -> list[Runtime]:
    """What `probe()` found; before it ran, a quick look along PATH."""
    global _found
    if _found is None:
        _found = scan()
    return _found


@lru_cache(maxsize=1)
def ytdlp_version() -> str:
    """The yt-dlp that `python -m yt_dlp` starts (the container's fresh copy
    is first on the path), without importing it."""
    try:
        return metadata.version("yt-dlp")
    except metadata.PackageNotFoundError:
        return ""


def ytdlp_supports(version: str | None = None) -> bool:
    numbers = _numbers(ytdlp_version() if version is None else version)
    return bool(numbers) and numbers >= SINCE


def args(setting: str, runtimes: list[Runtime] | None = None, ytdlp: str | None = None) -> list[str]:
    """The yt-dlp options for JS_RUNTIMES. Names only: yt-dlp looks in the
    same places as `find()`, and command lines stay free of home folders."""
    if not ytdlp_supports(ytdlp):
        return []  # an old yt-dlp would refuse the option and every download with it
    wanted = parse(setting)
    if wanted == ["none"]:
        return ["--no-js-runtimes"]
    if wanted == ["auto"]:
        usable = [r for r in (current() if runtimes is None else runtimes) if r.usable]
        if not usable or usable[0].name == "deno":
            return []  # yt-dlp's own default already takes deno
        return [option for r in usable for option in ("--js-runtimes", r.name)]
    return ["--no-js-runtimes", *(option for item in wanted for option in ("--js-runtimes", item))]


def in_use(setting: str, runtimes: list[Runtime] | None = None) -> str:
    """The runtime yt-dlp gets under JS_RUNTIMES as people read it ("deno
    2.5.6", "node 22.11.0, deno"), "" when none. Never a path: this goes to
    the dashboard, the API and /cookies (cookies.tools())."""
    wanted = parse(setting)
    if wanted == ["none"]:
        return ""
    usable = [r for r in (current() if runtimes is None else runtimes) if r.usable]
    if wanted == ["auto"]:
        return usable[0].label() if usable else ""
    labels = []
    for item in wanted:
        name, _, path = item.partition(":")
        found = next((r for r in usable if r.name == name), None)
        if path:
            labels.append(name)  # its own program: yt-dlp checks it
        elif found:
            labels.append(found.label())
    return ", ".join(labels)


def summary(setting: str, runtimes: list[Runtime] | None = None, ytdlp: str | None = None) -> tuple[bool, str]:
    """One line for the boot log and `check`: is YouTube's JavaScript covered?"""
    runtimes = current() if runtimes is None else runtimes
    version = ytdlp_version() if ytdlp is None else ytdlp
    wanted = parse(setting)
    old = [f"{r.label()} (too old)" for r in runtimes if r.path and not r.supported]
    if not ytdlp_supports(version):
        return False, (f"yt-dlp {version or '(version unknown)'} has no --js-runtimes (since "
                       f"{'.'.join(map(str, SINCE))}): JS_RUNTIMES is not used")
    if wanted == ["none"]:
        return False, "JS_RUNTIMES=none: yt-dlp runs without JavaScript, YouTube gives only some formats or none"
    if wanted == ["auto"]:
        usable = [r for r in runtimes if r.usable]
        if not usable:
            return False, ("no JavaScript runtime for YouTube (deno 2.3+, node 22+, quickjs or bun"
                           + (f"; found {', '.join(old)}" if old else "") + "): YouTube gives only some formats or none")
        others = [r.label() for r in usable[1:]] + old
        return True, (f"JavaScript for YouTube: {usable[0].label()} at {usable[0].path}"
                      + (f" (also {', '.join(others)})" if others else ""))
    named = {item.partition(":")[0] for item in wanted}
    present = [r.label() for r in runtimes if r.name in named and r.usable]
    text = f"JS_RUNTIMES={','.join(wanted)}"
    if present:
        return True, f"{text}: {', '.join(present)} found"
    # A runtime given with its own path isn't looked for: yt-dlp is told where it is.
    if any(":" in item for item in wanted):
        return True, f"{text} (yt-dlp checks the path)"
    return False, f"{text}, but none of them is installed: YouTube gives only some formats or none"
