"""Owned provider-cache operations and aiosqlite access to the existing database.

Queued reads may be cancelled; accepted writes and executing reads own their
connection/cursor through completion. Neither can outlive this owner's close.
Whole operations serialize, so a demo reset cannot close a connection underneath
another cursor. Single-statement writes use the store's existing autocommit mode.
Provider-cache failures can fall back to a live request. Ignore bookmarks are
user decisions: failed reads and writes raise so callers cannot silently lose them.
Passive provider operations share through publication; their HTTP policy stays
with the caller. Shutdown cancels reads needed only by passive callers; evidence
needed by accepted album completions stays owned until those completions drain.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import batched
from typing import Any

import aiosqlite

from . import activity_store, album_files, album_moves, async_store, audio_damage, event_store
from .async_shared import Shared
from .async_shutdown import Shutdown
from .models import Release

log = logging.getLogger(__name__)
# Never mirror a cache failure back into the database that just failed.
_LOG_ONLY = {"_activity": True}


@dataclass(frozen=True)
class FolderMove:
    event_id: int
    before: str
    after: str
    identity: str


@dataclass(frozen=True)
class ActivityPage:
    """A complete feed read; failed reads never publish a partial page or token."""

    version: str
    events: list[activity_store.StoredEvent]
    by_action: dict[str, list[activity_store.StoredEvent]]
    unscoped: list[activity_store.StoredEvent]
    has_more: bool


@dataclass(frozen=True)
class AlbumHistory:
    """An album's events and their detail, ready for History or an Undo plan."""

    events: list[activity_store.StoredEvent]
    detail: dict[int, activity_store.TagChanges]


@dataclass(frozen=True)
class AudioObservation:
    signature: str
    fingerprint: str
    duration: int
    response: str | None = None
    fetched_at: str | None = None


@dataclass(frozen=True)
class AudioFailure:
    message: str
    failed_at: str | None


@dataclass(frozen=True)
class AudioCache:
    """What is known about each version of a file, by `album_files.signature`:
    a folder's name says nothing about the audio in it (#1425)."""

    saved: dict[str, AudioObservation]
    failures: dict[str, AudioFailure]


@dataclass(frozen=True)
class LyricCheck:
    """`signature` is of everything the answer depends on. `file` is the version
    of the file alone, or None on a check from before it was recorded."""

    signature: str
    file: str | None
    checked_at: str | None
    matches: str | None
    failed_at: str | None = None


async def _forget_older(conn: aiosqlite.Connection, table: str, signature: str) -> None:
    """A new version of a file replaces the record of the last (#1425)."""
    async with conn.execute(
        f"DELETE FROM {table} WHERE signature >= ? AND signature < ? AND signature != ?",
        (*album_files.versions(signature), signature),
    ):
        pass


