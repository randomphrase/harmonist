"""Application-owned aiosqlite access to the existing provider caches.

Each accepted operation owns its connection/cursor through completion. A caller
may stop waiting, but opening or writing cannot outlive this owner's close.
Whole operations serialize, so a demo reset cannot close a connection underneath
another cursor. Single-statement writes use the store's existing autocommit mode.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import Callable, Coroutine, Mapping
from datetime import UTC, datetime
from typing import Any

import aiosqlite

from . import activity_store

log = logging.getLogger(__name__)
# Never mirror a cache failure back into the database that just failed.
_LOG_ONLY = {"_activity": True}


class CacheStore:
    """One lazy connection, owned by Jobs alongside its bounded file workers."""

    def __init__(self) -> None:
        self._connection: aiosqlite.Connection | None = None
        self._generation: int | None = None
        self._serial = asyncio.Lock()
        self._pending: set[asyncio.Task[Any]] = set()
        self._closed = False
        self._drain: asyncio.Task[None] | None = None

    async def _run[T](self, fn: Callable[[aiosqlite.Connection], Coroutine[Any, Any, T]]) -> T:
        if self._closed:
            raise RuntimeError("cache store is closed")
        task = asyncio.create_task(self._complete(fn))
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # Completion still belongs to this owner, including a queued open.
            # Its failure needs a log if the caller no longer receives it.
            task.add_done_callback(_abandoned)
            raise

    async def _complete[T](self, fn: Callable[[aiosqlite.Connection], Coroutine[Any, Any, T]]) -> T:
        async with self._serial:
            generation = activity_store.generation()
            if self._connection is not None and self._generation != generation:
                stale, self._connection = self._connection, None
                await stale.close()
            if self._connection is None:
                self._connection = await aiosqlite.Connection(
                    activity_store.open_async_connection, iter_chunk_size=64
                )
                self._generation = generation
            return await fn(self._connection)

    async def close(self) -> None:
        """Refuse new operations, then drain accepted work and close once."""
        self._closed = True
        if self._drain is not None and self._drain.done():
            self._drain.result()
            return
        if self._drain is None:
            self._drain = asyncio.create_task(self._close())
        await asyncio.shield(self._drain)

    async def _close(self) -> None:
        if self._pending:
            await asyncio.gather(*self._pending, return_exceptions=True)
        if self._connection is not None:
            await self._connection.close()
            self._connection = None

    async def cached_release(self, mbid: str, inc: str) -> activity_store.CachedRelease | None:
        async def read(conn: aiosqlite.Connection) -> activity_store.CachedRelease | None:
            async with conn.execute(activity_store.RELEASE_SELECT, (mbid, inc)) as cursor:
                return activity_store.release_from_row(mbid, await cursor.fetchone())

        try:
            return await self._run(read)
        except sqlite3.Error:
            # A cache miss can fetch again; failures must still expose the cost.
            log.exception(
                "cache_store cached_release(%s) failed — a live request may be needed",
                mbid,
                extra=_LOG_ONLY,
            )
            return None

    async def store_release(self, mbid: str, inc: str, payload: Mapping[str, Any]) -> None:
        try:
            blob = json.dumps(payload, sort_keys=True)
        except TypeError, ValueError:
            log.exception(
                "cache_store store_release(%s) could not serialise", mbid, extra=_LOG_ONLY
            )
            return
        parameters = (mbid, inc, datetime.now(UTC).isoformat(), blob)

        async def write(conn: aiosqlite.Connection) -> None:
            async with conn.execute(activity_store.RELEASE_UPSERT, parameters):
                pass  # Autocommit completes before execute returns.

        try:
            await self._run(write)
        except sqlite3.Error:
            # Cache recording cannot turn a successful provider fetch into failure.
            log.exception("cache_store store_release(%s) failed", mbid, extra=_LOG_ONLY)

    async def cached_cover_art(self, mbid: str) -> activity_store.CachedCoverArt | None:
        async def read(conn: aiosqlite.Connection) -> activity_store.CachedCoverArt | None:
            async with conn.execute(activity_store.COVER_ART_SELECT, (mbid,)) as cursor:
                return activity_store.cover_art_from_row(await cursor.fetchone())

        try:
            return await self._run(read)
        except sqlite3.Error:
            log.exception("cache_store cached_cover_art(%s) failed", mbid, extra=_LOG_ONLY)
            return None

    async def store_cover_art(self, mbid: str, answer: activity_store.CachedCoverArt) -> None:
        parameters = activity_store.cover_art_parameters(mbid, answer)

        async def write(conn: aiosqlite.Connection) -> None:
            async with conn.execute(activity_store.COVER_ART_UPSERT, parameters):
                pass

        try:
            await self._run(write)
        except sqlite3.Error:
            log.exception("cache_store store_cover_art(%s) failed", mbid, extra=_LOG_ONLY)


def _abandoned(task: asyncio.Task[Any]) -> None:
    if not task.cancelled() and (error := task.exception()) is not None:
        # The waiter disappeared; preserve failures that its normal boundary
        # would have reported, without trying to append to a broken database.
        log.error("abandoned cache operation failed", exc_info=error, extra=_LOG_ONLY)
