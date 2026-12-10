"""Event recording on an existing connection, with that owner's admission/lifetime.

There is no separate queue or connection. A synchronous file writer joins this
operation before continuing, including when its audit row ID is needed for detail.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Sequence

import aiosqlite

from . import activity_store, async_store

log = logging.getLogger(__name__)


class Events:
    def __init__(self, db: async_store.Connection) -> None:
        self._db = db

    async def append(self, event: activity_store.EventWrite) -> int | None:
        """Own an accepted event through commit, even if its waiter goes away."""
        result = await self.append_many([event])
        return result[0] if result else None

    async def append_many(self, events: Sequence[activity_store.EventWrite]) -> list[int | None]:
        """Keep one formatted outcome's records together through cancellation."""
        pending = tuple(event for event in events if event.message.strip())
        if not pending:
            return []

        async def write(conn: aiosqlite.Connection) -> list[int | None]:
            ids: list[int | None] = []
            failed = 0
            first_error: sqlite3.Error | None = None
            for event in pending:
                try:
                    async with conn.execute(activity_store.EVENT_INSERT, event.values()) as cursor:
                        ids.append(cursor.lastrowid)
                except sqlite3.Error as error:
                    # One failed record must not prevent the remaining outcomes
                    # from being attempted. Report a broken batch once, loudly.
                    failed += 1
                    first_error = first_error or error
                    ids.append(None)
            if first_error is not None:
                log.error(
                    "event_store append failed for %d event(s)",
                    failed,
                    exc_info=first_error,
                    extra={"_activity": True},
                )
            return ids

        try:
            return await self._db.run(write, write=True)
        except sqlite3.Error:
            # Recording cannot undo the operation it describes. Keep the loss
            # loud without recursively recording into the database that failed.
            log.exception("event_store append failed", extra={"_activity": True})
            return []
