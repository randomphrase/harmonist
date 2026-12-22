"""Event/history/provenance recording with the existing connection's lifetime.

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

    async def record_tag_changes(self, detail: activity_store.TagChangeWrite) -> bool:
        """Join one file's Undo detail to its already committed audit row."""

        async def write(conn: aiosqlite.Connection) -> None:
            async with conn.execute(activity_store.TAG_CHANGE_INSERT, detail.values()):
                pass

        try:
            await self._db.run(write, write=True)
            return True
        except sqlite3.Error:
            log.exception("event_store record_tag_changes failed", extra={"_activity": True})
            return False

    async def record_nfo_changes(self, detail: activity_store.NfoChangeWrite) -> bool:
        """Report lost Undo detail separately from the file write it follows."""

        async def write(conn: aiosqlite.Connection) -> None:
            async with conn.execute(activity_store.NFO_CHANGE_INSERT, detail.values()):
                pass

        try:
            await self._db.run(write, write=True)
            return True
        except sqlite3.Error:
            log.exception("event_store record_nfo_changes failed", extra={"_activity": True})
            return False

    async def record_alias(self, alias: activity_store.AliasWrite) -> None:
        """Retain the only observation that can connect old links and History."""

        async def write(conn: aiosqlite.Connection) -> None:
            async with conn.execute(activity_store.ALIAS_INSERT, alias.values()):
                pass

        try:
            await self._db.run(write, write=True)
        except sqlite3.Error:
            # A failed alias cannot roll back the identity change. Make the lost
            # routing evidence explicit without recursively writing to this DB.
            log.exception(
                "event_store " + activity_store.ALIAS_FAILURE,
                alias.old_id,
                alias.new_id,
                extra={"_activity": True},
            )

    async def record_derived_image(self, digest: str, *, original: str) -> None:
        """Keep a written copy's original knowable after the file worker ends."""

        async def write(conn: aiosqlite.Connection) -> None:
            async with conn.execute(activity_store.DERIVED_IMAGE_INSERT, (digest, original)):
                pass

        try:
            await self._db.run(write, write=True)
        except sqlite3.Error:
            # The file is already written. Report lost provenance without
            # misreporting that write or recursively recording into this DB.
            log.exception(
                "event_store " + activity_store.DERIVED_IMAGE_FAILURE,
                digest,
                original,
                extra={"_activity": True},
            )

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
