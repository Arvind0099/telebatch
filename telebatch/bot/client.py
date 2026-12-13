"""Connects the Telegram client to the router."""
from __future__ import annotations

import logging
from html import escape

from telebatch.bot import control, handlers, router  # noqa: F401 - importing registers their commands
from telebatch.bot.access import Level
from telebatch.config import UPLOAD_SLOTS_MAX

LOG = logging.getLogger("telebatch.bot")


def make_client(settings):
    # Imported here: pyrogram wants a running event loop at import time.
    from pyrogram import Client
    from pyrogram.enums import ParseMode
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    return Client("telebatch", api_id=settings.api_id, api_hash=settings.api_hash, bot_token=settings.bot_token,
                  workdir=str(settings.data_dir), parse_mode=ParseMode.HTML, sleep_threshold=30, workers=8,
                  # Fixed for the client's life: the highest upload_slots allows, so
                  # /control can raise uploads without a restart.
                  max_concurrent_transmissions=UPLOAD_SLOTS_MAX)


def register(app) -> None:
    from pyrogram import filters
    from pyrogram.handlers import CallbackQueryHandler, MessageHandler
    client = app.client
    names = list(router.COMMANDS)

    async def on_command(_, message):
        await router.dispatch_command(app, message)

    async def on_document(_, message):
        await router.dispatch_message(app, message, handlers.on_document)

    async def on_links(_, message):
        await router.dispatch_message(app, message, handlers.on_links)

    async def on_button(_, query):
        await router.dispatch_button(app, query)

    client.add_handler(MessageHandler(on_command, filters.private & filters.command(names)))
    client.add_handler(MessageHandler(on_document, filters.private & filters.document))
    client.add_handler(MessageHandler(on_links, filters.private & filters.text & ~filters.command(names)))
    client.add_handler(CallbackQueryHandler(on_button))


async def publish_commands(app) -> None:
    """The command menu in Telegram; admins see more."""
    from pyrogram.types import BotCommand, BotCommandScopeAllPrivateChats, BotCommandScopeChat

    def menu(level: Level):
        return [BotCommand(c.name, c.help[:250]) for c in router.COMMANDS.values()
                if c.level <= level and c.name != "start"]
    try:
        await app.client.set_bot_commands(menu(Level.USER), scope=BotCommandScopeAllPrivateChats())
        for user_id in app.settings.owner_ids:
            await app.client.set_bot_commands(menu(Level.OWNER), scope=BotCommandScopeChat(chat_id=user_id))
        for user_id in app.settings.sudo_ids:
            await app.client.set_bot_commands(menu(Level.SUDO), scope=BotCommandScopeChat(chat_id=user_id))
    except Exception as e:  # e.g. an owner who never opened the bot
        LOG.info("Command menu not fully set: %s", e)


async def check_storage(app) -> None:
    """Fail early, with a clear message, instead of at the first upload."""
    for chat_id in {app.settings.storage_chat, app.settings.backup_chat or app.settings.storage_chat}:
        try:
            chat = await app.client.get_chat(chat_id)
            LOG.info("Storage chat: %s", escape(chat.title or str(chat_id)))
        except Exception as e:
            raise SystemExit(f"The bot can't open the chat {chat_id} ({type(e).__name__}). Add the bot to that "
                             f"channel as an administrator who may post (and pin) messages.") from None
