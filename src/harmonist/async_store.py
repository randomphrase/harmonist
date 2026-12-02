"""Owned operations on one aiosqlite connection to the existing activity store.

Each accepted operation owns its connection and cursors through completion.
Whole operations serialize, so reconnecting after a demo reset cannot close a
connection under another cursor. Callers may stop waiting; close drains the work.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine
from typing import Any

import aiosqlite

from . import activity_store

log = logging.getLogger(__name__)


class Connection:
    """One lazy connection, drained and closed by its application owner."""

    def __init__(self) -> None:
        self._connection: aiosqlite.Connection | None = None
        self.generation: int | None = None
        self._serial = asyncio.Lock()
        self._pending: set[asyncio.Task[Any]] = set()
        self._closed = False
        self._drain: asyncio.Task[None] | None = None

    async def run[T](self, fn: Callable[[aiosqlite.Connection], Coroutine[Any, Any, T]]) -> T:
        if self._closed:
            raise RuntimeError("database connection is closed")
        task = asyncio.create_task(self._complete(fn))
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # Opening and queued statements still belong to this owner. Report
            # their failures even when the caller no longer receives them.
            task.add_done_callback(_abandoned)
            raise

    async def _complete[T](self, fn: Callable[[aiosqlite.Connection], Coroutine[Any, Any, T]]) -> T:
        async with self._serial:
            generation = activity_store.generation()
            if self._connection is not None and self.generation != generation:
                stale, self._connection = self._connection, None
                await stale.close()
            if self._connection is None:
                self._connection = await aiosqlite.Connection(
                    activity_store.open_async_connection, iter_chunk_size=64
                )
                self.generation = generation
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


def _abandoned(task: asyncio.Task[Any]) -> None:
    if not task.cancelled() and (error := task.exception()) is not None:
        # Do not mirror a database failure back into the database that failed.
        log.error("abandoned database operation failed", exc_info=error, extra={"_activity": True})
