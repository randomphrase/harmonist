"""Awaitable artist observations in the existing activity database (#1045).

aiosqlite owns the worker and its queue. Synchronous file writers still record
audit/history through activity_store; the artist runtime drains those writers
and accepted observations before closing this connection.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import aiosqlite

from . import activity_store

log = logging.getLogger(__name__)
# A cache-write failure must not make the log mirror re-enter the same store.
_LOG_ONLY = {"_activity": True}


@dataclass(frozen=True)
class ArtistRead:
    """One live answer and the cache writes its optional lookups belong to.

    The existing fetched-at value distinguishes even identical MB answers
    read twice. No extra persistent state is needed for publication (#1082).
    """

    payload: dict[str, Any]
    keys: tuple[str, ...]
    fetched_at: datetime
    generation: int

    def matches(self, stored: activity_store.CachedArtist | None) -> bool:
        return (
            self.generation == activity_store.generation()
            and stored is not None
            and stored.fetched_at == self.fetched_at
            and stored.payload == self.payload
        )


class ArtistStore:
    """One lazily opened connection, owned and closed by the artist runtime."""

    def __init__(self) -> None:
        self._connection: aiosqlite.Connection | None = None
        self._generation: int | None = None
        self._opening = asyncio.Lock()
        self._closed = False
        self._latest: dict[str, datetime] = {}

    def current(self, read: ArtistRead) -> bool:
        """Loop-local guard after awaiting a cache read, before claiming news."""
        return read.generation == activity_store.generation() and all(
            self._latest.get(key) == read.fetched_at for key in read.keys
        )

    async def _connect(self) -> aiosqlite.Connection:
        async with self._opening:
            if self._closed:
                raise RuntimeError("artist store is closed")
            # Read before connecting: a store replaced in between leaves a
            # mismatch, so the next call reconnects rather than trusting this one.
            generation = activity_store.generation()
            if self._connection is not None and generation != self._generation:
                # Reset demo replaced the store under this runtime; answers
                # written to the old one would land where no page reads them.
                stale, self._connection = self._connection, None
                await stale.close()
            if self._connection is None:
                # The public constructor runs this connector on its own worker,
                # including any lazy in-memory initialization, never on the loop.
                self._connection = await aiosqlite.Connection(
                    activity_store.open_artist_connection, iter_chunk_size=64
                )
                self._generation = generation
            return self._connection

    async def store_artist(
        self, mbid: str, payload: Mapping[str, Any], *, fetched_at: datetime | None = None
    ) -> None:
        """Keep a live answer under its returned ID, preserving earlier lookup notes."""
        fetched_at = fetched_at or datetime.now(UTC)
        self._latest[mbid] = fetched_at
        try:
            blob = json.dumps(payload, sort_keys=True)
            conn = await self._connect()
            async with conn.execute(
                activity_store.ARTIST_UPSERT,
                (mbid, fetched_at.isoformat(), blob),
            ):
                pass  # isolation_level=None: the statement commits before returning.
        except sqlite3.Error, TypeError, ValueError:
            log.exception("artist_store store_artist(%s) failed", mbid, extra=_LOG_ONLY)

    async def keep_lookups(
        self,
        mbid: str,
        *,
        read: ArtistRead,
        biography: Mapping[str, Any] | None,
        picture: Mapping[str, Any] | None,
    ) -> None:
        """Keep a lookup only beside the exact read that started it (#1082).

        Compare and update in one SQLite statement, including when a sync
        writer or another alias has refreshed the row while this was queued.
        """
        for sql, lookup, name in (
            (activity_store.ARTIST_BIOGRAPHY_UPDATE, biography, "biography"),
            (activity_store.ARTIST_PICTURE_UPDATE, picture, "picture"),
        ):
            if lookup is None:
                continue
            try:
                blob = json.dumps(dict(lookup), sort_keys=True)
                conn = await self._connect()
                if self._generation != read.generation:
                    continue  # The store was replaced while this lookup was in flight.
                async with conn.execute(
                    sql + " AND fetched_at = ? AND payload = ?",
                    (
                        blob,
                        mbid,
                        read.fetched_at.isoformat(),
                        json.dumps(read.payload, sort_keys=True),
                    ),
                ):
                    pass
            except sqlite3.Error, TypeError, ValueError:
                log.exception("artist_store %s lookup(%s) failed", name, mbid, extra=_LOG_ONLY)

    async def close(self) -> None:
        """Drain aiosqlite's queue after the runtime has drained accepted work."""
        async with self._opening:
            self._closed = True
            if self._connection is not None:
                await self._connection.close()
                self._connection = None
