"""python -m telebatch [run | demo | check]

run     the bot (default)
demo    pipeline and dashboard without Telegram; files go to a folder
check   test the configuration and the surroundings, then exit
"""
from __future__ import annotations

import asyncio
import platform
import shutil
import sqlite3
import sys

from telebatch import __version__
from telebatch.config import ConfigError, Settings
from telebatch.utils import clock


async def check(settings: Settings) -> bool:
    good = True

    def line(ok: bool, text: str, hint: str = "") -> None:
        nonlocal good
        good = good and (ok or bool(hint.startswith("optional")))
        print(f"  {'OK  ' if ok else 'FAIL'}  {text}" + (f"  ({hint})" if hint and not ok else ""))

    print(f"TeleBatch {__version__}, Python {platform.python_version()}, SQLite {sqlite3.sqlite_version}")
    line(True, "configuration")
    line(sys.version_info >= (3, 11), "Python 3.11 or newer")
    clock.set_zone(settings.timezone)
    line(True, f"time zone {clock.name()} ({clock.label()}, {clock.offset()}), now {clock.fmt(None, '%H:%M')}")
    for tool in ("ffmpeg", "ffprobe"):
        line(shutil.which(tool) is not None, tool, "install ffmpeg")
    try:
        import yt_dlp.version
        line(True, f"yt-dlp {yt_dlp.version.__version__}")
    except ImportError:
        line(False, "yt-dlp", "pip install yt-dlp")
    # YouTube's JavaScript challenges: without both, few or no formats.
    from telebatch.cookies import tools
    found, hint = tools(), 'optional, YouTube needs it: pip install "yt-dlp[default,deno]"'
    line(bool(found["ejs"]), f"challenge solver yt-dlp-ejs {found['ejs']}".rstrip(), hint)
    line(found["deno"], "JS runtime deno", hint)
    try:
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        probe = settings.data_dir / ".probe"
        probe.write_text("x")
        probe.unlink()
        line(True, f"data folder {settings.data_dir.resolve()}")
    except OSError as e:
        line(False, "data folder", str(e))
    if settings.mongo_uri:
        from telebatch.db.remote import MongoRemote
        remote = MongoRemote(settings.mongo_uri, settings.mongo_db)
        try:
            await remote.prepare()
            line(True, "MongoDB")
        except Exception as e:
            line(False, "MongoDB", f"{type(e).__name__}")
        finally:
            await remote.close()
    if not settings.demo:
        try:
            from telebatch.bot.client import make_client
            client = make_client(settings)
            await client.start()
            me = await client.get_me()
            line(True, f"Telegram: @{me.username}")
            try:
                chat = await client.get_chat(settings.storage_chat)
                line(True, f"storage chat: {chat.title}")
            except Exception as e:
                line(False, "storage chat", f"{type(e).__name__}: add the bot as an administrator")
            await client.stop()
        except Exception as e:
            line(False, "Telegram", f"{type(e).__name__}: {e}")
    line(settings.dashboard_enabled, "dashboard password", "optional: without ADMIN_PASSWORD the dashboard is off")
    return good


def cli() -> int:
    mode = sys.argv[1] if len(sys.argv) > 1 else "run"
    if mode in ("-h", "--help", "help") or mode not in ("run", "demo", "check"):
        print(__doc__)
        return 0 if "help" in mode or mode == "-h" else 2
    if sys.version_info < (3, 11):  # noqa: UP036 - a clear message instead of a SyntaxError later
        print("Python 3.11 or newer is needed.", file=sys.stderr)
        return 2
    try:
        settings = Settings.from_env(demo=mode == "demo")
    except ConfigError as e:
        print(f"{e}\n\nSee .env.example and docs/CONFIGURATION.md.", file=sys.stderr)
        return 2
    if mode == "check":
        return 0 if asyncio.run(check(settings)) else 1
    from telebatch.app import main
    main(settings)
    return 0


if __name__ == "__main__":
    sys.exit(cli())
