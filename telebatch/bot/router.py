"""Commands and buttons are declared next to the code that handles them:

    @command("status", "What is running", Level.USER)
    async def status(app, message, args): ...

    @button("set")            # callback data "set:quality:720"
    async def set_button(app, query, args): ...

/help, the command list in Telegram and the access check come from these
declarations, so they can't get out of step.
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from html import escape
from typing import Any

from telebatch.bot.access import Level
from telebatch.core.errors import JobError
from telebatch.db.sqlite import NotReady
from telebatch.db.store import StoreError

LOG = logging.getLogger("telebatch.bot")

Handler = Callable[..., Awaitable[Any]]


@dataclass(frozen=True)
class Command:
    name: str
    help: str
    level: Level
    run: Handler
    usage: str = ""


@dataclass(frozen=True)
class Button:
    level: Level
    run: Handler


COMMANDS: dict[str, Command] = {}
BUTTONS: dict[str, Button] = {}

# Telegram delivers updates as soon as the client runs, before the library is
# open (and while the bot stops for a restart). Like the web's 503.
STARTING = "⏳ The bot is starting, send that again in a few seconds."


def starting(app) -> bool:
    """Not ready yet (or stopping). Objects without the flag (tools, tests)
    are always ready."""
    return not getattr(app, "ready", True)


def command(name: str, help: str, level: Level, usage: str = ""):
    def register(fn: Handler) -> Handler:
        COMMANDS[name] = Command(name, help, level, fn, usage)
        return fn
    return register


def button(prefix: str, level: Level = Level.USER):
    def register(fn: Handler) -> Handler:
        BUTTONS[prefix] = Button(level, fn)
        return fn
    return register


def keyboard(rows: list[list[tuple[str, str]]]):
    """[[("Label", "callback:data" or "https://…")]] → an inline keyboard."""
    from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    return InlineKeyboardMarkup([[InlineKeyboardButton(text, url=target) if target.startswith("http")
                                  else InlineKeyboardButton(text, callback_data=target)
                                  for text, target in row] for row in rows if row])


async def dispatch_command(app, message) -> None:
    text = message.text or message.caption or ""
    name, _, rest = text.partition(" ")
    found = COMMANDS.get(name.lstrip("/").split("@")[0].lower())
    if not found or not message.from_user:
        return
    if starting(app):
        await _try(message.reply_text, STARTING)
        return
    if await app.access.level(message.from_user.id) < found.level:
        if found.level is Level.USER:
            await message.reply_text(no_access(message.from_user.id))
        return  # admin commands simply don't exist for others
    await _guarded(message.reply_text, found.run, app, message, rest.strip())


async def dispatch_message(app, message, handler: Handler) -> None:
    """A document or a text with links (not a command)."""
    if starting(app):
        await _try(message.reply_text, STARTING)
        return
    await _guarded(message.reply_text, handler, app, message)


async def dispatch_button(app, query) -> None:
    prefix, _, rest = (query.data or "").partition(":")
    found = BUTTONS.get(prefix)
    if not found:
        await query.answer()
        return
    if starting(app):
        await _try(lambda text: query.answer(text, show_alert=True), STARTING)
        return
    if await app.access.level(query.from_user.id) < found.level:
        await query.answer("You have no access.", show_alert=True)
        return

    async def alert(text: str):
        await query.answer(text[:190], show_alert=True)
    await _guarded(alert, found.run, app, query, rest.split(":") if rest else [])


async def _guarded(say, fn: Handler, *args) -> None:
    try:
        await fn(*args)
    except (StoreError, JobError) as e:  # meant for the user
        await _try(say, str(e))
    except NotReady as e:  # the library is loading (or closing)
        await _try(say, f"⏳ {escape(str(e))}")
    except Exception as e:
        if type(e).__name__ in ("MessageNotModified", "MessageIdInvalid", "QueryIdInvalid"):
            return
        LOG.exception("Handler %s failed", getattr(fn, "__name__", fn))
        await _try(say, "Something went wrong. The details are in the log.")


async def _try(say, text: str) -> None:
    try:
        await say(text)
    except Exception as e:
        LOG.warning("Could not answer: %s", e)


def no_access(user_id: int) -> str:
    return (f"🔒 This is a private bot.\n\nYour id is <code>{user_id}</code>. "
            f"Ask the owner to add you with <code>/allow {user_id}</code>.")


def help_text(level: Level) -> str:
    groups = [("Everyday", Level.USER), ("Administration", Level.SUDO), ("Owner", Level.OWNER)]
    lines = ["<b>Send a .txt or .json batch file, or just paste links.</b>"]
    for title, wanted in groups:
        if level < wanted:
            continue
        rows = [c for c in COMMANDS.values() if c.level == wanted]
        if rows:
            lines += ["", f"<b>{title}</b>"]
            lines += [f"/{c.name} {escape(c.usage)} — {escape(c.help)}".replace("  ", " ") for c in rows]
    return "\n".join(lines)
