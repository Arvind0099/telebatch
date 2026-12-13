"""Who may do what. Owners and sudo users come from the configuration,
ordinary users are added at runtime with /allow and kept in the database."""
from __future__ import annotations

from enum import IntEnum

from telebatch.config import Settings
from telebatch.db.store import Store, StoreError

KEY = "access:users"


class Level(IntEnum):
    NOBODY = 0
    USER = 1
    SUDO = 2
    OWNER = 3


class Access:
    def __init__(self, settings: Settings, store: Store):
        self._owners = frozenset(settings.owner_ids)
        self._sudo = frozenset(settings.sudo_ids)
        self._store = store

    async def level(self, user_id: int) -> Level:
        if user_id in self._owners:
            return Level.OWNER
        if user_id in self._sudo:
            return Level.SUDO
        users = await self._store.get(KEY, {})
        return Level.USER if str(user_id) in users else Level.NOBODY

    async def users(self) -> dict[str, str]:
        return await self._store.get(KEY, {})

    async def allow(self, user_id: int, note: str = "") -> None:
        if user_id in self._owners or user_id in self._sudo:
            raise StoreError("That person already has access.")
        users = await self.users()
        users[str(user_id)] = note[:60]
        await self._store.set(KEY, users)

    async def deny(self, user_id: int) -> bool:
        users = await self.users()
        if users.pop(str(user_id), None) is None:
            return False
        await self._store.set(KEY, users)
        return True
