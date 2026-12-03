"""Application-owned aiosqlite access for background work in the existing database.

Queued reads may be cancelled; accepted writes and executing reads own their
connection/cursor through completion. Neither can outlive this owner's close.
Whole operations serialize, so a demo reset cannot close a connection underneath
another cursor. Single-statement writes use the store's existing autocommit mode.
Provider-cache failures can fall back to a live request. Ignore bookmarks are
user decisions: an unreadable map raises so a writer cannot silently ignore them.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import aiosqlite

from . import activity_store, async_store

log = logging.getLogger(__name__)
# Never mirror a cache failure back into the database that just failed.
_LOG_ONLY = {"_activity": True}


class JobStore:
    """One lazy connection, owned by Jobs alongside its bounded file workers."""

    def __init__(self) -> None:
        self._db = async_store.Connection()

    async def close(self) -> None:
        """Refuse new operations, then drain accepted work and close once."""
        await self._db.close()

    async def ignored_updates(self) -> dict[str, activity_store.IgnoredUpdate]:
        """Strict bookmark read: unavailable is distinct from nothing ignored."""

        async def read(conn: aiosqlite.Connection) -> dict[str, activity_store.IgnoredUpdate]:
            async with conn.execute(activity_store.IGNORED_UPDATES_SELECT) as cursor:
                return activity_store.ignored_updates_from_rows(await cursor.fetchall())

        try:
            return await self._db.run(read, write=False)
        except sqlite3.Error as exc:
            log.exception("job_store ignored_updates() failed", extra=_LOG_ONLY)
            raise activity_store.StoreUnavailableError("could not read ignored updates") from exc

    async def release_fetch_times(self, inc: str) -> dict[str, datetime]:
        """Strict timestamp snapshot; callers choose how to handle an unavailable read."""

        async def read(conn: aiosqlite.Connection) -> dict[str, datetime]:
            async with conn.execute(activity_store.RELEASE_FETCH_TIMES_SELECT, (inc,)) as cursor:
                return activity_store.fetch_times_from_rows(await cursor.fetchall(), kind="release")

        try:
            return await self._db.run(read, write=False)
        except sqlite3.Error as exc:
            log.exception("job_store release_fetch_times() failed", extra=_LOG_ONLY)
            raise activity_store.StoreUnavailableError(
                "could not read release fetch times"
            ) from exc

    async def artist_fetch_times(self) -> dict[str, datetime]:
        """Artist timestamps share the release check's queue and connection.

        No payloads are loaded. Merged artists are stored under the ID the file
        still carries (`artist_keys`), so it finds the date of its last read.
        Unknown dates make artists due, just as they do for releases.
        """

        async def read(conn: aiosqlite.Connection) -> dict[str, datetime]:
            async with conn.execute(activity_store.ARTIST_FETCH_TIMES_SELECT) as cursor:
                return activity_store.fetch_times_from_rows(await cursor.fetchall(), kind="artist")

        try:
            return await self._db.run(read, write=False)
        except sqlite3.Error:
            log.exception(
                "job_store artist_fetch_times() failed — the background update "
                "check will treat every identified artist as due",
                extra=_LOG_ONLY,
            )
            return {}

    async def cached_release(self, mbid: str, inc: str) -> activity_store.CachedRelease | None:
        async def read(conn: aiosqlite.Connection) -> activity_store.CachedRelease | None:
            async with conn.execute(activity_store.RELEASE_SELECT, (mbid, inc)) as cursor:
                return activity_store.release_from_row(mbid, await cursor.fetchone())

        try:
            return await self._db.run(read, write=False)
        except sqlite3.Error:
            # A cache miss can fetch again; failures must still expose the cost.
            log.exception(
                "job_store cached_release(%s) failed — a live request may be needed",
                mbid,
                extra=_LOG_ONLY,
            )
            return None

    async def store_release(self, mbid: str, inc: str, payload: Mapping[str, Any]) -> None:
        try:
            blob = json.dumps(payload, sort_keys=True)
        except TypeError, ValueError:
            log.exception("job_store store_release(%s) could not serialise", mbid, extra=_LOG_ONLY)
            return
        parameters = (mbid, inc, datetime.now(UTC).isoformat(), blob)

        async def write(conn: aiosqlite.Connection) -> None:
            async with conn.execute(activity_store.RELEASE_UPSERT, parameters):
                pass  # Autocommit completes before execute returns.

        try:
            await self._db.run(write, write=True)
        except sqlite3.Error:
            # Cache recording cannot turn a successful provider fetch into failure.
            log.exception("job_store store_release(%s) failed", mbid, extra=_LOG_ONLY)

    async def cached_cover_art(self, mbid: str) -> activity_store.CachedCoverArt | None:
        async def read(conn: aiosqlite.Connection) -> activity_store.CachedCoverArt | None:
            async with conn.execute(activity_store.COVER_ART_SELECT, (mbid,)) as cursor:
                return activity_store.cover_art_from_row(await cursor.fetchone())

        try:
            return await self._db.run(read, write=False)
        except sqlite3.Error:
            log.exception("job_store cached_cover_art(%s) failed", mbid, extra=_LOG_ONLY)
            return None

    async def store_cover_art(self, mbid: str, answer: activity_store.CachedCoverArt) -> None:
        parameters = activity_store.cover_art_parameters(mbid, answer)

        async def write(conn: aiosqlite.Connection) -> None:
            async with conn.execute(activity_store.COVER_ART_UPSERT, parameters):
                pass

        try:
            await self._db.run(write, write=True)
        except sqlite3.Error:
            log.exception("job_store store_cover_art(%s) failed", mbid, extra=_LOG_ONLY)
