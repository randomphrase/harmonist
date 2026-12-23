"""Awaitable artist observations in the existing activity database (#1045).

aiosqlite owns the worker; async_store bounds admission and discards cancelled
queued reads. Synchronous file writers still record audit/history through
activity_store; the artist runtime drains those writers and accepted observations
before closing this connection.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

import aiosqlite

from . import activity_store, artist_images, artist_nfo, async_store, event_store, nfo_history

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
        self._db = async_store.Connection()
        self.events = event_store.Events(self._db)
        self._latest: dict[str, datetime] = {}

    def current(self, read: ArtistRead) -> bool:
        """Loop-local guard after awaiting a cache read, before claiming news."""
        return read.generation == activity_store.generation() and all(
            self._latest.get(key) == read.fetched_at for key in read.keys
        )

    async def cached_artist(self, mbid: str) -> activity_store.CachedArtist | None:
        """A stored observation; an unreadable store raises, never means missing."""

        async def read(conn: aiosqlite.Connection) -> activity_store.CachedArtist | None:
            async with conn.execute(activity_store.ARTIST_SELECT, (mbid,)) as cursor:
                return activity_store.artist_from_row(mbid, await cursor.fetchone())

        try:
            return await self._db.run(read, write=False)
        except sqlite3.Error as exc:
            log.exception("artist_store cached_artist(%s) failed", mbid, extra=_LOG_ONLY)
            raise activity_store.StoreUnavailableError("could not read the stored artist") from exc

    async def cached_artists(
        self, mbids: Iterable[str], *, held: Mapping[str, bytes] | None = None
    ) -> dict[str, activity_store.CachedArtist]:
        """Read a listing's answers in bounded batches, without a file worker.

        A poll compares each stored introduction with the single NFO that
        holds it. Discard matching text as the cursor advances, before the
        listing accumulates it. A conflict needs the full answer per file.
        """
        wanted = sorted(set(mbids))
        if not wanted:
            return {}

        async def read(conn: aiosqlite.Connection) -> dict[str, activity_store.CachedArtist]:
            found: dict[str, activity_store.CachedArtist] = {}
            for start in range(0, len(wanted), 500):
                chunk = wanted[start : start + 500]
                async with conn.execute(
                    "SELECT mbid, payload, fetched_at, biography, picture FROM mb_artist_cache "
                    f"WHERE mbid IN ({', '.join('?' * len(chunk))})",
                    chunk,
                ) as cursor:
                    async for mbid, *row in cursor:
                        cached = activity_store.artist_from_row(mbid, row)
                        if cached is None:
                            continue
                        if held and mbid in held and cached.biography:
                            text = cached.biography.get("text")
                            if (
                                isinstance(text, str)
                                and artist_nfo.biography_digest(artist_nfo.biography_html(text))
                                == held[mbid]
                            ):
                                cached = replace(cached, biography=None)
                        found[mbid] = cached
            return found

        try:
            return await self._db.run(read, write=False)
        except sqlite3.Error as exc:
            log.exception("artist_store cached_artists failed", extra=_LOG_ONLY)
            raise activity_store.StoreUnavailableError("could not read the stored artists") from exc

    async def history(
        self, key: str
    ) -> tuple[list[activity_store.StoredEvent], dict[int, activity_store.NfoChanges]]:
        """History and its write detail; filesystem-based Undo checks stay outside SQL."""

        async def read(
            conn: aiosqlite.Connection,
        ) -> tuple[list[activity_store.StoredEvent], dict[int, activity_store.NfoChanges]]:
            async with conn.execute(
                activity_store.ARTIST_HISTORY_SELECT, (key, key, 200)
            ) as cursor:
                events = [activity_store.event_from_row(row) for row in await cursor.fetchall()]
            ids = [e.id for e in events if e.source is activity_store.Source.AUDIT]
            if not ids:
                return events, {}
            async with conn.execute(activity_store.nfo_changes_query(ids), ids) as cursor:
                detail = activity_store.nfo_changes_from_rows(await cursor.fetchall())
            return events, detail

        try:
            return await self._db.run(read, write=False)
        except sqlite3.Error as exc:
            log.exception("artist_store history(%s) failed", key, extra=_LOG_ONLY)
            raise activity_store.StoreUnavailableError(
                "could not read this artist's history"
            ) from exc

    async def newest_nfo_writes(
        self, files: Iterable[str]
    ) -> dict[str, tuple[activity_store.NfoChanges, datetime]]:
        """The newest write recorded for each of `files`, relative to the
        library root, and when it was made."""
        wanted = sorted(set(files))
        if not wanted:
            return {}

        async def read(
            conn: aiosqlite.Connection,
        ) -> dict[str, tuple[activity_store.NfoChanges, datetime]]:
            found: dict[str, tuple[activity_store.NfoChanges, datetime]] = {}
            for start in range(0, len(wanted), 500):
                chunk = wanted[start : start + 500]
                async with conn.execute(
                    "SELECT id, ts FROM events WHERE id IN (SELECT MAX(event_id) FROM nfo_changes "
                    f"WHERE file IN ({', '.join('?' * len(chunk))}) GROUP BY file)",
                    chunk,
                ) as cursor:
                    made = {int(id_): ts for id_, ts in await cursor.fetchall()}
                if not made:
                    continue
                async with conn.execute(
                    activity_store.nfo_changes_query(list(made)), list(made)
                ) as cursor:
                    detail = activity_store.nfo_changes_from_rows(await cursor.fetchall())
                for event_id, record in detail.items():
                    found[record.file] = record, datetime.fromisoformat(made[event_id])
            return found

        try:
            return await self._db.run(read, write=False)
        except sqlite3.Error as exc:
            log.exception("artist_store newest_nfo_writes failed", extra=_LOG_ONLY)
            raise activity_store.StoreUnavailableError("could not read the NFO writes") from exc

    async def recorded_images(self, files: Iterable[str]) -> dict[str, artist_images.Recorded]:
        """What History says of each of `files` since it was last created
        (#1303): which write created it, and whether Harmonist has put an image
        beside it. Files it says nothing of are left out.

        Reads only the ID from each write's changes, which can hold a whole
        biography, since the Artists page asks about every file without an
        image."""
        wanted = sorted(set(files))
        if not wanted:
            return {}

        async def read(conn: aiosqlite.Connection) -> dict[str, artist_images.Recorded]:
            found: dict[str, artist_images.Recorded] = {}
            for start in range(0, len(wanted), 500):
                chunk = wanted[start : start + 500]
                async with conn.execute(
                    "SELECT event_id, file, picture, created IS NOT NULL, json_extract("
                    "CASE WHEN json_valid(changes) THEN changes END, '$.musicbrainzartistid') "
                    f"FROM nfo_changes WHERE file IN ({', '.join('?' * len(chunk))}) "
                    "ORDER BY event_id",
                    chunk,
                ) as cursor:
                    async for event_id, file, picture, whole, ids in cursor:
                        before, after = json.loads(ids) if ids else ("", "")
                        if whole and before is None:
                            found[file] = artist_images.Recorded(created=event_id)
                        elif after is None:
                            # Undoing the creation removed the file: whatever
                            # is there now isn't what these writes were made to.
                            found.pop(file, None)
                            continue
                        if picture is not None:
                            # Added or, by an Undo, taken away: one was there.
                            found[file] = replace(
                                found.get(file, artist_images.Recorded()), had_image=True
                            )
            return found

        try:
            return await self._db.run(read, write=False)
        except sqlite3.Error as exc:
            log.exception("artist_store recorded_images failed", extra=_LOG_ONLY)
            raise activity_store.StoreUnavailableError("could not read the NFO writes") from exc

    async def successors(self, key: str, *, max_hops: int = 20) -> list[str]:
        """Follow recorded NFO moves; selection of a live page stays with routing."""

        async def read(conn: aiosqlite.Connection) -> list[str]:
            chain: list[str] = []
            seen = {key}
            current = key
            for _ in range(max_hops):
                async with conn.execute(
                    activity_store.ARTIST_SUCCESSOR_SELECT, (current,)
                ) as cursor:
                    row = await cursor.fetchone()
                if row is None or row[0] in seen:
                    break
                current = str(row[0])
                seen.add(current)
                chain.append(current)
            return chain

        try:
            return await self._db.run(read, write=False)
        except sqlite3.Error as exc:
            log.exception("artist_store successors(%s) failed", key, extra=_LOG_ONLY)
            raise activity_store.StoreUnavailableError(
                "could not follow this artist page's history"
            ) from exc

    async def undo_record(self, key: str, event_id: int) -> activity_store.NfoChanges | None:
        """One entry, only if it belongs to this page's bounded History window.

        Membership and detail share admission and connection lifetime; no file
        worker or write slot is needed before the record has been found.
        """

        async def read(conn: aiosqlite.Connection) -> activity_store.NfoChanges | None:
            async with conn.execute(
                f"SELECT id FROM ({activity_store.ARTIST_HISTORY_SELECT}) WHERE id = ?",
                (key, key, 200, event_id),
            ) as cursor:
                if await cursor.fetchone() is None:
                    return None
            async with conn.execute(
                activity_store.nfo_changes_query([event_id]), [event_id]
            ) as cursor:
                return activity_store.nfo_changes_from_rows(await cursor.fetchall()).get(event_id)

        try:
            return await self._db.run(read, write=False)
        except sqlite3.Error as exc:
            log.exception("artist_store undo_record(%s, %s) failed", key, event_id, extra=_LOG_ONLY)
            raise activity_store.StoreUnavailableError(
                "could not read this artist's undo record"
            ) from exc

    async def biography_credit(self, key: str, value: str | None) -> nfo_history.Credit | None:
        """The same bounded history and exact text attribution as the artist page."""
        if not (value or "").strip():
            return None
        _events, detail = await self.history(key)
        return nfo_history.biography_credit_from(detail, value)

    async def store_artist(
        self, mbid: str, payload: Mapping[str, Any], *, fetched_at: datetime | None = None
    ) -> None:
        """Keep a live answer under its returned ID, preserving earlier lookup notes."""
        fetched_at = fetched_at or datetime.now(UTC)
        self._latest[mbid] = fetched_at
        try:
            blob = json.dumps(payload, sort_keys=True)
            parameters = (mbid, fetched_at.isoformat(), blob)

            async def write(conn: aiosqlite.Connection) -> None:
                async with conn.execute(activity_store.ARTIST_UPSERT, parameters):
                    pass  # Autocommit completes before execute returns.

            await self._db.run(write, write=True)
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
            await self._keep_lookup(mbid, read, sql, lookup, name)

    async def _keep_lookup(
        self,
        mbid: str,
        read: ArtistRead,
        sql: str,
        lookup: Mapping[str, Any],
        name: str,
    ) -> None:
        try:
            blob = json.dumps(dict(lookup), sort_keys=True)
            parameters = (
                blob,
                mbid,
                read.fetched_at.isoformat(),
                json.dumps(read.payload, sort_keys=True),
            )

            async def write(conn: aiosqlite.Connection) -> None:
                if self._db.generation != read.generation:
                    return  # A replaced demo store must not receive an old lookup.
                async with conn.execute(sql + " AND fetched_at = ? AND payload = ?", parameters):
                    pass

            await self._db.run(write, write=True)
        except sqlite3.Error, TypeError, ValueError:
            log.exception("artist_store %s lookup(%s) failed", name, mbid, extra=_LOG_ONLY)

    async def close(self) -> None:
        """Drain accepted observations and reads after the runtime's file work."""
        await self._db.close()
