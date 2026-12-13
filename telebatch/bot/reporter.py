"""Keeps one live status message per batch up to date, and one failure card.

The status card is edited every INTERVAL seconds while the batch runs and
becomes its summary at the end.

The failure card is a second message, sent at the batch's first failure and
edited at most every FAILCARD_EDIT_EVERY seconds while more come: counts by
kind and the newest few, no links. A new message notifies once, edits don't,
and the status card would not have room. Workers never send anything: a
failure is appended to run.failures (Scheduler._close) and shown from here.

Each card has a lock and a `closed` flag. The end of a batch (or a cancel)
sets `closed` before its first await and edits under the lock, so an edit
already on its way lands first and can't overwrite the summary afterwards.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from io import BytesIO
from typing import Any

from telebatch.bot import views
from telebatch.bot.router import keyboard
from telebatch.core.models import Outcome, Run
from telebatch.storage.telegram import flood_seconds
from telebatch.utils.cache import TTLCache
from telebatch.utils.text import safe_name

LOG = logging.getLogger("telebatch.reporter")

INTERVAL = 5.0              # seconds between edits of one status card
FAILCARD_EDIT_EVERY = 30.0  # seconds between edits of a failure card
FULL_LIST_EVERY = 60.0      # the "Full list" button, per batch
CLOSE_TIMEOUT = 5.0         # the failure card's last edit when the bot stops
# The message or its chat is gone (deleted, bot blocked): never sent again.
GONE = frozenset({"MessageIdInvalid", "MessageDeleteForbidden", "ChatAdminRequired", "PeerIdInvalid",
                  "ChatWriteForbidden", "UserIsBlocked", "InputUserDeactivated", "ChatIdInvalid"})


@dataclass(eq=False)
class _Card:
    run: Run
    message: Any
    last_text: str = ""
    next_edit: float = 0.0
    closed: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)


@dataclass(eq=False)
class _FailCard:
    run: Run
    message: Any = None             # None until it went out
    shown: tuple | None = None      # (failures, buttons) on screen
    edited: float | None = None     # monotonic time of the last try; None = never tried
    closed: bool = False            # the batch is over: no more refreshes
    final: bool = False             # its last edit is done
    dead: bool = False              # deleted or the chat is gone: never sent again
    no_url: bool = False            # Telegram refused the dashboard button
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)


class Reporter:
    def __init__(self, app):
        self.app = app
        self._cards: dict[str, _Card] = {}
        self._fails: dict[str, _FailCard] = {}
        self._lists = TTLCache(ttl=FULL_LIST_EVERY, size=500)  # run id → its list went out just now
        self._task: asyncio.Task | None = None
        self._stopping = False

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop(), name="reporter")

    async def stop(self) -> None:
        """Nothing new is sent while stopping: the status cards say the batch
        is saved, and a failure card that went out gets one last edit, bounded,
        because the platform kills the process soon. All at once."""
        self._stopping = True
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        note = ("They continue by themselves." if self.app.settings.auto_resume
                else "Use /resume to continue them.")
        last = [self._edit(card, f"♻️ <b>Restarting.</b>\n\n{card.run.open} file(s) of this batch are saved. {note}")
                for card in list(self._cards.values()) if card.run.open]
        last += [self._restarting(fails) for fails in list(self._fails.values())
                 if fails.message is not None and not fails.dead]
        await asyncio.gather(*last, return_exceptions=True)

    async def _restarting(self, fails: _FailCard) -> None:
        try:
            async with asyncio.timeout(CLOSE_TIMEOUT):
                await self._close_failures(fails, views.FAIL_RESTART, retry=False)
        except TimeoutError:
            LOG.info("The failure card of %s was not closed in time", fails.run.name)

    async def attach(self, run: Run, message) -> None:
        self._cards[run.id] = _Card(run, message)
        self._fails.setdefault(run.id, _FailCard(run))
        if not run.open and not run.recording:  # it was over before the card existed
            await self.finished(run)

    async def announce(self, run: Run, text: str) -> None:
        """A batch that started without a message (resume, dashboard)."""
        if run.id in self._cards:
            return
        try:
            await self.attach(run, await self.app.client.send_message(run.user_id, text))
        except Exception as e:
            LOG.info("No status card for user %s: %s", run.user_id, e)

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(1)
            try:
                await self.tick(time.monotonic())
            except Exception:
                LOG.exception("Cards not updated")

    async def tick(self, now: float) -> None:
        """One round over every card; `now` is monotonic."""
        for card in list(self._cards.values()):
            if card.closed or not card.run.open or now < card.next_edit:
                continue
            # More batches, slower cards: the edit rate stays the same.
            card.next_edit = now + max(INTERVAL, 1.5 * len(self._cards))
            async with card.lock:
                if card.closed or not card.run.open:  # it ended while we waited
                    continue
                await self._edit(card, views.card(card.run), self._buttons(card.run))
        for fails in list(self._fails.values()):
            await self._refresh_failures(fails, now)

    @staticmethod
    def _buttons(run: Run):
        return keyboard([[("🛑 Cancel", f"cancel:{run.id}")]])

    async def _edit(self, card: _Card, text: str, markup=None) -> bool:
        if text == card.last_text:
            return True
        try:
            await card.message.edit_text(text, reply_markup=markup)
            card.last_text = text
            return True
        except Exception as e:
            name = type(e).__name__
            if name == "MessageNotModified":
                card.last_text = text
                return True
            if wait := flood_seconds(e):
                card.next_edit = time.monotonic() + wait + 2
            elif name in GONE:
                self._cards.pop(card.run.id, None)  # the user deleted it
            else:
                LOG.debug("Card not updated: %s", e)
            return False

    # ── the failure card ────────────────────────────────────────────
    def _failure_buttons(self, fails: _FailCard, closing: bool) -> list[list[tuple[str, str]]]:
        rows, n = [], len(fails.run.failures)
        if n > views.FAILCARD_ROWS and not closing:  # at the end the .txt comes anyway
            rows.append([(f"📄 Full list ({n})", f"fails:{fails.run.id}")])
        url, settings = self.app.settings.public_url, self.app.settings
        if url.startswith(("https://", "http://")) and settings.dashboard_enabled and not fails.no_url:
            rows.append([("🗂 Failed page", f"{url}/failed")])
        return rows

    async def _refresh_failures(self, fails: _FailCard, now: float) -> None:
        """Due when there are failures it doesn't show yet. The first time
        at the first tick, after that (also after a send that failed) at most
        every FAILCARD_EDIT_EVERY seconds."""
        if fails.closed or fails.dead or self._stopping or self.app.scheduler.stopping:
            return
        failures = fails.run.failures
        if not failures or (len(failures), tuple(map(tuple, self._failure_buttons(fails, False)))) == fails.shown:
            return
        if fails.edited is not None and now - fails.edited < FAILCARD_EDIT_EVERY:
            return
        async with fails.lock:
            if fails.closed or fails.dead:
                return
            fails.edited = now
            await self._show_failures(fails)

    async def _show_failures(self, fails: _FailCard, ending: str | None = None, retry: bool = True) -> None:
        """Send it the first time, edit it afterwards. Never raises."""
        run = fails.run
        rows = self._failure_buttons(fails, closing=ending is not None)
        shown = (len(run.failures), tuple(map(tuple, rows)))
        text = views.failure_card(run, ending, retry)
        try:
            markup = keyboard(rows) if rows else None
            if fails.message is None:
                fails.message = await self.app.client.send_message(run.user_id, text, reply_markup=markup)
            else:
                await fails.message.edit_text(text, reply_markup=markup)
            fails.shown = shown
        except Exception as e:
            name = type(e).__name__
            if name == "MessageNotModified":
                fails.shown = shown
            elif name in GONE:
                fails.dead = True
                LOG.info("The failure card of %s is gone (%s); it is not sent again", run.name, name)
            elif (name == "ButtonUrlInvalid" or "BUTTON_URL_INVALID" in str(e)) and not fails.no_url:
                # PUBLIC_URL is no address Telegram accepts (localhost, an IP):
                # the card without the button rather than no card.
                fails.no_url = True
                LOG.warning("Telegram refused PUBLIC_URL as a button; failure cards go without it")
                await self._show_failures(fails, ending, retry)
            else:  # a flood limit, the network: a later tick tries again
                LOG.info("Failure card of %s not updated: %s", run.name, name)

    async def _close_failures(self, fails: _FailCard, ending: str, retry: bool = True) -> None:
        """The card's last edit. A card that never went out is not sent now
        (the batch ended within a tick): the summary and the .txt say it all."""
        fails.closed = True
        async with fails.lock:
            if fails.message is None or fails.dead or fails.final:
                return
            fails.final = True
            await self._show_failures(fails, ending, retry)

    async def send_failure_list(self, run: Run, chat_id: int | None = None, final: bool = True) -> int:
        """The batch's failed files as a .txt the bot can read again, links
        included: a private message, never a public page. Read from the
        database by batch id and start time, so a /retry run with the same
        name or another user's failures never mix in."""
        rows = await self.app.store.failures_of_batch(run.user_id, run.batch_id, since=run.started)
        if not rows:
            return 0
        document = BytesIO(views.failure_text(rows).encode())
        document.name = f"failed - {safe_name(run.name, limit=50)}.txt"
        which = " of the stopped batch" if run.stopped else "" if final else " so far"
        await self.app.client.send_document(
            chat_id or run.user_id, document,
            caption=f"❌ {len(rows)} failed file(s){which}, with reasons. /retry or send this file back to try them again.")
        return len(rows)

    async def full_list(self, run: Run, chat_id: int) -> str:
        """The "📄 Full list" button; at most once a minute per batch. Returns
        the button's answer."""
        if self._lists.get(run.id):
            return "The list was sent a moment ago."
        self._lists.put(run.id, True)
        try:
            sent = await self.send_failure_list(run, chat_id, final=False)
        except Exception as e:
            LOG.info("Failure list of %s not sent: %s", run.name, type(e).__name__)
            return "Telegram is busy; try again in a minute."
        return "Sent." if sent else "Nothing failed yet."

    # ── the end ─────────────────────────────────────────────────────
    async def finished(self, run: Run) -> None:
        """Called by the scheduler when a batch is over."""
        card = self._cards.pop(run.id, None)
        fails = self._fails.pop(run.id, None)
        if card:
            card.closed = True  # first: no status edit may land after the summary
        if fails:
            fails.closed = True  # nor a first failure card now
        if not card and not fails:
            return
        failed = run.counts[Outcome.FAILED]
        rows = []
        if failed:
            rows.append([(f"🔁 Retry {failed} failed", "retry:all")])
        if run.counts[Outcome.UPLOADED] or run.counts[Outcome.EXISTING]:
            rows.append([("📂 Open batch", f"batch:{run.batch_id}:0")])
        markup = keyboard(rows) if rows else None
        if card:
            text = views.summary(run)
            async with card.lock:
                for _ in range(3):  # the last edit matters: wait out a flood limit
                    if await self._edit(card, text, markup):
                        break
                    await asyncio.sleep(max(1.0, min(card.next_edit - time.monotonic(), 60)))
        if fails:
            await self._close_failures(fails, views.FAIL_STOPPED if run.stopped else views.FAIL_FINISHED)
        if run.notes:
            try:
                await self.app.client.send_message(run.user_id, views.notes_text(run))
            except Exception as e:
                LOG.info("Could not list the files with pieces left out: %s", e)
        if failed:
            try:
                await self.send_failure_list(run)
            except Exception as e:
                LOG.warning("Failure list of %s not sent: %s", run.name, e)
