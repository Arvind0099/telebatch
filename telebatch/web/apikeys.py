"""API keys for other programs (docs/API.md, "Batch API for your programs").

* A key is "tbk_" + 256 random bits. Only its SHA-256 is stored: the key
  itself appears in exactly one answer, the one that makes it.
* No salt, no slow hash: those protect guessable passwords. A random
  256-bit key can't be guessed, so a leaked digest is useless.
* Each key acts as one person with access; its batches are that person's.
* Keys are made and deleted on the dashboard only. The key, its digest and
  its hint never go into a log line, a message or a backup.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import math
import re
import secrets
import time
from collections import deque

from telebatch.bot.access import Access, Level
from telebatch.config import Settings
from telebatch.db.apitables import ApiTables
from telebatch.db.store import StoreError
from telebatch.utils.cache import TTLCache

LOG = logging.getLogger("telebatch.api")

PREFIX = "tbk_"
MAX_KEYS = 20
NAME_LENGTH = 60
SEEN_EVERY = 600      # seconds between two "last used" writes of one key
RELOAD_EVERY = 60     # the key list is read again this often (a late MongoDB pull)
_FORMAT = re.compile(r"tbk_[A-Za-z0-9_-]{16,96}")


def digest(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def public(entry: dict) -> dict:
    """What a list may show. Never the key, never the digest."""
    return {"id": entry["id"], "name": entry["name"], "hint": entry["hint"], "user_id": str(entry["user_id"]),
            "created_at": entry["created_at"], "last_used_at": entry["last_used_at"]}


class ApiKeys:
    def __init__(self, settings: Settings, tables: ApiTables, access: Access):
        self.settings, self.tables, self.access = settings, tables, access
        self._entries: list[dict] | None = None
        self._loaded = 0.0
        self._changing = asyncio.Lock()
        self.brake = Brake()            # wrong keys per address
        self.limiter = RateLimiter()    # requests per key

    # ── who a key may act as ────────────────────────────────────────
    @property
    def default_user(self) -> int:
        """The first owner; 0 without one (demo), like a dashboard batch."""
        return self.settings.owner_ids[0] if self.settings.owner_ids else 0

    async def level(self, user_id: int) -> Level:
        if user_id == 0 and not self.settings.owner_ids:
            return Level.OWNER  # demo: the dashboard's own user
        return await self.access.level(user_id)

    async def people(self) -> list[dict]:
        """Everybody a key may act as, for the dashboard's select."""
        if not self.settings.owner_ids:
            out = [{"id": "0", "label": "Dashboard user (demo)"}]
        else:
            out = [{"id": str(u), "label": "Owner"} for u in self.settings.owner_ids]
        out += [{"id": str(u), "label": "Sudo"} for u in self.settings.sudo_ids if u not in self.settings.owner_ids]
        known = {p["id"] for p in out}
        out += [{"id": u, "label": note or "User"} for u, note in (await self.access.users()).items() if u not in known]
        return out

    # ── the cache of live keys ──────────────────────────────────────
    async def entries(self) -> list[dict]:
        if self._entries is None or time.monotonic() - self._loaded > RELOAD_EVERY:
            await self.tables.store.sync.ready.wait()  # on a fresh disk the keys come from MongoDB
            await self._reload()
        return self._entries

    async def _reload(self) -> None:
        self._entries = await self.tables.keys()
        self._loaded = time.monotonic()

    async def describe(self) -> list[dict]:
        labels = {p["id"]: p["label"] for p in await self.people()}
        return [{**public(e), "user": labels.get(str(e["user_id"]), "no access")} for e in await self.entries()]

    # ── making and deleting ─────────────────────────────────────────
    async def create(self, name: str, user_id: int | str | None = None) -> tuple[str, dict]:
        """(the key, its public entry). The row is written and the cache
        refreshed BEFORE the key is handed out: a key that is shown works."""
        name = " ".join(str(name or "").split())
        if not name or not name.isprintable():
            raise StoreError("Give the key a name (the program that will use it).")
        if len(name) > NAME_LENGTH:
            raise StoreError(f"The name is too long: at most {NAME_LENGTH} characters.")
        if user_id is None or str(user_id).strip() == "":
            user_id = self.default_user
        elif not (str(user_id).strip().isascii() and str(user_id).strip().isdigit()):
            raise StoreError("That person has no access.")
        user_id = int(str(user_id).strip())
        if await self.level(user_id) < Level.USER:
            raise StoreError("That person has no access.")
        async with self._changing:
            entries = await self.entries()
            if any(e["name"].casefold() == name.casefold() for e in entries):
                raise StoreError("A key with that name exists already.")
            if len(entries) >= MAX_KEYS:
                raise StoreError(f"At most {MAX_KEYS} keys: delete one first.")
            key = PREFIX + secrets.token_urlsafe(32)
            row = {"id": secrets.token_hex(6), "user_id": user_id, "name": name, "hint": key[:8] + "…",
                   "digest": digest(key)}
            await self.tables.add_key(row)
            await self._reload()
        entry = next(e for e in self._entries if e["id"] == row["id"])
        LOG.info("API key made: %s (acts as %s)", name, user_id)
        return key, public(entry)

    async def revoke(self, key_id: str) -> bool:
        """The very next request with that key is refused. Batches it sent
        keep running; cancel those separately."""
        async with self._changing:
            entry = next((e for e in await self.entries() if e["id"] == key_id), None)
            if not entry or not await self.tables.delete_key(key_id):
                return False
            await self._reload()
        LOG.info("API key deleted: %s", entry["name"])
        return True

    # ── checking ────────────────────────────────────────────────────
    async def check(self, raw: str) -> dict | None:
        """The live key this is, or None. Compares with every key, without
        stopping at a match, in constant time each."""
        if not raw or not _FORMAT.fullmatch(raw):
            return None
        wanted = digest(raw).encode()
        found = None
        for entry in await self.entries():
            if hmac.compare_digest(entry["digest"].encode(), wanted) and found is None:
                found = entry
        return found

    async def seen(self, entry: dict) -> None:
        """"Last used", written at most every ten minutes per key: each write
        is an outbox note and a MongoDB push."""
        now = time.time()
        if now - (entry.get("last_used_at") or 0) < SEEN_EVERY:
            return
        entry["last_used_at"] = now
        try:
            await self.tables.key_seen(entry["id"], now)
        except Exception as e:
            LOG.warning("Could not note when an API key was used: %s", type(e).__name__)


