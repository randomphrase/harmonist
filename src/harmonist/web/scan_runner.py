"""Asyncio background library scanner.

Walks the music dir off the request path and keeps an in-memory snapshot of
Albums that the web routes serve instantly — so a cold scan of a large library
over a slow filesystem never blocks `GET /` or `/tasks`.

Filesystem I/O (mutagen tag reads, `stat`) is inherently blocking — there is no
true async fs walk in Python — so it runs on a single dedicated worker thread
and the loop awaits it one directory at a time. Request handlers interleave
freely between those awaits, and no read, however slow, stalls the loop.

Each directory shares `scanner`'s file resolver with synchronous scans, then
awaits contribution observations from owned SQLite storage. This module used to
inline the resolver's body, the two drifted, and the background scan quietly
stopped stamping the timestamp external-re-tag detection is built on (#230).

The runner is "engaged" once `attach_loop()` runs (from the FastAPI lifespan).
Until then — e.g. in unit tests that build a TestClient without the lifespan —
callers fall back to a synchronous `scanner.scan()`, preserving the old
request-time behaviour.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from itertools import chain
from pathlib import Path
from typing import Any, cast

from harmonist import (
    activity,
    activity_store,
    artist_nfo,
    artists,
    artwork_updates,
    audit,
    background,
    contributions,
    formats,
    gardener,
    library_index,
    library_titles,
    live_counts,
    navidrome,
    nfo_writer,
    progress,
    scanner,
)
from harmonist.async_shutdown import Shutdown
from harmonist.async_workers import Workers
from harmonist.models import Album

log = logging.getLogger(__name__)

# How often to log a progress line during a long scan (slow FS / big library).
_LOG_INTERVAL_S = 3.0
# Sentinel for "the walk generator is exhausted" (run via the executor).
_DONE = object()

# An assessment replaces these as one verdict, even when a field equals the
# value planning started from: a concurrent assessment may have changed it.
_ASSESSMENT_FIELDS = (
    "unassigned_track_count",
    "update_available",
    "update_significance",
    "update_changes",
    "update_lead",
    "update_note",
    "mb_version",
    "contribution_observation",
)


@dataclass
class ScanStatus:
    state: str = "idle"  # "idle" | "scanning" | "done"
    dirs_scanned: int = 0
    albums_found: int = 0
    # The artists the Artists page will list (#997): while walking, those the
    # Library albums found so far credit; once done, its total, which also has
    # the artists known only from NFOs, read after the walk.
    artists_found: int = 0
    started_at: datetime | None = None
    finished_at: datetime | None = None
    last_error: str | None = None
    # Monotonic count of scans that produced a DIFFERENT snapshot. The client
    # watches this to know a fresh snapshot exists and refresh the inbox —
    # robust even when a scan is so fast (mtime-cache hit) that it starts AND
    # finishes between two status polls, which the old scanning→done state edge
    # would miss.
    #
    # Different, not merely completed: since #151 the library is rescanned
    # hourly whether or not anything happened, and a counter that ticked on
    # every one of those would re-render the inbox every hour over an
    # unchanged library.
    seq: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "dirs_scanned": self.dirs_scanned,
            "albums_found": self.albums_found,
            "artists_found": self.artists_found,
            "started_at": _iso(self.started_at),
            "finished_at": _iso(self.finished_at),
            "last_error": self.last_error,
            "seq": self.seq,
        }


def _iso(dt: datetime | None) -> str | None:
    return None if dt is None else dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class _Baseline:
    scanned: list[scanner.ScannedDir]
    inventory: artist_nfo.Inventory
    reset: int
    moves: int


@dataclass(frozen=True)
class _Publication:
    albums: list[Album]
    rebuilt: list[Album]
    changed: bool
    artists_found: int
    failures: tuple[artist_nfo.Failure, ...]


class ScanRunner:
    """Owns the background scan task + the album snapshot it produces."""

    def __init__(self, music_dir: Path, *, lookup: navidrome.Lookup = navidrome.DEFAULT) -> None:
        self._music_dir = music_dir
        self._lookup = lookup
        self._cache: scanner.AlbumCache = {}
        self._albums: list[Album] = []
        self._positions: dict[tuple[str, tuple[Path, ...]], int] = {}
        self.jobs = background.Jobs()
        self.jobs.writes.on_completed = self._publish_write
        self.jobs.writes.on_completed_async = self._publish_write_async
        self._rechecks: dict[tuple[str, tuple[Path, ...]], Album] = {}
        self._recheck_lock = threading.Lock()
        self._stopping = False
        self._nfos = artist_nfo.Inventory()
        self._nfo_diagnostics = artist_nfo.Diagnostics()
        self._artist_ids: frozenset[str] = frozenset()
        # The per-DIRECTORY entries `_albums` was folded from. Retained because
        # `merge_by_identity` is one-way: a merged Album no longer knows which of
        # its parts came from which directory, so refreshing ONE album (#151)
        # would otherwise have to re-walk the whole library to rebuild the rest.
        self._scanned: list[scanner.ScannedDir] = []
        # Published containers are replaced, never edited. Workers can retain
        # references while building their replacements, then check identity
        # and swap under the lock. A reset also invalidates walks in progress.
        self._snapshot_lock = threading.Lock()
        self._reset = 0
        self._moves = 0
        self._completed_once = False
        self._scan_seq = 0  # monotonic; stamped onto status at each completion
        self._status = ScanStatus()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task[None] | None = None
        self._dirty = True  # a (re)scan is wanted
        self._changed_paths: set[Path] = set()
        # Whether the wanted scan should ADVERTISE itself. A scan somebody asked
        # for — a mutation, the watcher, startup — dims and locks the inbox while
        # it runs, so a click can't land on a snapshot being rebuilt. The
        # hourly rescan (#151) asked nobody, and locking the inbox on its own
        # schedule, possibly mid-click, is not something it has earned. So it runs
        # invisibly: same scan, no status.
        self._visible = True  # the startup scan is very much visible
        # The in-flight scan's status object, so a real trigger arriving during
        # a quiet rescan can promote it mid-flight (see `_kick`).
        self._current: ScanStatus | None = None
        # Fired once, after the FIRST scan completes — used to kick reconcile
        # backend-side so it runs without waiting for the frontend /tasks poll.
        self._on_first_complete: Callable[[], object] | None = None
        # Fired with the albums a publish rebuilt rather than kept (#758), so
        # the update flags they started without can be judged again.
        self._on_rebuilt: Callable[[list[Album]], object] | None = None
        # A SINGLE worker thread runs all the scan's blocking filesystem I/O
        # (walk/stat + tag reads) AND the album build that follows it, so the
        # event loop never blocks on syscalls. One worker keeps reads serial →
        # no parallel-I/O concurrency, and the loop awaits each hand-off, so the
        # two threads are never inside the resolver at once.
        #
        # The mtime cache is shared with synchronous scan/refresh workers.
        # Async resolution remembers a directory only after its stored evidence
        # is read, and only if another resolver has not replaced that cache entry.
        # Snapshot publication has its own guards against intervening refreshes.
        self._io: Workers | None = None
        self._shutdown = Shutdown("library scan")

    # ----- engagement (lifespan) -----

    def attach_loop(self) -> None:
        """Capture the running loop and kick the initial scan. Call from the
        lifespan startup (inside the event loop)."""
        self._loop = asyncio.get_running_loop()
        self._io = Workers(1, "harmonist-scan")
        self._kick()

    def set_on_first_complete(self, callback: Callable[[], object]) -> None:
        """Register a callback fired (on the loop thread) once the FIRST scan
        completes. Set before `attach_loop`. Used to kick reconcile so it runs
        on startup without the frontend `/tasks` poll."""
        self._on_first_complete = callback

    def set_on_rebuilt(self, callback: Callable[[list[Album]], object]) -> None:
        """Register a callback fired with the albums each publish REBUILT (#758).

        Kept albums are the snapshot's own objects, carrying whatever has been
        worked out about them since they were read; a rebuilt one is new, and
        starts without it. That is the update flag's whole problem, and this is
        the list it needs: on an hourly rescan of an unchanged library it is
        empty, so nothing is read at all.

        Not fired by the first publish, where everything is new: the startup
        warm-up that scan triggers looks at the whole library anyway. Fired from
        whichever thread published, outside the snapshot lock, so it must return
        quickly."""
        self._on_rebuilt = callback

    @property
    def music_dir(self) -> Path:
        """The library root this scans, which History names files relative to."""
        return self._music_dir

    def is_engaged(self) -> bool:
        """True once the background runner is driving scans (lifespan ran).
        When False, callers should scan synchronously themselves."""
        return self._loop is not None

    def _publish_write(self, folders: frozenset[Path]) -> None:
        if not self.has_completed():
            return  # no inventory exists yet; the initial scan will read it
        try:
            if self.refresh_album(tuple(folders), notify=True):
                return
        except Exception:
            # Publication is incidental to the completed mutation. Keep its
            # outcome, report the fault, and let the next scan recover it.
            log.exception("Could not refresh written album folders %s", folders)
        self.request_scan()

    async def _publish_write_async(self, folders: frozenset[Path]) -> None:
        if not self.has_completed():
            return
        try:
            if await self.refresh_album_async(tuple(folders), notify=True):
                return
        except Exception as error:
            # The mutation is complete; report failed publication and schedule
            # recovery while its reservation and storage are still owned.
            await activity.log_async(
                self.jobs.store.events,
                partial(
                    log.error, "Could not refresh written album folders %s", folders, exc_info=error
                ),
            )
        self.request_scan()

    # ----- reads (called from the loop and bounded file workers) -----

    def albums(self) -> list[Album]:
        """The most recent snapshot. Empty until the first scan completes.
        Album values are shared; the collection belongs to the caller."""
        return self._albums.copy()

    def current(self, album: Album) -> Album | None:
        """The latest observations of exactly the local reading a caller holds."""
        with self._snapshot_lock:
            position = self._positions.get((album.id, album.folders))
            if position is None:
                return album if not self.is_engaged() and not self._completed_once else None
            current = self._albums[position]
            return current if current.revision is album.revision else None

    def publish_observations(
        self, before: Album, after: Album, *, valid: Callable[[], bool] = lambda: True
    ) -> bool:
        """Replace one reading's derived observations, with no I/O under the lock.

        Changes to another album do not invalidate this one. Readers holding the
        previous value keep it, and the scan cache remains an observation of disk.
        """
        with self._snapshot_lock:
            position = self._positions.get((before.id, before.folders))
            if position is None:
                return not self.is_engaged() and not self._completed_once and valid()
            current = self._albums[position]
            if current.revision is not before.revision or not valid():
                return False
            changes = {
                name: getattr(after, name)
                for name in _ASSESSMENT_FIELDS
                if getattr(before, name) != getattr(after, name)
            }
            # Only a warm-up can finish the initial artwork reading. Keep
            # this separate from a tag verdict, which can race that work.
            if (
                current.artwork_local is before.artwork_local
                and after.artwork_local is not before.artwork_local
            ):
                changes["artwork_local"] = after.artwork_local
                changes["scanned_audio"] = after.scanned_audio
            updated = self._with_observations(current, changes)
            if updated != current:
                self._publish_observations_locked(position, updated)
            return True

    def publish_assessment(
        self, before: Album, after: Album, *, valid: Callable[[], bool]
    ) -> Album | None:
        """Accept only the exact value used to validate the cache and news.

        A newer assessment, contribution observation or scan in the validation
        gap makes the caller check again. `valid` reads in-memory settings only.
        No file reads, cache reads or Activity writes belong in this section.
        """
        with self._snapshot_lock:
            position = self._positions.get((before.id, before.folders))
            if position is None:
                return (
                    after
                    if not self.is_engaged() and not self._completed_once and valid()
                    else None
                )
            current = self._albums[position]
            if current is not before or not valid():
                return None
            updated = self._with_observations(
                current, {name: getattr(after, name) for name in _ASSESSMENT_FIELDS}
            )
            # Even an equal verdict advances the object identity used as the
            # publication token. Otherwise an earlier cache check could still
            # publish after this acceptance. Only visible changes advance seq.
            self._publish_observations_locked(position, updated)
            return updated

    @staticmethod
    def _with_observations(current: Album, changes: dict[str, Any]) -> Album:
        observed = changes.get("contribution_observation")
        previous = current.contribution_observation
        floor = datetime.min.replace(tzinfo=UTC)
        if (
            observed is not None
            and previous is not None
            and ((observed.checked_at or floor) < (previous.checked_at or floor))
        ):
            changes.pop("contribution_observation")
        return replace(current, **changes)

    def _publish_observations_locked(self, position: int, updated: Album) -> None:
        changed = updated != self._albums[position]
        published = self._albums.copy()
        published[position] = updated
        self._albums = published
        if changed and not progress.defer_refresh(self._advance_seq):
            self._advance_seq_locked()

    def lyrics_changed(self) -> None:
        """Refresh the Inbox and Library after a batch of new LRCLIB evidence."""
        self._advance_seq()

    def _advance_seq(self) -> None:
        with self._snapshot_lock:
            self._advance_seq_locked()

    def _advance_seq_locked(self) -> None:
        self._scan_seq += 1
        self._status.seq = self._scan_seq

    def recheck(self, album: Album) -> None:
        """Reassess current copies of changed folders from the stored release."""
        with self._snapshot_lock:
            current = [a for a in self._albums if set(a.folders).intersection(album.folders)]
        self._report_rebuilt(current)

    def queue_rechecks(self, albums: Sequence[Album]) -> None:
        with self._recheck_lock:
            self._rechecks.update({(a.id, a.folders): a for a in albums})

    def take_rechecks(self) -> list[Album]:
        with self._recheck_lock:
            pending = self._rechecks
            self._rechecks = {}
        with self._snapshot_lock:
            return [self._albums[self._positions[key]] for key in pending if key in self._positions]

    def stop(self) -> None:
        """Stop new walks; accepted writes may still publish targeted refreshes."""
        if self._stopping:
            return
        self._stopping = True
        self._dirty = False
        self._changed_paths.clear()

    async def close(self) -> None:
        self.stop()
        await self._shutdown.wait(self._close)

    async def _close(self) -> None:
        if self._task is not None:
            await asyncio.shield(self._task)
        if self._dirty and self._io is not None:
            # A drained sync/reconcile can owe publication of files it already
            # wrote. Finish that completion before disposing of the scanner.
            self._dirty = False
            await asyncio.create_task(
                self._scan_once(visible=False, finishing=True), context=contextvars.Context()
            )
        if self._io is not None:
            await self._io.close()

    def has_completed(self) -> bool:
        return self._completed_once

    def nfo_inventory(self) -> artist_nfo.Inventory:
        """Immutable local NFO evidence from the last completed scan."""
        return self._nfos

    async def nfo_inventory_async(self, io: Workers) -> artist_nfo.Inventory:
        """Read published evidence immediately; only unengaged callers scan.

        An engaged runner's initial empty inventory is authoritative too.
        Recheck engagement in the worker in case startup took ownership while
        this caller waited for a file slot.
        """
        if self.is_engaged():
            return self.nfo_inventory()
        return await io.run(
            lambda: self.nfo_inventory() if self.is_engaged() else self.scan_nfos_now()
        )

    def accept_artist_judgement[T](
        self, mbid: str, profiles: Sequence[artist_nfo.Profile], judge: Callable[[], T]
    ) -> tuple[bool, T | None]:
        """Claim news only while its local evidence is still published (#1083).

        `judge` runs on the caller's loop and must not perform I/O.
        A rejected claim may be retried from the new snapshot and stored MB
        answer. Unengaged embedders read their own files before calling here.
        """
        with self._snapshot_lock:
            if self.is_engaged() and self._nfos.by_key.get(mbid, ()) != tuple(profiles):
                return False, None
            return True, judge()

    def scan_nfos_now(self) -> artist_nfo.Inventory:
        """Unengaged request fallback shares this scanner's diagnostic scope."""
        return artist_nfo.scan(
            self._music_dir, diagnostics=self._nfo_diagnostics, lookup=self._lookup
        )

    def artist_inventory(self, identity: str | None) -> artist_nfo.Inventory | None:
        """Membership and enrichment from the same publication, with no I/O.

        Credited artists come from the albums; the inventory's own NFOs are
        artists too, whether or not an album credits them (#936)."""
        with self._snapshot_lock:
            listed = identity is not None and (
                identity in self._artist_ids
                or (identity in self._nfos.by_key and identity not in artists.SPECIAL_ARTIST_IDS)
            )
            return self._nfos if listed else None

    def scanned_fields(self, album_dir: Path) -> list[formats.ScanFields] | None:
        """The tag fields the last scan read for one directory, in file order.

        None when the scan hasn't seen it. Lets a request ask about a folder's
        files (#876) without opening them again."""
        cached = self._cache.get(album_dir)
        return cached[2].fields if cached is not None else None

    def cache_size(self) -> int:
        """Number of albums held in the mtime cache (one entry per album dir
        carrying its signature + built Album). Exposed for memory diagnostics."""
        return len(self._cache)

    def scan_now(self) -> list[Album]:
        """A synchronous, cache-backed scan for a worker thread (the sync
        runner's post-sync matching). Reuses the background scanner's mtime cache,
        so it's FAST even right after a sync — only the albums whose sidecar just
        changed re-read tags; the rest are cache hits. (A cold ``scanner.scan``
        re-reads every album's tags — ~80s on a large NAS library, twice, which
        is the post-sync hang we're killing.)

        The cache is a dict, GIL-atomic per entry, so sharing it with an in-flight
        background scan is safe — worst case a redundant re-read of one album."""
        return scanner.scan(self._music_dir, album_cache=self._cache)

    def scan_for_move(self) -> tuple[list[Album], artist_nfo.Inventory]:
        """Recheck ownership from one complete walk without publishing a
        provisional snapshot or evicting another scan's cache entries."""
        discovery = artist_nfo.Discovery(self._music_dir, lookup=self._lookup)
        entries = scanner.scan_dirs(self._music_dir, album_cache=self._cache.copy(), nfos=discovery)
        return scanner.merge_by_identity(entries), discovery.finish([e.album for e in entries])

    def refresh_now(self, *, moved: frozenset[Path] = frozenset()) -> None:
        """Synchronously publish a snapshot from a cache-warm scan,
        WITHOUT flipping status to 'scanning'. A single-album
        mutation that must show immediately pairs this with
        `request.state.skip_rescan = True`, so the album resolves in one render
        instead of via the async post-mutation rescan — whose 'scanning' status
        dims the inbox (the #11 flicker). Safe from a worker thread: the cache is
        shared safely (see `scan_now`) and the `_albums` assignment is GIL-atomic.

        Ordinarily the caller has already told live_counts of any change.
        A folder move also changes paths and sometimes album IDs, so it
        supplies both reserved trees for a full index rebuild and notification."""
        while True:
            baseline = self._baseline()
            discovery = artist_nfo.Discovery(self._music_dir, lookup=self._lookup)
            scanned = scanner.scan_dirs(self._music_dir, album_cache=self._cache, nfos=discovery)
            inventory = discovery.finish([entry.album for entry in scanned])
            published = self._publish_scan(
                scanned, baseline, inventory, notify=bool(moved), moved=moved
            )
            if published is not None:
                break
            # Only another completed folder move requires a new walk under
            # this reservation. Ordinary folder updates merge in place.
            if not moved or self._baseline().reset != baseline.reset:
                return
        if moved:
            with self._snapshot_lock:
                self._status.seq = self._scan_seq
        artist_nfo.report_failures(published.failures)
        self._report_rebuilt(published.rebuilt)
        self._completed_once = True

    def refresh_album(self, dirs: Sequence[Path], *, notify: bool = False) -> bool:
        """Re-read just these directories from disk and patch the snapshot (#151).

        The album page's guarantee, made unconditional: what you are looking at
        is what is on disk right now, whatever the watcher did or didn't see.
        That matters most exactly there, because the album page is where the
        user decides whether to re-tag — and deciding that against a stale
        reading is the failure that costs something.

        Cost is one directory listing plus a `stat` per file. On a signature hit
        that is the whole of it: `resolve_dir` returns the cached Album and reads
        no tags. `refresh_now` is NOT an alternative here — it walks the entire
        library, which is cheap after a mutation and not cheap per page view on
        a NAS, which is the case this exists for.

        Blocking I/O, so call it from a file worker,
        never the event loop. Only the directories named are re-read: an album
        gaining a WHOLE NEW directory (a second disc dropped in elsewhere) is
        beyond what one album's paths can find, and stays the hourly rescan's job.

        A directory that can no longer be read is left as it was — a network
        mount blinking must not delete albums from the snapshot. One that reads
        fine but no longer resolves (its audio is gone, its sidecar is corrupt)
        is dropped, which is what a full scan would have concluded about it too.

        With `notify`, also publish counts, indexes and the refresh sequence
        after a mutation or watcher event. Return whether every directory could
        be refreshed; a false result lets mutation callers request a full scan.
        """
        complete = True
        # A scan can publish an earlier reading while we read completed files.
        # Retry only the conflicted folders, once; continued churn reports an
        # incomplete refresh so the caller's coalesced scan can recover it.
        for _ in range(2):
            baseline = self._scanned
            contents, readable = self._refresh_inputs(dirs, baseline, notify=notify)
            complete = complete and readable
            fresh = {
                d: scanner.resolve_dir(d, c.files, c.videos, c.signature, self._cache)
                if c
                else None
                for d, c in contents.items()
            }
            retry = self._publish_refresh(fresh, baseline, notify=notify)
            if not retry:
                return complete
            dirs = sorted(retry)
        return False

    async def refresh_album_async(self, dirs: Sequence[Path], *, notify: bool = False) -> bool:
        """The scan owner's targeted refresh, with SQL outside the file worker."""
        io = self._io or self.jobs.io
        complete = True
        for _ in range(2):
            baseline = self._scanned
            contents, readable = await io.run(
                partial(self._refresh_inputs, dirs, baseline, notify=notify)
            )
            complete = complete and readable
            fresh: dict[Path, scanner.ScannedDir | None] = {}
            for d, c in contents.items():
                fresh[d] = (
                    await self.jobs.read(
                        partial(
                            scanner.resolve_dir_async,
                            d,
                            c.files,
                            c.videos,
                            c.signature,
                            self._cache,
                            io=io,
                            store=self.jobs.store,
                        )
                    )
                    if c
                    else None
                )
            retry = await io.run(partial(self._publish_refresh, fresh, baseline, notify=notify))
            if not retry:
                return complete
            dirs = sorted(retry)
        return False

    def _refresh_inputs(
        self, dirs: Sequence[Path], baseline: list[scanner.ScannedDir], *, notify: bool
    ) -> tuple[dict[Path, scanner.DirContents | None], bool]:
        known = {e.album.path for e in baseline}
        if not known:
            return {}, False
        complete = True
        fresh: dict[Path, scanner.DirContents | None] = {}
        for d in dirs:
            if d not in known:
                # Only ever REPLACES entries the last scan produced. Reading a
                # directory the snapshot has never heard of would put it in the
                # mtime cache without ever putting it in the snapshot.
                complete = False
                continue
            try:
                contents = scanner.read_dir(d)
            except OSError as e:
                # Debug, not warning: WARNING+ is mirrored into the Activity
                # feed, and this fires once per album-page view — a flaky mount
                # would fill the feed with a condition that costs the user
                # nothing, since the entry it couldn't refresh is kept and the
                # page renders. The hourly rescan is what reports a real problem.
                log.debug("could not re-read %s: %s", d, e)
                if notify:
                    log.warning("Could not refresh %s; requesting a full scan: %s", d, e)
                complete = False
                continue  # leave the existing entry alone
            fresh[d] = contents  # None: readable, but no audio left in it
        return fresh, complete

    def _publish_refresh(
        self,
        fresh: dict[Path, scanner.ScannedDir | None],
        baseline: list[scanner.ScannedDir],
        *,
        notify: bool,
    ) -> set[Path]:
        """Publish unchanged baselines; return folders that need a fresh read."""
        if not fresh:
            return set()
        previous = {e.album.path: e.album for e in baseline}
        while True:
            current = self._baseline()
            retry = set(fresh)
            entries: list[scanner.ScannedDir] = []
            for entry in current.scanned:
                if entry.album.path not in fresh or entry.album is not previous.get(
                    entry.album.path
                ):
                    entries.append(entry)
                    continue
                retry.discard(entry.album.path)
                replacement = fresh[entry.album.path]
                if replacement is not None:
                    entries.append(replacement)
            if len(retry) == len(fresh):
                return retry
            published = self._try_publish(current, entries, notify=notify)
            if published is not None:
                break
        for path, replacement in fresh.items():
            if replacement is None and path not in retry:
                self._cache.pop(path, None)
        self._report_rebuilt(published.rebuilt)
        return retry

    def refresh_nfo(self, path: Path) -> None:
        """Read again an artist NFO Harmonist has just written (#981), so the
        page a write sends the browser to already lists it under its new key.
        Without a completed walk to build on, a full scan does it instead."""
        if not self.is_engaged():
            return
        if self._completed_once and not self._nfos.walk_errors:
            # An Undo here has just said that it removed the file.
            self._refresh_nfos({path}, announce=False)
        else:
            self.request_scan()

    async def _refresh_changed(self, paths: set[Path]) -> bool:
        """Refresh known file parents; uncertain directory changes need a walk."""
        io = self._io
        assert io is not None
        remaining = await io.run(partial(self._changed_album_paths, paths))
        if remaining is None:
            return False
        if not remaining:
            return True
        complete = await self.refresh_album_async(
            sorted({p.parent for p in remaining}), notify=True
        )
        if complete and any(formats.is_supported(p) for p in remaining):
            # Reuse the new tag snapshot; do not reopen audio for NFO context.
            await io.run(partial(self._refresh_nfos, set()))
        return complete

    def _changed_album_paths(self, paths: set[Path]) -> set[Path] | None:
        paths = scanner.as_walked(self._music_dir, paths)
        # An NFO write's temporary file, or its picture's, sits in an artist's
        # folder, usually no album's, so it would read as a change of layout.
        # The NFO's or the picture's own path says everything it could.
        paths = {p for p in paths if not nfo_writer.is_temporary(p)}
        nfo_paths = {p for p in paths if p.name.lower() == "artist.nfo"}
        if any(p.is_dir() for p in paths):
            return None  # New directory layout needs the collector's full walk.
        images = {p for p in paths if p.suffix.lower() in navidrome.IMAGE_TYPES}
        known = {entry.album.path for entry in self._scanned}
        if (nfo_paths or images) and self._completed_once and not self._nfos.walk_errors:
            self._refresh_nfos(nfo_paths, images=images)
            paths = paths - nfo_paths
            # Images in known non-album directories have been accounted for by
            # the dependency index. Unseen directories still need a full walk.
            paths -= {
                p for p in images if p.parent not in known and p.parent in self._nfos.walked_dirs
            }
            if not paths:
                return set()
        dirs = {path.parent for path in paths}
        if not self._completed_once or not dirs <= known:
            return None
        if any(path.is_dir() or path in known for path in paths):
            return None
        return paths

    def _refresh_nfos(
        self, paths: set[Path], *, images: set[Path] | None = None, announce: bool = True
    ) -> None:
        """Read `paths` again, or the pictures `images` alone, and list them.

        Overtaken by another publication, such as another pass's NFO, this adds
        its own to the newer list (#1389): giving up would leave a file listed
        nowhere until a scan that nothing is written during."""
        reset = self._baseline().reset
        while True:
            current = self._baseline()
            if current.reset != reset:
                return  # What emptied the lists asked for the scan that fills them.
            baseline = current.inventory
            if (
                images is not None
                and not paths
                and not baseline.errors
                and not any(p.image_error and not p.image_candidates for p in baseline.profiles)
            ):
                inventory = baseline.refresh_images(self._music_dir, images)
                if inventory is baseline:
                    return
            else:
                inventory = self._read_nfos(baseline, paths, current.scanned, images=images)
            with self._snapshot_lock:
                if self._nfos is not baseline or self._scanned is not current.scanned:
                    continue
                if inventory != baseline:
                    self._nfos = inventory
                    if not progress.defer_refresh(self._advance_seq):
                        self._advance_seq_locked()
                failures = self._nfo_diagnostics.changes(inventory)
                albums = self._albums
            break
        artist_nfo.report_failures(failures)
        if announce:
            gardener.record_without_nfo(
                gardener.Scanned(albums, baseline),
                gardener.Scanned(albums, inventory),
                self._music_dir,
            )

    def _read_nfos(
        self,
        known: artist_nfo.Inventory,
        paths: Iterable[Path],
        entries: list[scanner.ScannedDir],
        *,
        images: set[Path] | None = None,
    ) -> artist_nfo.Inventory:
        """`known` with `paths` in it too, each file as it is now. What its walk
        found and couldn't read still stands, since only a walk can tell."""
        paths = set(paths)
        changed = {
            p.relative_to(self._music_dir)
            for p in images or ()
            if p.is_relative_to(self._music_dir)
        }
        # A local write or Undo may also replace the picture beside the NFO.
        if images is None:
            for path in paths:
                if path.is_relative_to(self._music_dir):
                    changed.update(
                        path.parent.relative_to(self._music_dir) / ("artist" + ext)
                        for ext in navidrome.IMAGE_TYPES
                    )
        return artist_nfo.Discovery(
            self._music_dir,
            [*known.paths, *paths],
            walk_errors=list(known.walk_errors),
            album_dirs=set(known.album_dirs),
            walked_dirs=set(known.walked_dirs),
            failures=[f for f in known.failures if f.operation == "walk"],
            known_pictures=known.pictures,
            picture_paths=changed,
        ).finish([entry.album for entry in entries])

    def _report_rebuilt(self, albums: list[Album]) -> None:
        # Before the first completion every album is new, and the warm-up covers it.
        if not albums or not self._completed_once or self._on_rebuilt is None:
            return
        try:
            self._on_rebuilt(albums)
        except Exception:
            # Bookkeeping after a publish that has already happened, so it must
            # not fail the scan or the mutation that published. Loud, though:
            # the visible symptom is only a Library filter missing albums.
            log.exception("on-rebuilt callback failed")

    def _baseline(self) -> _Baseline:
        with self._snapshot_lock:
            return _Baseline(self._scanned, self._nfos, self._reset, self._moves)

    def _publish_scan(
        self,
        scanned: list[scanner.ScannedDir],
        baseline: _Baseline,
        inventory: artist_nfo.Inventory,
        *,
        notify: bool,
        moved: frozenset[Path] = frozenset(),
    ) -> _Publication | None:
        """Fold in newer folder and NFO readings, including any that arrived
        during preparation. A reset already requested a replacement walk."""
        while True:
            current = self._baseline()
            if current.reset != baseline.reset:
                return None
            if current.moves != baseline.moves:
                # The completed move published a whole new tree. A walk
                # across the rename can have old album and artist paths,
                # even if its album entries can be reconciled by identity.
                if not moved:
                    self.request_scan()
                return None
            entries = scanned
            if current.scanned is not baseline.scanned:
                original = {e.album.path: e for e in baseline.scanned}
                latest = {e.album.path: e for e in current.scanned}
                collected = {e.album.path: e for e in scanned}

                # A watcher can finish reading the old paths while this
                # move publishes the new ones. Only the reserved walk knows
                # which paths still exist inside the two trees (#1437).
                def reserved(path: Path) -> bool:
                    return any(path.is_relative_to(folder) for folder in moved)

                for path in original.keys() - latest.keys():
                    if not reserved(path):
                        collected.pop(path, None)
                for path, entry in latest.items():
                    if entry is not original.get(path) and not reserved(path):
                        collected[path] = entry
                entries = list(collected.values())
            if current.inventory is not baseline.inventory:
                # Written during the walk, or since. Neither list has every file:
                # the walk had passed some by, and has found others (#1389).
                pictures = current.inventory.pictures
                inventory = self._read_nfos(
                    inventory,
                    current.inventory.paths,
                    entries,
                    images={
                        self._music_dir / p
                        for p in pictures.files.keys() | inventory.pictures.files.keys()
                    },
                )
                baseline = replace(baseline, inventory=current.inventory)
            published = self._try_publish(
                current, entries, inventory=inventory, notify=notify, moved=bool(moved)
            )
            if published is not None:
                if notify:
                    scanner.prune_cache(self._cache, {e.album.path for e in entries})
                return published

    def _try_publish(
        self,
        baseline: _Baseline,
        scanned: list[scanner.ScannedDir],
        *,
        notify: bool,
        inventory: artist_nfo.Inventory | None = None,
        moved: bool = False,
    ) -> _Publication | None:
        """Prepare on the calling worker. Only a competing directory publication
        or NFO refresh requires the caller to reconcile the collected inputs again.

        Assessments replace the albums list without changing folders, identities,
        artist credits, title membership, counts or sidecars. If one lands during
        preparation, only the choice of retained values and observations is stale.
        """
        with self._snapshot_lock:
            if self._scanned is not baseline.scanned:
                return None
            previous = self._albums
            old_positions = self._positions

        merged = scanner.merge_by_identity(scanned)
        results, rebuilt = self._keep_unchanged(
            scanned, merged, baseline.scanned, old_positions, previous
        )
        positions = {(a.id, a.folders): i for i, a in enumerate(results)}
        credited = artists.library_ids(results)
        nfos_changed = inventory is not None and inventory != baseline.inventory
        artist_count = (
            len(credited | artists.nfo_keys(inventory)) if inventory is not None else len(credited)
        )
        counts = live_counts.prepare(results) if notify else None
        index = library_index.prepare(results) if notify else None
        titles = library_titles.prepare(results)

        while True:
            self._carry_observations(previous, results)
            changed = nfos_changed or results != previous
            with self._snapshot_lock:
                if self._scanned is not baseline.scanned or (
                    inventory is not None and self._nfos is not baseline.inventory
                ):
                    return None
                # As in publish_assessment's settings check, take the snapshot
                # lock before the title lock. Callbacks run outside both.
                latest = self._albums
                old_titles = library_titles.publish(titles) if latest is previous else None
                if old_titles is not None:
                    failures: tuple[artist_nfo.Failure, ...] = ()
                    if inventory is not None:
                        failures = self._nfo_diagnostics.changes(inventory)
                        self._nfos = inventory
                    self._scanned = scanned
                    if moved:
                        self._moves += 1
                    self._albums = results
                    self._positions = positions
                    # Keep retired tables alive until after unlocking. Dropping
                    # their last references can take a library-wide pass too.
                    _old_artists, self._artist_ids = self._artist_ids, credited
                    if counts is not None and index is not None:
                        live_counts.publish(counts)
                        _old_index = library_index.publish(index)
                    if nfos_changed or (notify and changed):
                        self._scan_seq += 1
                        # Background walks advertise completion after discovery.
                        if inventory is None or not notify:
                            self._status.seq = self._scan_seq
                    break
            if latest is previous:
                titles = titles.refreshed()
            else:
                previous = latest
                results, rebuilt = self._keep_unchanged(
                    scanned, merged, baseline.scanned, old_positions, previous
                )
        titles.report_changes(old_titles)
        if self._completed_once and rebuilt:
            # Compare only accepted snapshots, including targeted refreshes.
            def before(album: Album) -> Album | None:
                index = old_positions.get((album.id, album.folders))
                return previous[index] if index is not None else None

            gardener.record_lyrics_changes(rebuilt, before)
        if self._completed_once:
            # Losing an album can make room for an NFO too, so whether any was
            # rebuilt has no say here.
            gardener.record_without_nfo(
                gardener.Scanned(previous, baseline.inventory),
                gardener.Scanned(
                    results, inventory if inventory is not None else baseline.inventory
                ),
                self._music_dir,
            )
        return _Publication(results, rebuilt, changed, artist_count, failures)

    @staticmethod
    def _carry_observations(published: list[Album], results: list[Album]) -> None:
        # Multi-folder albums are rebuilt from cached parts, whose observations
        # can predate a check on the combined album. Carry the freshest RELEASE
        # evidence; provenance and conclusions still belong to each local copy.
        observations: dict[str, contributions.Observation] = {}
        floor = datetime.min.replace(tzinfo=UTC)
        for album in chain(published, results):
            observed = album.contribution_observation
            if observed is None:
                continue
            previous = observations.get(observed.mbid)
            if previous is None or (observed.checked_at or floor) > (previous.checked_at or floor):
                observations[observed.mbid] = observed
        for position, album in enumerate(results):
            mbid = album.sidecar.mb_release_id if album.sidecar else None
            observed = observations.get(mbid) if mbid else None
            if observed != album.contribution_observation:
                results[position] = replace(album, contribution_observation=observed)

    @staticmethod
    def _keep_unchanged(
        scanned: list[scanner.ScannedDir],
        merged: list[Album],
        baseline: list[scanner.ScannedDir],
        positions: dict[tuple[str, tuple[Path, ...]], int],
        published: list[Album],
    ) -> tuple[list[Album], list[Album]]:
        """Swap back in every album the snapshot already holds unchanged; return
        the albums to publish and the ones that are new (#758).

        A single-folder album the cache served is already the snapshot's own
        object. An album assembled from folders is not — `merge_by_identity`
        builds two discs into one album, and two copies into albums with ids of
        their own, afresh every time — so whatever was worked out about it
        since it was read, its update flag above all, was lost on every rescan.
        When every folder came from the cache and the album still has the same
        id and folders, it IS the album already published: same files, same
        parts, same answer. Keeping that object is what a single-folder album
        gets for free, and a judgement still running on it lands where the
        Library reads it.

        The retained directory lists keep both sets of parts alive throughout
        the identity comparison."""
        kept_parts = {id(e.album) for e in baseline}
        parts = {e.album.path: e.album for e in scanned}
        results: list[Album] = []
        rebuilt: list[Album] = []
        for album in merged:
            position = positions.get((album.id, album.folders))
            before = published[position] if position is not None else None
            if before is album:
                results.append(album)
            elif before is not None and all(
                d in parts and id(parts[d]) in kept_parts for d in album.folders
            ):
                results.append(before)
            else:
                if before is not None:
                    album = artwork_updates.carry_local(before, album)
                results.append(album)
                rebuilt.append(album)
        return results, rebuilt

    def status(self) -> dict[str, Any]:
        return self._status.to_dict()

    @property
    def seq(self) -> int:
        """The completed-scan counter `status()` reports."""
        return self._status.seq

    # ----- triggers -----

    def request_scan(self) -> None:
        """Mark the library dirty and ensure a scan runs. Thread-safe — safe to
        call from the loop or a file worker. No-op until engaged, and again after the app
        shuts down — a file worker finishing a pass during
        teardown must not die with 'Event loop is closed' (issue #52)."""
        self._kick_threadsafe(self._kick)

    def request_refresh(self, paths: set[Path]) -> None:
        """Coalesce settled file events on the scan worker, off the event loop."""
        changed = paths.copy()

        def kick() -> None:
            self._changed_paths.update(changed)
            self._start()

        self._kick_threadsafe(kick)

    def request_quiet_rescan(self) -> None:
        """Like `request_scan`, but for a rescan NOBODY asked for — the hourly
        one (#151).

        Identical work, deliberately without the status: the inbox busy-lock
        exists so a click can't land on a snapshot being rebuilt by something
        the user set in motion, and applying it hourly on a timer would dim and
        freeze the inbox under someone's cursor for no reason they could see.
        A backstop for a watcher that isn't working should be invisible when the
        watcher is.

        A real trigger arriving mid-rescan promotes the scan in flight, so the
        lock appears exactly when there IS something to protect. Thread-safe;
        no-op until engaged."""
        self._kick_threadsafe(self._kick_quiet)

    def reset_and_rescan(self) -> None:
        """Drop the current snapshot, then kick a fresh scan. Used after a nuke
        (erase-sidecars): the old snapshot is now stale, so clear it so the inbox
        shows the 'Scanning…' screen straight away instead of lingering on the
        now-wrong cards until the rescan lands. Thread-safe; no-op until engaged.

        (The rescan itself is cheap now — erasing sidecars leaves the audio
        unchanged, so the cache reuses the tag fields and only re-reads the absent
        sidecars.)"""
        self._kick_threadsafe(self.reset_on_loop)

    def _kick_threadsafe(self, kick: Callable[[], None]) -> None:
        # No-op when not yet engaged OR the loop has since closed (app shutdown).
        # The is_closed() check races with close(), so the call itself can still
        # raise — swallow that too; a scan requested during teardown is moot.
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(kick)
        except RuntimeError:
            pass

    def reset_on_loop(self) -> None:
        """Retire an engaged runner's snapshot before reopening background work."""
        if not self.is_engaged():
            return
        # On the loop thread: clear the snapshot before the scan task starts so a
        # /tasks render in between sees an empty inbox + (imminent) scanning.
        # The retained per-directory entries go with it — leaving them would let
        # a per-album refresh in the gap republish the snapshot just cleared.
        with self._snapshot_lock:
            self._reset += 1
            self._scanned = []
            self._albums = []
            self._positions = {}
            self._nfos = artist_nfo.Inventory()
            self._artist_ids = frozenset()
        self._kick()

    def _kick(self) -> None:
        # Always runs in the event loop thread.
        self._dirty = True
        self._visible = True
        # A real trigger during a quiet rescan promotes the scan in flight,
        # rather than leaving it invisible until the next pass: from here on
        # there IS something the inbox lock is protecting.
        if self._current is not None and self._status is not self._current:
            self._current.state = "scanning"
            self._status = self._current
        self._start()

    def _kick_quiet(self) -> None:
        # A quiet rescan: wanted, but it must not claim the status if nothing else has.
        self._dirty = True
        self._start()

    def _start(self) -> None:
        if self._stopping:
            return
        if self._task is None or self._task.done():
            assert self._loop is not None
            # A scan is an independent job, even when a request scheduled the
            # kick. Do not inherit that request's action id: discovery scopes
            # must mint their own ids, including on subsequent coalesced passes.
            self._task = self._loop.create_task(self._run(), context=contextvars.Context())

    # ----- the scan itself -----

    async def _run(self) -> None:
        io = self._io
        assert io is not None
        # Coalesce: if more changes land while scanning, scan again after.
        while not self._stopping and (self._dirty or self._changed_paths):
            full_scan = self._dirty
            paths = self._changed_paths
            self._changed_paths = set()
            self._dirty = False
            # Claim the visibility this pass was asked for, so a trigger landing
            # DURING it makes the next pass visible rather than being lost.
            visible = self._visible
            self._visible = False
            try:
                if full_scan:
                    await self._scan_once(visible=visible)
                else:
                    refreshed = await self._refresh_changed(paths)
                    if not refreshed:
                        self._kick()
            except background.Stopped:
                return  # Application shutdown cancelled obsolete scan preparation.
            except Exception as e:  # never let the task die silently
                await activity.log_async(
                    self.jobs.store.events, partial(log.error, "library scan failed", exc_info=e)
                )
                self._status.state = "idle"
                self._status.last_error = str(e)
                if not full_scan:
                    self._kick()
            finally:
                self._current = None

    async def _scan_once(self, *, visible: bool, finishing: bool = False) -> None:
        io = self._io
        assert io is not None  # set in attach_loop before any scan

        started = time.monotonic()
        baseline = self._baseline()
        log.info("Library %s started: %s", "scan" if visible else "rescan", self._music_dir)
        # Carry the last completed seq while scanning; bump it only on completion
        # so the client refreshes when a NEW snapshot is actually ready.
        status = ScanStatus(state="scanning", started_at=datetime.now(UTC), seq=self._scan_seq)
        # An invisible rescan still builds a status — the progress counters below
        # are written unconditionally — it just never publishes it. `_current`
        # is how `_kick` reaches in and promotes this scan if a real trigger
        # arrives while it runs.
        self._current = status
        if visible:
            self._status = status
        # One entry per DIRECTORY. Identity grouping (#197) happens once at the
        # end, over data already read — the walk and the cache stay per-directory
        # so that costs no extra I/O, and progress still counts directories,
        # which is what the user watches move.
        scanned: list[scanner.ScannedDir] = []
        credited: set[str] = set()
        last_log = started

        # The walk generator does blocking scandir/stat; it is advanced ONLY on
        # the worker thread (one step at a time, awaited), never concurrently.
        discovery = artist_nfo.Discovery(self._music_dir, lookup=self._lookup)
        walk = scanner.iter_album_dirs(self._music_dir, nfos=discovery)
        while True:
            if self._stopping and not finishing:
                return
            # Blocking walk+stat for the next album → worker; loop stays free.
            item = await io.run(partial(next, walk, _DONE))
            if item is _DONE:
                break
            album_dir, files, videos, signature = cast(
                "tuple[Path, list[Path], list[Path], scanner.AlbumSignature]", item
            )
            status.dirs_scanned += 1
            # Share file preparation with synchronous scans (#230), then await
            # SQLite without occupying the file worker. An owed final scan is
            # completion: new-work admission has stopped, storage is still alive.
            resolve = partial(
                scanner.resolve_dir_async,
                album_dir,
                files,
                videos,
                signature,
                self._cache,
                io=io,
                store=self.jobs.store,
                startup=not self._completed_once and not finishing,
            )
            entry = await resolve() if finishing else await self.jobs.read(resolve)
            if entry is not None:
                scanned.append(entry)
                status.albums_found = len(scanned)
                credited |= artists.library_ids([entry.album])
                status.artists_found = len(credited)

            now = time.monotonic()
            if now - last_log >= _LOG_INTERVAL_S:
                log.info(
                    "Library scan in progress: %d dirs, %d albums (%.0fs)",
                    status.dirs_scanned,
                    status.albums_found,
                    now - started,
                )
                last_log = now

        def finish_scan() -> _Publication | None:
            inventory = discovery.finish([entry.album for entry in scanned])
            return self._publish_scan(scanned, baseline, inventory, notify=True)

        published = await io.run(finish_scan)
        if published is None:
            return  # A reset or folder move superseded this walk.
        results, changed = published.albums, published.changed
        await activity.log_async(
            self.jobs.store.events, partial(artist_nfo.report_failures, published.failures)
        )

        def notify_rebuilt() -> None:
            # Callbacks may do file work. Keep their explicit worker boundary,
            # with a completion bridge for any records they produce.
            with background.using(self.jobs):
                self._report_rebuilt(published.rebuilt)

        await io.run(notify_rebuilt)
        await self._announce_discoveries(results)
        status.albums_found = len(results)
        status.artists_found = published.artists_found
        first = not self._completed_once
        self._completed_once = True
        # Only a scan that produced a DIFFERENT snapshot advances the counter the
        # client refreshes off. An hourly rescan over an unchanged library must
        # leave the inbox alone entirely — it has nothing to say.
        status.seq = self._scan_seq
        status.state = "done"
        status.finished_at = datetime.now(UTC)
        if self._status is not status and changed:
            # An invisible rescan, never promoted: its status was never published,
            # and must not be now — but the client still has to learn a new
            # snapshot exists, or what the rescan found would sit unread until
            # something else happened to trigger a scan.
            self._status.seq = self._scan_seq
        log.info(
            "Library %s complete: %d albums across %d dirs in %.1fs%s",
            "scan" if visible else "rescan",
            len(results),
            status.dirs_scanned,
            time.monotonic() - started,
            "" if changed else " (no change)",
        )
        # Kick reconcile once the first snapshot is ready (backend-side, so it
        # runs even with no browser open). Only on the first scan — later scans
        # are covered by the /tasks kick, and re-firing here would churn.
        # Keyed on the FIRST completion rather than on the seq counter, which no
        # longer moves for a scan that found nothing: on an empty library that
        # would leave reconcile never kicked at all.
        if first and self._on_first_complete is not None:
            try:
                self._on_first_complete()
            except Exception as error:
                await activity.log_async(
                    self.jobs.store.events,
                    partial(log.error, "on-first-scan-complete callback failed", exc_info=error),
                )

    async def _announce_discoveries(self, albums: list[Album]) -> None:
        """Record albums Harmonist has never touched before (#107).

        ONE activity entry per scan, with an audit row per album inside its action
        scope. That gives both readings from one write: the feed says "started
        tracking 12", and each row's `album_id` puts it on that album's own
        history page — answering "where did this album even come from?", which for
        an ADOPTED album nothing else could.

        One entry per scan rather than per album is also what keeps the volume
        honest: dropping a large collection in adds a line to the feed, not
        thousands.

        The audit rows ARE the ledger — an album has been met iff a row says so —
        which is only possible because a sidecar-less album's id now derives from
        its path (#114) and so survives a restart.

        The wording deliberately claims nothing about WHEN an album arrived. A
        sidecar-less album might have turned up ten minutes ago or ten years ago,
        and Harmonist cannot tell which — all it knows is when it started keeping
        records for it (#116).

        Bookkeeping about a scan, so it must never fail one — hence the broad
        catch. Loud, though: silence here would mean albums quietly never getting
        the record, which is the bug this fixes.
        """
        try:
            # A sidecar means Harmonist has written to this album before, so it
            # already HAS history and needs no start marker. Recording one anyway
            # put an `album.discovered` row above an album's own download and
            # tagging rows, dated a day later — true, useless, and misleading
            # (#116). This leaves the record doing only the job it exists for:
            # the adopted album nothing else can account for.
            candidates = [a for a in albums if a.sidecar is None]
            known = await self.jobs.store.already_discovered([a.id for a in candidates])
            fresh = [a for a in candidates if a.id not in known]
            if not fresh:
                return
            with activity_store.action():
                if len(fresh) == 1:
                    # One album: name it in the album column, as every other
                    # line about one album does, rather than counting it (#672).
                    await activity.record_async(
                        self.jobs.store.events,
                        "Started tracking",
                        album_id=fresh[0].id,
                        album_label=fresh[0].label,
                    )
                else:
                    await activity.record_async(
                        self.jobs.store.events, f"Started tracking {len(fresh)} albums"
                    )
                for a in fresh:
                    # `album` (the path) rather than only the id, so the row still
                    # names which album it was about if that album is later moved
                    # and re-identified.
                    await audit.record_async(
                        self.jobs.store.events,
                        activity_store.DISCOVERY_EVENT,
                        album_id=a.id,
                        album=a.path,
                        state=a.state,
                        tracks=a.track_count,
                    )
        except Exception as error:
            await activity.log_async(
                self.jobs.store.events,
                partial(log.error, "could not record newly-discovered albums", exc_info=error),
            )
