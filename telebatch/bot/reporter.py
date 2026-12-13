"""Keeps one live status message per batch up to date."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from io import BytesIO
from typing import Any

from telebatch.bot import views
from telebatch.bot.router import keyboard
from telebatch.core.models import Outcome, Run
from telebatch.storage.telegram import flood_seconds
from telebatch.utils.text import safe_name

LOG = logging.getLogger("telebatch.reporter")

INTERVAL = 5.0  # seconds between edits of one card


@dataclass
class _Card:
    run: Run
    message: Any
    last_text: str = ""
    next_edit: float = 0.0


class Reporter:
    def __init__(self, app):
        self.app = app
        self._cards: dict[str, _Card] = {}
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop(), name="reporter")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        note = ("They continue by themselves." if self.app.settings.auto_resume
                else "Use /resume to continue them.")
        for card in list(self._cards.values()):
            if card.run.open:
                await self._edit(card, f"♻️ <b>Restarting.</b>\n\n{card.run.open} file(s) of this batch are saved. {note}")

    async def attach(self, run: Run, message) -> None:
        self._cards[run.id] = _Card(run, message)
        if not run.open:  # it was over before the card existed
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
            now = time.monotonic()
            for card in list(self._cards.values()):
                if not card.run.open or now < card.next_edit:
                    continue
                # More batches, slower cards: the edit rate stays the same.
                card.next_edit = now + max(INTERVAL, 1.5 * len(self._cards))
                await self._edit(card, views.card(card.run), self._buttons(card.run))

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
            elif wait := flood_seconds(e):
                card.next_edit = time.monotonic() + wait + 2
            elif name in ("MessageIdInvalid", "MessageDeleteForbidden", "ChatAdminRequired", "PeerIdInvalid"):
                self._cards.pop(card.run.id, None)  # the user deleted it
            else:
                LOG.debug("Card not updated: %s", e)
            return False

    async def finished(self, run: Run) -> None:
        """Called by the scheduler when a batch is over."""
        card = self._cards.pop(run.id, None)
        failed = run.counts[Outcome.FAILED]
        rows = []
        if failed:
            rows.append([(f"🔁 Retry {failed} failed", "retry:all")])
        if run.counts[Outcome.UPLOADED] or run.counts[Outcome.EXISTING]:
            rows.append([("📂 Open batch", f"batch:{run.batch_id}:0")])
        markup = keyboard(rows) if rows else None
        text = views.summary(run)
        if not card:
            return
        for _ in range(3):  # the last edit matters: wait out a flood limit
            if await self._edit(card, text, markup):
                break
            await asyncio.sleep(max(1.0, min(card.next_edit - time.monotonic(), 60)))
        if run.notes:
            try:
                await self.app.client.send_message(run.user_id, views.notes_text(run))
            except Exception as e:
                LOG.info("Could not list the files with pieces left out: %s", e)
        if failed:
            page, _ = await self.app.store.failures_page(unresolved=True, limit=1000)
            rows = [r for r in page if r["user_id"] == run.user_id and r["batch_name"] == run.name]
            if rows:
                document = BytesIO(views.failure_text(rows).encode())
                document.name = f"failed - {safe_name(run.name, limit=50)}.txt"
                await self.app.client.send_document(run.user_id, document,
                                                    caption=f"❌ {len(rows)} failed file(s), with reasons.")
