"""The optional second home of the data: MongoDB.

Anything with these four coroutines can be a remote. MemoryRemote is used by
the tests and shows how little is needed to add another backend.
"""
from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from typing import Protocol

from telebatch.db.schema import SYNCED

Change = tuple[str, str, dict | None]  # (table, id, row) — row None means "delete"


class Remote(Protocol):
    fingerprint: str  # which database this is; a different one needs a full first sync

    async def prepare(self) -> None: ...
    async def push(self, changes: list[Change]) -> None: ...
    def pull(self, table: str, since: float, chunk: int) -> AsyncIterator[list[dict]]: ...
    async def close(self) -> None: ...


class MemoryRemote:
    def __init__(self, fingerprint: str = "memory") -> None:
        self.fingerprint = fingerprint
        self.tables: dict[str, dict[str, dict]] = {}
        self.fail = False  # tests: pretend the server is down
        self.pushes = 0

    async def prepare(self) -> None:
        if self.fail:
            raise ConnectionError("remote is down")

    async def push(self, changes: list[Change]) -> None:
        if self.fail:
            raise ConnectionError("remote is down")
        self.pushes += 1
        for table, key, row in changes:
            rows = self.tables.setdefault(table, {})
            if row is None:
                rows.pop(key, None)
            elif key not in rows or rows[key]["updated_at"] <= row["updated_at"]:
                rows[key] = dict(row)

    async def pull(self, table: str, since: float, chunk: int) -> AsyncIterator[list[dict]]:
        if self.fail:
            raise ConnectionError("remote is down")
        rows = [dict(r) for r in self.tables.get(table, {}).values() if r["updated_at"] > since]
        for i in range(0, len(rows), chunk):
            yield rows[i:i + chunk]

    async def close(self) -> None:
        pass


class MongoRemote:
    def __init__(self, uri: str, database: str):
        from pymongo import AsyncMongoClient  # imported only when it is used
        self._client = AsyncMongoClient(uri, serverSelectionTimeoutMS=8000, tz_aware=True,
                                        maxPoolSize=8, appname="telebatch")
        self._db = self._client[database]
        hosts = uri.split("@")[-1].split("/")[0]  # never the credentials
        self.fingerprint = hashlib.sha256(f"{hosts}/{database}".encode()).hexdigest()[:16]

    async def prepare(self) -> None:
        await self._client.admin.command("ping")
        for table in SYNCED:  # pulls ask for rows newer than the last one
            await self._db[table].create_index("updated_at")

    async def push(self, changes: list[Change]) -> None:
        from pymongo import DeleteOne, ReplaceOne
        from pymongo.errors import BulkWriteError
        grouped: dict[str, list] = {}
        for table, key, row in changes:
            if row is None:
                op = DeleteOne({"_id": key})
            else:
                document = {k: v for k, v in row.items() if k != "id"}
                # Never overwrite a NEWER row (a server restored from an old
                # backup must not undo later changes). If the stored row is
                # newer the filter misses, the upsert collides, and that
                # collision is the expected "nothing to do".
                op = ReplaceOne({"_id": key, "updated_at": {"$lte": document["updated_at"]}}, document, upsert=True)
            grouped.setdefault(table, []).append(op)
        for table, operations in grouped.items():
            try:
                await self._db[table].bulk_write(operations, ordered=False)
            except BulkWriteError as e:
                if any(err.get("code") != 11000 for err in e.details.get("writeErrors", [])):
                    raise

    async def pull(self, table: str, since: float, chunk: int) -> AsyncIterator[list[dict]]:
        cursor = self._db[table].find({"updated_at": {"$gt": since}}, batch_size=chunk)
        rows: list[dict] = []
        async for document in cursor:
            document["id"] = str(document.pop("_id"))
            rows.append(document)
            if len(rows) >= chunk:
                yield rows
                rows = []
        if rows:
            yield rows

    async def close(self) -> None:
        await self._client.close()
