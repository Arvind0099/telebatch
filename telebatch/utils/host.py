"""Where TeleBatch runs, and what is worth knowing there.

`detect()` is pure: the environment comes in as a mapping (config.py is the
only reader of os.environ). `hints()` turns the place and the settings into
advice for `python -m telebatch check` and the boot log. Every hint points to
the matching section of docs/DEPLOY.md.
"""
from __future__ import annotations

import sys
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from telebatch.config import Settings

NAMES = {
    "termux": "Termux (Android)", "windows": "Windows", "macos": "macOS", "linux": "Linux",
    "container": "a container (Docker or similar)", "heroku": "Heroku", "render": "Render", "vercel": "Vercel",
}


class Hint(NamedTuple):
    serious: bool  # True: something will go wrong; False: good to know
    text: str


def detect(env: Mapping[str, str], platform: str = sys.platform, container: bool | None = None) -> str:
    """termux, heroku, render, vercel, windows, macos, container or linux.
    Hosting platforms first: they run containers too."""
    if platform == "android" or "com.termux" in env.get("PREFIX", "") or env.get("TERMUX_VERSION"):
        return "termux"  # sys.platform is "android" on Termux's newer Pythons, "linux" on older ones
    if env.get("DYNO"):
        return "heroku"
    if env.get("RENDER") == "true":
        return "render"
    if env.get("VERCEL"):
        return "vercel"
    if platform == "win32":
        return "windows"
    if platform == "darwin":
        return "macos"
    if container is None:
        container = any(Path(p).exists() for p in ("/.dockerenv", "/run/.containerenv"))
    return "container" if container else "linux"


def hints(settings: Settings, where: str | None = None) -> list[Hint]:
    where = settings.runs_on if where is None else where
    out: list[Hint] = []
    name = NAMES.get(where, where)
    if where == "vercel":
        out.append(Hint(True, "Vercel can't run TeleBatch: no lasting process, no ffmpeg, no disk that stays "
                              "(docs/DEPLOY.md, 'Why not Vercel')"))
    if where in ("heroku", "render"):
        if not settings.mongo_uri:
            out.append(Hint(True, f"{name} wipes the disk at every restart and deploy"
                                  + (" (unless DATA_DIR is on a persistent disk)" if where == "render" else "")
                                  + ": without MONGO_URI an unfinished queue is lost; the library comes back "
                                    "from the Telegram backup"))
        if not settings.trust_proxy:
            out.append(Hint(True, f"{name} puts a proxy in front: set TRUST_PROXY=true, or sign-in sees the "
                                  "proxy's address instead of the visitor's"))
    if where == "heroku":
        out.append(Hint(False, "Eco dynos sleep after 30 minutes without a visit and the bot stops answering; "
                               "Basic and larger don't (docs/DEPLOY.md, Heroku)"))
    if where == "render":
        out.append(Hint(False, "Free instances sleep after 15 minutes without a visit and the bot stops "
                               "answering; paid ones don't (docs/DEPLOY.md, Render)"))
    if where == "termux":
        out.append(Hint(False, "Android stops apps in the background: run termux-wake-lock and let Termux "
                               "ignore battery optimisation (docs/DEPLOY.md, Termux)"))
        out.append(Hint(False, f"The dashboard: http://127.0.0.1:{settings.port} in the phone's browser"))
    if where == "windows":
        out.append(Hint(False, "To keep it running after you sign out of Remote Desktop: "
                               "deploy\\windows\\autostart.ps1 (docs/DEPLOY.md, Windows)"))
        if settings.dashboard_enabled and settings.host not in ("127.0.0.1", "localhost", "::1"):
            out.append(Hint(False, f"Other computers reach the dashboard only if Windows Firewall lets port "
                                   f"{settings.port} in: deploy\\windows\\autostart.ps1 -OpenPort {settings.port}"))
    return out