class JobStore:
    """One lazy connection, owned by Jobs alongside its bounded file workers."""

    def __init__(self) -> None:
        self._db = async_store.Connection()
        self.events = event_store.Events(self._db)
        # Cache policy remains with each provider. This owner keeps equivalent
        # passive misses together until their answer is published to this store.
        self.refreshes = Shared[tuple[str, str, timedelta, int], Release]("Passive cache refresh")
        # Kept alive through accepted file writes, including late reads after
        # Jobs.stop(). Storage closes only after those workers have drained.
        self.provenance_reads = Shared[tuple[int, int], Mapping[str, str] | None](
            "Image provenance"
        )
        self._shutdown = Shutdown("job store")

    async def close(self) -> None:
        """Refuse new operations, then drain accepted work and close once."""
        self.refreshes.stop()
        self.provenance_reads.stop()
        self._db.stop()
        await self._shutdown.wait(self._close)

    async def _close(self) -> None:
        try:
            await self.refreshes.close()
        finally:
            try:
                await self.provenance_reads.close()
            finally:
                await self._db.close()

    async def lyric_checks(
        self, *, matches_only: bool = False, signatures: list[str] | None = None
    ) -> dict[str, LyricCheck]:
        """By `LyricCheck.signature`. Only a discovery pass needs misses and
        retry dates."""

        async def read(conn: aiosqlite.Connection) -> dict[str, LyricCheck]:
            sql = "SELECT signature,file,checked_at,matches,failed_at FROM timing_checks"
            if matches_only:
                sql += " WHERE matches IS NOT NULL"
            if signatures is not None:
                sql += (
                    (" AND " if matches_only else " WHERE ")
                    + "signature IN ("
                    + ",".join("?" for _ in signatures)
                    + ")"
                )
            async with conn.execute(sql, signatures or []) as cursor:
                return {row[0]: LyricCheck(*row) async for row in cursor}

        return await self._db.run(read, write=False)

    async def forget_lyric_check(self, check: LyricCheck) -> None:
        async def forget(conn: aiosqlite.Connection) -> None:
            async with conn.execute(
                "DELETE FROM timing_checks WHERE signature=? AND matches=?",
                (check.signature, check.matches),
            ):
                pass

        await self._db.run(forget, write=True)

    async def remember_lyric_check(self, check: LyricCheck) -> None:
        async def save(conn: aiosqlite.Connection) -> None:
            assert check.file is not None
            # Only an older version of the file is replaced. The same one can be
            # in two folders with different choices, each a question of its own.
            async with conn.execute(
                "DELETE FROM timing_checks WHERE file >= ? AND file < ? AND file != ?",
                (*album_files.versions(check.file), check.file),
            ):
                pass
            async with conn.execute(
                "INSERT OR REPLACE INTO timing_checks(signature,file,checked_at,matches,failed_at) "
                "VALUES (?,?,?,?,?)",
                (check.signature, check.file, check.checked_at, check.matches, check.failed_at),
            ):
                pass

        await self._write_together(save)

    async def _write_together(
        self, save: Callable[[aiosqlite.Connection], Awaitable[None]]
    ) -> None:
        """Every statement of `save`, or none of them."""

        async def write(conn: aiosqlite.Connection) -> None:
            await conn.execute("BEGIN")
            try:
                await save(conn)
                await conn.execute("COMMIT")
            except BaseException:
                await conn.execute("ROLLBACK")
                raise

        await self._db.run(write, write=True)

    async def audio_gaps(self) -> audio_damage.Observations:
        async def read(conn: aiosqlite.Connection) -> audio_damage.Observations:
            async with conn.execute("SELECT signature, spans, muted FROM decoding_gaps") as cursor:
                return {signature: (spans, bool(muted)) async for signature, spans, muted in cursor}

        return await self._db.run(read, write=False)

    async def audio_gap_signatures(self) -> set[str]:
        """File versions with confirmed gaps, without loading playback times or mute settings."""

        async def read(conn: aiosqlite.Connection) -> set[str]:
            async with conn.execute(
                "SELECT signature FROM decoding_gaps WHERE json_array_length(spans) > 0"
            ) as cursor:
                return {signature async for (signature,) in cursor}

        return await self._db.run(read, write=False)

    async def remember_gaps(self, signature: str, gaps: list[audio_damage.Gap]) -> None:
        async def save(conn: aiosqlite.Connection) -> None:
            await _forget_older(conn, "decoding_gaps", signature)
            async with conn.execute(
                "INSERT INTO decoding_gaps(signature,spans) VALUES (?,?) ON CONFLICT DO NOTHING",
                (signature, audio_damage.SPANS.dump_json(gaps).decode()),
            ):
                pass

        await self._write_together(save)

    async def mute_audio_gaps(self, finding: audio_damage.Finding, mute: bool) -> bool:
        async def update(conn: aiosqlite.Connection) -> bool:
            await conn.execute("BEGIN")
            try:
                async with conn.executemany(
                    "UPDATE decoding_gaps SET muted = ? WHERE signature = ?",
                    [(mute, t.signature) for t in finding.tracks],
                ) as cursor:
                    matched = cursor.rowcount == len(finding.tracks)
                await conn.execute("COMMIT" if matched else "ROLLBACK")
                return matched
            except BaseException:
                await conn.execute("ROLLBACK")
                raise

        return await self._db.run(update, write=True)

    async def audio_observations(self, signatures: list[str]) -> AudioCache:
        async def read(conn: aiosqlite.Connection) -> AudioCache:
            found: dict[str, AudioObservation] = {}
            failures: dict[str, AudioFailure] = {}
            for start in range(0, len(signatures), 500):
                chunk = signatures[start : start + 500]
                async with conn.execute(
                    "SELECT signature, fingerprint, duration, response, fetched_at "
                    f"FROM audio_fingerprints WHERE signature IN ({','.join('?' * len(chunk))})",
                    chunk,
                ) as cursor:
                    async for row in cursor:
                        found[row[0]] = AudioObservation(*row)
                async with conn.execute(
                    "SELECT signature, message, failed_at FROM fingerprint_failures "
                    f"WHERE signature IN ({','.join('?' * len(chunk))})",
                    chunk,
                ) as cursor:
                    async for signature, message, failed_at in cursor:
                        failures[signature] = AudioFailure(message, failed_at)
            return AudioCache(found, failures)

        return await self._db.run(read, write=False)

    async def remember_audio_failure(self, signature: str, message: str) -> None:
        async def save(conn: aiosqlite.Connection) -> None:
            await _forget_older(conn, "fingerprint_failures", signature)
            async with conn.execute(
                "INSERT OR REPLACE INTO fingerprint_failures (signature, message, failed_at) "
                "VALUES (?, ?, ?)",
                (signature, message, datetime.now(UTC).isoformat()),
            ):
                pass

        await self._write_together(save)

    async def remember_audio(self, value: AudioObservation) -> None:
        async def save(conn: aiosqlite.Connection) -> None:
            await _forget_older(conn, "audio_fingerprints", value.signature)
            async with conn.execute(
                "INSERT OR REPLACE INTO audio_fingerprints "
                "(signature, fingerprint, duration, response, fetched_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    value.signature,
                    value.fingerprint,
                    value.duration,
                    value.response,
                    value.fetched_at,
                ),
            ):
                pass
            if value.response is not None:
                # Publish a successful retry and clear its error as a single change.
                async with conn.execute(
                    "DELETE FROM fingerprint_failures WHERE signature >= ? AND signature < ?",
                    album_files.versions(value.signature),
                ):
                    pass

        await self._write_together(save)

    async def retag_audio(self, values: tuple[str, str]) -> None:
        async def save(conn: aiosqlite.Connection) -> None:
            for statement in activity_store.AUDIO_RETAG:
                await conn.execute(statement, values)

        await self._write_together(save)

    async def derived_images(self) -> dict[str, str]:
        """Read copy/original pairs; a failure is distinct from an empty cache."""

        async def read(conn: aiosqlite.Connection) -> dict[str, str]:
            async with conn.execute("SELECT digest, original FROM derived_images") as cursor:
                return {digest: original for digest, original in await cursor.fetchall()}

        try:
            return await self._db.run(read, write=False)
        except sqlite3.Error as exc:
            log.exception(
                "could not read which images were squished — each squished copy "
                "reads as an image of its own until the store can be read",
                extra=_LOG_ONLY,
            )
            raise activity_store.StoreUnavailableError(
                "could not read which images were squished"
            ) from exc

    async def already_discovered(self, album_ids: Sequence[str]) -> set[str]:
        """Read the discovery ledger before recording new scan outcomes."""
        if not album_ids:
            return set()

        async def read(conn: aiosqlite.Connection) -> set[str]:
            found: set[str] = set()
            for start in range(0, len(album_ids), 500):
                chunk = album_ids[start : start + 500]
                async with conn.execute(
                    f"SELECT DISTINCT album_id FROM events WHERE album_id IN ({','.join('?' * len(chunk))}) "
                    "AND source = ? AND message LIKE ?",
                    [
                        *chunk,
                        activity_store.Source.AUDIT.value,
                        f"{activity_store.DISCOVERY_EVENT} %",
                    ],
                ) as cursor:
                    found.update(row[0] for row in await cursor.fetchall())
            return found

        try:
            return await self._db.run(read, write=False)
        except sqlite3.Error as exc:
            log.exception("job_store already_discovered failed", extra=_LOG_ONLY)
            raise activity_store.StoreUnavailableError(
                "could not read the discovery records"
            ) from exc

    async def activity_feed(
        self, *, limit: int = 50, offset: int = 0, include_audit: bool = False, have: str = ""
    ) -> ActivityPage | None:
        """Read a page under one admission; None means an unchanged poll.

        Pages count outcomes, never audit rows. Detail is fetched in one grouped
        query, with separate bounded rows for records outside any action. The
        connection owns all cursors through completion and demo-reset handling.
        No read transaction spans these queries: concurrent recording stays free
        to commit, and the earlier version conservatively triggers another poll.
        """

        async def read(conn: aiosqlite.Connection) -> ActivityPage | None:
            try:
                async with conn.execute(activity_store.EVENT_VERSION_SELECT) as cursor:
                    row = await cursor.fetchone()
                    assert row is not None
                    # Use the generation of THIS connection, even if a reset
                    # happens during the read; the next operation reconnects.
                    version = (
                        f"{self._db.generation}:{row[0] or 0}.{row[1] or 0}"
                        f"-{include_audit:d}-{offset}-{limit}"
                    )
            except sqlite3.Error:
                # Versioning is an optimization. Still try the actual page, but
                # never claim it is unchanged if its version could not be read.
                log.exception("job_store activity version failed", extra=_LOG_ONLY)
                version = ""
            if have and have == version:
                return None
            sql, args = activity_store.recent_query(
                limit + 1, source=activity_store.Source.ACTIVITY, offset=offset
            )
            async with conn.execute(sql, args) as cursor:
                page = [activity_store.event_from_row(row) for row in await cursor.fetchall()]
            events = page[:limit]
            by_action: dict[str, list[activity_store.StoredEvent]] = {}
            unscoped: list[activity_store.StoredEvent] = []
            if include_audit and events:
                action_ids = list(dict.fromkeys(e.action_id for e in events if e.action_id))
                if action_ids:
                    async with conn.execute(
                        activity_store.audit_by_action_query(action_ids),
                        [activity_store.Source.AUDIT.value, *action_ids],
                    ) as cursor:
                        by_action = activity_store.audit_by_action_from_rows(
                            await cursor.fetchall()
                        )
                async with conn.execute(
                    activity_store.UNSCOPED_AUDIT_SELECT,
                    (activity_store.Source.AUDIT.value, events[-1].ts.isoformat(), 200),
                ) as cursor:
                    unscoped = [
                        activity_store.event_from_row(row) for row in await cursor.fetchall()
                    ]
            return ActivityPage(version, events, by_action, unscoped, len(page) > limit)

        try:
            return await self._db.run(read, write=False)
        except sqlite3.Error as exc:
            log.exception("job_store activity_feed() failed", extra=_LOG_ONLY)
            raise activity_store.StoreUnavailableError("could not read the activity feed") from exc

    async def resolve_alias(self, album_id: str) -> str | None:
        """Follow a stale link under one admission, without occupying a file worker."""

        async def read(conn: aiosqlite.Connection) -> str | None:
            current = album_id
            seen = {current}
            for _ in range(20):
                async with conn.execute(
                    "SELECT new_id FROM album_aliases WHERE old_id = ?", (current,)
                ) as cursor:
                    row = await cursor.fetchone()
                if row is None or row[0] in seen:
                    break
                current = row[0]
                seen.add(current)
            return None if current == album_id else current

        try:
            return await self._db.run(read, write=False)
        except sqlite3.Error as exc:
            log.exception("job_store resolve_alias(%s) failed", album_id, extra=_LOG_ONLY)
            raise activity_store.StoreUnavailableError(
                "could not follow the album alias chain"
            ) from exc

    async def album_history(
        self, album_id: str, *, also: Sequence[str] = (), with_detail: bool = True
    ) -> AlbumHistory:
        """Own the identity walk, history and detail through one database operation.

        Shared history IDs join the same breadth-first walk, with the legacy
        twenty-hop bound and cycle protection. Re-download's waiting page needs
        only the events; normal History and the Undo plans require the detail.
        A query failure never publishes a partial history or an empty Undo plan.
        """

        async def read(conn: aiosqlite.Connection) -> AlbumHistory:
            ids = list(dict.fromkeys([album_id, *also]))
            seen = set(ids)
            frontier = ids.copy()
            for _ in range(20):
                if not frontier:
                    break
                async with conn.execute(
                    activity_store.alias_ancestors_query(frontier), frontier
                ) as cursor:
                    rows = await cursor.fetchall()
                frontier = list(dict.fromkeys(row[0] for row in rows if row[0] not in seen))
                seen.update(frontier)
                ids.extend(frontier)
            query = (
                activity_store.history_with_actions_query
                if with_detail
                else activity_store.album_history_query
            )
            async with conn.execute(query(ids), [*ids, 200, 0]) as cursor:
                events = [activity_store.event_from_row(row) for row in await cursor.fetchall()]
            if not with_detail or not events:
                return AlbumHistory(events, {})
            event_ids = [event.id for event in events]
            async with conn.execute(
                activity_store.tag_changes_query(event_ids), event_ids
            ) as cursor:
                detail = activity_store.tag_changes_from_rows(await cursor.fetchall())
            return AlbumHistory(events, detail)

        try:
            return await self._db.run(read, write=False)
        except sqlite3.Error as exc:
            log.exception("job_store album_history(%s) failed", album_id, extra=_LOG_ONLY)
            raise activity_store.StoreUnavailableError(
                "could not read this album's history"
            ) from exc

    async def artwork_backup_rows(self) -> list[tuple[Any, ...]]:
        """Read fresh retention evidence; the file worker parses and groups it.

        No cached protection set: later writes may have changed which History
        actions the next eviction must favour. Failure is distinct from empty;
        the retention caller owns the existing oldest-first fallback policy.
        """

        async def read(conn: aiosqlite.Connection) -> list[tuple[Any, ...]]:
            async with conn.execute(activity_store.ARTWORK_BACKUPS_SELECT) as cursor:
                return [tuple(row) for row in await cursor.fetchall()]

        try:
            return await self._db.run(read, write=False)
        except sqlite3.Error as exc:
            log.exception("job_store artwork_backup_rows failed", extra=_LOG_ONLY)
            raise activity_store.StoreUnavailableError("could not read artwork retention") from exc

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

    async def ignored_artist_updates(self) -> dict[str, activity_store.IgnoredArtistUpdate]:
        """Strict artist bookmarks; the listing caller owns its fallback policy."""

        async def read(conn: aiosqlite.Connection) -> dict[str, activity_store.IgnoredArtistUpdate]:
            async with conn.execute(activity_store.IGNORED_ARTIST_UPDATES_SELECT) as cursor:
                return activity_store.ignored_artist_updates_from_rows(await cursor.fetchall())

        try:
            return await self._db.run(read, write=False)
        except sqlite3.Error as exc:
            log.exception("job_store ignored_artist_updates() failed", extra=_LOG_ONLY)
            raise activity_store.StoreUnavailableError(
                "could not read ignored artist updates"
            ) from exc

    async def latest_album_move(self, key: str) -> album_moves.Recorded | None:
        """Only completed moves have detail. Undo consumes the whole group."""

        async def read(conn: aiosqlite.Connection) -> album_moves.Recorded | None:
            async with conn.execute(
                """SELECT f.event_id, e.action_id, f.album_id, f.old_path, f.new_path, f.identity
                   FROM album_folder_moves f JOIN events e ON e.id=f.event_id WHERE f.event_id = (
                       SELECT e.id FROM events e JOIN album_folder_moves m ON m.event_id=e.id
                       WHERE e.artist_id=? AND m.undo_of IS NULL AND NOT EXISTS (
                           SELECT 1 FROM album_folder_moves u WHERE u.undo_of=e.id
                       ) ORDER BY e.id DESC LIMIT 1
                   ) ORDER BY f.album_id""",
                (key,),
            ) as cursor:
                rows = list(await cursor.fetchall())
                if not rows:
                    return None
                return album_moves.Recorded(rows[0][0], rows[0][1], tuple(row[2:] for row in rows))

        try:
            return await self._db.run(read, write=False)
        except sqlite3.Error as exc:
            log.exception("Could not read album moves", extra=_LOG_ONLY)
            raise activity_store.StoreUnavailableError("Couldn’t read album moves.") from exc

    async def record_album_move(self, event: int, move: album_moves.Plan) -> None:
        async def save(conn: aiosqlite.Connection) -> None:
            await conn.executemany(
                "INSERT INTO album_folder_moves (event_id, album_id, old_path, new_path, identity, undo_of) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (event, f.album_id, str(f.source), str(f.target), f.identity, move.undo)
                    for f in move.folders
                ],
            )

        try:
            await self._write_together(save)
        except sqlite3.Error as exc:
            log.exception("Could not save album move", extra=_LOG_ONLY)
            raise activity_store.StoreUnavailableError(
                "Couldn’t save the move in History."
            ) from exc

    async def ignored_navidrome_artwork(self) -> dict[str, str]:
        """Artist keys and the exact picture search the owner dismissed."""

        async def read(conn: aiosqlite.Connection) -> dict[str, str]:
            async with conn.execute("SELECT artist_key, evidence FROM navidrome_ignores") as cursor:
                return {key: evidence for key, evidence in await cursor.fetchall()}

        try:
            return await self._db.run(read, write=False)
        except sqlite3.Error as exc:
            log.exception("Could not read Navidrome dismissals", extra=_LOG_ONLY)
            raise activity_store.StoreUnavailableError(
                "could not read Navidrome dismissals"
            ) from exc

    async def set_navidrome_ignore(self, key: str, evidence: str, ignore: bool) -> None:
        await self._bookmark_write(
            "INSERT INTO navidrome_ignores (artist_key, evidence) VALUES (?, ?) "
            "ON CONFLICT(artist_key) DO UPDATE SET evidence = excluded.evidence "
            "WHERE evidence != excluded.evidence"
            if ignore
            else "DELETE FROM navidrome_ignores WHERE artist_key = ? AND evidence = ?",
            (key, evidence),
        )

    async def _bookmark_write(
        self, sql: str, values: tuple[str, ...], *, what: str = "Ignore bookmark"
    ) -> int:
        """A committed mutation or a typed failure, never a successful-looking default."""

        async def write(conn: aiosqlite.Connection) -> int:
            async with conn.execute(sql, values) as cursor:
                return cursor.rowcount

        try:
            return await self._db.run(write, write=True)
        except sqlite3.Error as exc:
            log.exception("job_store bookmark write failed", extra=_LOG_ONLY)
            raise activity_store.StoreUnavailableError(f"could not change {what}") from exc

    async def ignore_update(self, album_id: str, *, release_version: str) -> None:
        await self._bookmark_write(
            "INSERT OR REPLACE INTO gardener_ignores (album_id, release_version, ignored_at) "
            "VALUES (?, ?, ?)",
            (album_id, release_version, datetime.now(UTC).isoformat()),
        )

    async def unignore_update(self, album_id: str, *aliases: str) -> bool:
        """Clear a local album's bookmark under both IDs when a release was merged."""
        ids = (album_id, *aliases)
        return (
            await self._bookmark_write(
                "DELETE FROM gardener_ignores WHERE album_id IN ("
                + ",".join("?" for _ in ids)
                + ")",
                ids,
            )
            > 0
        )

    async def ignore_artist_update(self, mbid: str, *, answer_version: str) -> None:
        await self._bookmark_write(
            "INSERT OR REPLACE INTO artist_ignores (mbid, answer_version, ignored_at) "
            "VALUES (?, ?, ?)",
            (mbid, answer_version, datetime.now(UTC).isoformat()),
        )

    async def unignore_artist_update(self, mbid: str) -> bool:
        return await self._bookmark_write("DELETE FROM artist_ignores WHERE mbid = ?", (mbid,)) > 0

    async def folder_ignores(self) -> dict[str, str]:
        async def read(conn: aiosqlite.Connection) -> dict[str, str]:
            async with conn.execute("SELECT mbid, evidence FROM artist_folder_ignores") as cursor:
                return {key: evidence for key, evidence in await cursor.fetchall()}

        try:
            return await self._db.run(read, write=False)
        except sqlite3.Error as exc:
            log.exception("Could not read folder warnings", extra=_LOG_ONLY)
            raise activity_store.StoreUnavailableError("could not read folder warnings") from exc

    async def ignore_folder(self, key: str, evidence: str, ignore: bool) -> None:
        await self._bookmark_write(
            "INSERT INTO artist_folder_ignores (mbid, evidence) VALUES (?, ?) "
            "ON CONFLICT(mbid) DO UPDATE SET evidence=excluded.evidence "
            "WHERE evidence!=excluded.evidence"
            if ignore
            else "DELETE FROM artist_folder_ignores WHERE mbid=? AND evidence=?",
            (key, evidence),
            what="folder warning",
        )

    async def latest_folder_move(self, key: str) -> FolderMove | None:
        async def read(conn: aiosqlite.Connection) -> FolderMove | None:
            async with conn.execute(
                "SELECT m.event_id, m.old_path, m.new_path, m.identity FROM events e "
                "JOIN artist_folder_moves m ON m.event_id=e.id WHERE e.artist_id=? "
                "ORDER BY e.id DESC LIMIT 1",
                (key,),
            ) as cursor:
                row = await cursor.fetchone()
                return FolderMove(*row) if row else None

        try:
            return await self._db.run(read, write=False)
        except sqlite3.Error as exc:
            log.exception("Could not read folder rename", extra=_LOG_ONLY)
            raise activity_store.StoreUnavailableError("could not read folder rename") from exc

    async def record_folder_move(
        self, key: str, move: FolderMove, aliases: Sequence[tuple[str, str]]
    ) -> None:
        """Only after a successful rename. Returning to a former ID must
        retire its outgoing alias before reversing the link, or Undo cycles."""

        async def save(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                "INSERT INTO artist_folder_moves VALUES (?, ?, ?, ?)",
                (move.event_id, move.before, move.after, move.identity),
            )
            await conn.execute("DELETE FROM artist_folder_ignores WHERE mbid=?", (key,))
            for old, new in aliases:
                await conn.execute("DELETE FROM album_aliases WHERE old_id=?", (new,))
                await conn.execute(
                    activity_store.ALIAS_INSERT, activity_store.AliasWrite(old, new).values()
                )

        try:
            await self._write_together(save)
        except sqlite3.Error as exc:
            log.exception("Could not save folder rename and album links", extra=_LOG_ONLY)
            raise activity_store.StoreUnavailableError("could not save folder rename") from exc

    async def artists_left(self) -> dict[str, datetime]:
        """The artists left without an NFO (#1186), by MBID, with when. Raises
        `StoreUnavailableError` rather than answering that none are."""

        async def read(conn: aiosqlite.Connection) -> dict[str, datetime]:
            async with conn.execute("SELECT mbid, left_at FROM artists_left") as cursor:
                rows = await cursor.fetchall()
            left: dict[str, datetime] = {}
            for mbid, stamp in rows:
                try:
                    left[mbid] = datetime.fromisoformat(stamp)
                except TypeError, ValueError:
                    # Still left: when only says so on the artist's page.
                    log.warning(
                        "artists_left row %s has an unreadable stamp", mbid, extra=_LOG_ONLY
                    )
                    left[mbid] = datetime.fromtimestamp(0, UTC)
            return left

        try:
            return await self._db.run(read, write=False)
        except sqlite3.Error as exc:
            log.exception("job_store artists_left() failed", extra=_LOG_ONLY)
            raise activity_store.StoreUnavailableError(
                "could not read the artists left without an NFO"
            ) from exc

    async def nfos_created(self) -> frozenset[str]:
        """The artists Harmonist has ever created an NFO for, by the page each
        was created from (#1381): their MBID. Raises `StoreUnavailableError`
        rather than answering that there are none, since one that's gone again
        would then be created again."""

        async def read(conn: aiosqlite.Connection) -> frozenset[str]:
            async with conn.execute(
                "SELECT DISTINCT key_before FROM nfo_changes WHERE created IS NOT NULL"
            ) as cursor:
                return frozenset([str(key) async for (key,) in cursor if key])

        try:
            return await self._db.run(read, write=False)
        except sqlite3.Error as exc:
            log.exception("job_store nfos_created() failed", extra=_LOG_ONLY)
            raise activity_store.StoreUnavailableError(
                "could not read which NFOs Harmonist has created"
            ) from exc

    async def leave_artist(self, mbid: str) -> bool:
        """Leave the artist `mbid` without an NFO (#1186): they're no longer
        offered in the Inbox. Leaving them again keeps the first date. True
        where they hadn't been left."""
        return (
            await self._bookmark_write(
                "INSERT OR IGNORE INTO artists_left (mbid, left_at) VALUES (?, ?)",
                (mbid, datetime.now(UTC).isoformat()),
                what="NFO creation",
            )
            > 0
        )

    async def take_back_left(self, mbid: str) -> bool:
        """Take back leaving the artist `mbid` without an NFO, which creating
        one does too. True where they had been left."""
        return (
            await self._bookmark_write(
                "DELETE FROM artists_left WHERE mbid = ?", (mbid,), what="NFO creation"
            )
            > 0
        )

    async def release_fetch_times(
        self, inc: str, *, mbids: set[str] | None = None
    ) -> dict[str, datetime]:
        """The scheduler needs every date. Library views only need checked releases."""
        if mbids == set():
            return {}

        async def read(conn: aiosqlite.Connection) -> dict[str, datetime]:
            query = activity_store.RELEASE_FETCH_TIMES_SELECT
            if mbids is None:
                async with conn.execute(query, (inc,)) as cursor:
                    return activity_store.fetch_times_from_rows(
                        await cursor.fetchall(), kind="release"
                    )
            times = {}
            for chunk in batched(mbids, 500):
                async with conn.execute(
                    f"{query} AND mbid IN ({','.join('?' * len(chunk))})", (inc, *chunk)
                ) as cursor:
                    times.update(
                        activity_store.fetch_times_from_rows(
                            await cursor.fetchall(), kind="release"
                        )
                    )
            return times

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

    async def cached_releases(
        self, mbids: Iterable[str], inc: str
    ) -> dict[str, activity_store.CachedRelease]:
        """Read selected cache rows under one admission, never the whole library."""
        wanted = sorted(set(mbids))
        if not wanted:
            return {}

        async def read(conn: aiosqlite.Connection) -> dict[str, activity_store.CachedRelease]:
            found: dict[str, activity_store.CachedRelease] = {}
            for start in range(0, len(wanted), 500):
                chunk = wanted[start : start + 500]
                async with conn.execute(
                    "SELECT mbid, payload, fetched_at FROM mb_release_cache "
                    f"WHERE inc = ? AND mbid IN ({', '.join('?' * len(chunk))})",
                    [inc, *chunk],
                ) as cursor:
                    rows = await cursor.fetchall()
                for mbid, *row in rows:
                    cached = activity_store.release_from_row(mbid, tuple(row))
                    if cached is not None:
                        found[mbid] = cached
            return found

        try:
            return await self._db.run(read, write=False)
        except sqlite3.Error:
            # As for a single cached answer: callers retain their missing-cache
            # presentation, never treat this as an authoritative provider reply.
            log.exception("job_store cached_releases failed", extra=_LOG_ONLY)
            return {}

    async def store_release(
        self, mbid: str, inc: str, payload: Mapping[str, Any], *, generation: int | None = None
    ) -> None:
        try:
            blob = json.dumps(payload, sort_keys=True)
        except TypeError, ValueError:
            log.exception("job_store store_release(%s) could not serialise", mbid, extra=_LOG_ONLY)
            return
        parameters = (mbid, inc, datetime.now(UTC).isoformat(), blob)

        async def write(conn: aiosqlite.Connection) -> None:
            if generation is not None and self._db.generation != generation:
                return  # A reset must not receive an older in-flight observation.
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

    async def cached_cover_arts(
        self, mbids: Iterable[str]
    ) -> dict[str, activity_store.CachedCoverArt]:
        """Selected front observations, under one bounded read admission."""
        wanted = sorted(set(mbids))
        if not wanted:
            return {}

        async def read(conn: aiosqlite.Connection) -> dict[str, activity_store.CachedCoverArt]:
            found: dict[str, activity_store.CachedCoverArt] = {}
            for start in range(0, len(wanted), 500):
                chunk = wanted[start : start + 500]
                async with conn.execute(
                    f"SELECT mbid, {activity_store.COVER_ART_COLUMNS} FROM caa_cache "
                    f"WHERE mbid IN ({', '.join('?' * len(chunk))})",
                    chunk,
                ) as cursor:
                    rows = await cursor.fetchall()
                for mbid, *row in rows:
                    if (cached := activity_store.cover_art_from_row(tuple(row))) is not None:
                        found[mbid] = cached
            return found

        try:
            return await self._db.run(read, write=False)
        except sqlite3.Error:
            # Same disposable-cache policy as a single read; never present a
            # partial set as complete or mirror diagnostics back into SQLite.
            log.exception("job_store cached_cover_arts failed", extra=_LOG_ONLY)
            return {}

    async def store_cover_art(
        self, mbid: str, answer: activity_store.CachedCoverArt, *, generation: int | None = None
    ) -> None:
        parameters = activity_store.cover_art_parameters(mbid, answer)

        async def write(conn: aiosqlite.Connection) -> None:
            if generation is not None and self._db.generation != generation:
                return
            async with conn.execute(activity_store.COVER_ART_UPSERT, parameters):
                pass

        try:
            await self._db.run(write, write=True)
        except sqlite3.Error:
            log.exception("job_store store_cover_art(%s) failed", mbid, extra=_LOG_ONLY)