class Brake:
    """Failed key checks per address: after `attempts` in `window` seconds
    the address waits (like the dashboard's sign-in brake)."""

    def __init__(self, attempts: int = 20, window: float = 300):
        self.attempts, self.window = attempts, window
        self._failures = TTLCache(ttl=window, size=2000)

    def blocked(self, address: str) -> bool:
        tries: deque = self._failures.get(address, deque())
        while tries and tries[0] < time.monotonic() - self.window:
            tries.popleft()
        return len(tries) >= self.attempts

    def failed(self, address: str) -> None:
        tries = self._failures.get(address, deque(maxlen=self.attempts))
        tries.append(time.monotonic())
        self._failures.put(address, tries)


class RateLimiter:
    """A token bucket per key: `per_minute` requests at once, refilled
    evenly. The rate is passed on every call, so a changed setting applies
    at once. A bucket nobody used for two minutes is full again anyway, so
    it may be forgotten."""

    def __init__(self) -> None:
        self._buckets = TTLCache(ttl=120, size=1000)

    def take(self, key_id: str, per_minute: int) -> tuple[bool, int, int]:
        """(allowed, tokens left, seconds until the next one if refused)."""
        per_minute = max(1, int(per_minute))
        now = time.monotonic()
        tokens, last = self._buckets.get(key_id, (float(per_minute), now))
        tokens = min(float(per_minute), tokens + (now - last) * per_minute / 60)
        if tokens < 1:
            self._buckets.put(key_id, (tokens, now))
            return False, 0, max(1, math.ceil((1 - tokens) * 60 / per_minute))
        tokens -= 1
        self._buckets.put(key_id, (tokens, now))
        return True, int(tokens), 0

    def forget(self, key_id: str) -> None:
        self._buckets.pop(key_id)
