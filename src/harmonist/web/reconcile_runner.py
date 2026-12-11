"""Background runner for per-album reconciliation.

Mirror of `SyncRunner`'s shape: single-flight, thread-based, status pollable.
When the scanner sees Orphan albums, `/tasks` kicks this runner (subject to a
small debounce so back-to-back polls don't spawn redundant work).

The runner iterates orphans, calls `reconcile.reconcile_album()` for each,
rate-limits MB queries at ~1/sec to stay within MusicBrainz's published
limits.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from harmonist import activity, activity_store, album_writes, background, live_counts, sidecar

if TYPE_CHECKING:
    from harmonist.models import Album

log = logging.getLogger(__name__)


# Seconds between MB lookups during reconciliation. MusicBrainz documents a
# 1 req/sec limit; we err on the safe side.
MB_RATE_LIMIT_SECONDS = 1.0

# Seconds we must wait after a run completes before kicking another. Prevents
# /tasks polls (every 1.5s during sync) from spinning up redundant runs when
# all the orphans are already non-reconcilable (no MBID atom).
RERUN_DEBOUNCE_SECONDS = 5.0


@dataclass
class ReconcileStatus:
    state: str = "idle"  # "idle" | "running"
    started_at: datetime | None = None
    finished_at: datetime | None = None
    current_item: str = ""
    completed: int = 0
    total: int = 0
    last_error: str | None = None
    # Live inbox/library counts DURING a pass: the already-sidecar'd base
    # (captured at start, excluding the orphans being reconciled) plus the
    # running outcome tallies. An un-reconciled orphan isn't in any count yet;
    # reconcile is what files it into one. Lets the UI show the counts move
    # without a mid-pass rescan. Only meaningful while state == "running".
    inbox: int = 0
    library: int = 0
    new: int = 0
    needs_sync: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "started_at": _iso(self.started_at),
            "finished_at": _iso(self.finished_at),
            "current_item": self.current_item,
            "completed": self.completed,
            "total": self.total,
            "last_error": self.last_error,
            "inbox": self.inbox,
            "library": self.library,
            "new": self.new,
            "needs_sync": self.needs_sync,
        }


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class ReconcileRunner:
    """Owns a single background reconciliation job at a time."""

    def __init__(
        self, runner_fn: Callable[..., Awaitable[None]], *, jobs: background.Jobs | None = None
    ):
        """`runner_fn(status_updater)` is the callable that iterates orphans
        and reconciles them. The runner injects a status updater so the
        function can report progress (current_item, completed counters).
        """
        self._runner_fn = runner_fn
        self._lock = threading.Lock()
        self.jobs = jobs if jobs is not None else background.Jobs(workers=1)
        self._status = ReconcileStatus()

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._status.state == "running" or self.jobs.running("reconcile")

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self._status.to_dict()

    def can_start(self) -> bool:
        """True if not already running AND last completion is far enough
        in the past that we haven't just finished a redundant pass."""
        with self._lock:
            if self._status.state == "running":
                return False
            if self._status.finished_at is None:
                return True
            since = datetime.now(UTC) - self._status.finished_at
            return since.total_seconds() >= RERUN_DEBOUNCE_SECONDS

    def start(self) -> bool:
        """Spawn the reconciliation thread. Returns True if started, False if
        the runner is already running or still inside the debounce window.
        """
        with self._lock:
            if not self._can_start_locked():
                return False
            self._status = ReconcileStatus(
                state="running",
                started_at=datetime.now(UTC),
            )
        if not self.jobs.start_async("reconcile", self._run):
            with self._lock:
                self._status.state = "idle"
            return False
        return True

    def _can_start_locked(self) -> bool:
        if self._status.state == "running":
            return False
        if self._status.finished_at is None:
            return True
        since = datetime.now(UTC) - self._status.finished_at
        return since.total_seconds() >= RERUN_DEBOUNCE_SECONDS

    async def _run(self) -> None:
        error: str | None = None
        try:
            if background.stopping():
                return
            await self._runner_fn(self._update_status)
        except background.Stopped:
            return
        except Exception as e:
            await activity.log_async(
                self.jobs.store.events, partial(log.error, "reconcile run failed", exc_info=e)
            )
            error = str(e)
        finally:
            with self._lock:
                self._status.state = "idle"
                self._status.finished_at = datetime.now(UTC)
                self._status.current_item = ""
                self._status.last_error = error

    def _update_status(
        self,
        *,
        current_item: str = "",
        completed: int | None = None,
        total: int | None = None,
        inbox: int | None = None,
        library: int | None = None,
        new: int | None = None,
        needs_sync: int | None = None,
    ) -> None:
        """Callback handed to the runner_fn so it can report progress."""
        with self._lock:
            if current_item is not None:
                self._status.current_item = current_item
            if completed is not None:
                self._status.completed = completed
            if total is not None:
                self._status.total = total
            if inbox is not None:
                self._status.inbox = inbox
            if library is not None:
                self._status.library = library
            if new is not None:
                self._status.new = new
            if needs_sync is not None:
                self._status.needs_sync = needs_sync


def reconcile_pending_orphans(
    music_dir: Path,
    *,
    fetch_urls: Callable[[str], list[str]],
    fetch_video_media: Callable[[str], tuple[int, ...]] | None = None,
    recover_url: Callable[[Path], str | None] | None = None,
    status_updater: Callable[..., None] | None = None,
    rate_limit_seconds: float = MB_RATE_LIMIT_SECONDS,
    exempt_paths: set[Path] | None = None,
    albums: list[Album] | None = None,
) -> dict[str, int]:
    """Reconcile every NEW album with an MBID atom.

    `albums` is the already-scanned library snapshot (from the background
    scanner). When given, we reuse it instead of re-walking `music_dir` — the
    scanner just finished, so a second full scan is pure wasted minutes (and a
    second copy of the snapshot in memory). Only falls back to scanning when no
    snapshot is supplied (e.g. direct callers / tests).

    Albums whose path is in `exempt_paths` are skipped. This is the
    mechanism that respects user intent after a Forget — without it, the
    auto-reconciliation would immediately re-create the sidecar the user
    just deleted. Exemption is in-memory only; server restart clears it.

    Yielded progress goes through status_updater. Returns final stats.
    """
    from harmonist import reconcile, scanner, url_recovery
    from harmonist.models import AlbumState

    recover = recover_url or url_recovery.recover_store_url
    terminal = {AlbumState.COMPLETE, AlbumState.INCOMPLETE}

    exempt = exempt_paths or set()
    if albums is None:
        # No snapshot handed in — walk the library ourselves. This can take a
        # while on a large tree, so announce it (the feed would be silent).
        # Phrased as progress, not a start: the "Reconcile started — N to check"
        # line below is the start, and two "started" entries read as a bug.
        activity.info("Reconcile: scanning the library…")
        albums = scanner.scan(music_dir)
    # NEW: derive a sidecar. TAGGING: the sidecar's MBID disagrees with the file
    # tags (an external Picard re-tag) — adopt the files. Both are reconcile's job.
    pending = [
        a
        for a in albums
        if a.state in (AlbumState.NEW, AlbumState.TAGGING) and a.path not in exempt
    ]
    total = len(pending)

    # Base counts at start, EXCLUDING the orphans we're about to reconcile — an
    # un-reconciled orphan isn't in any count yet. The live counts below are
    # base + the running outcome tallies, so the UI shows the inbox/library
    # numbers move as reconcile files each orphan (no mid-pass rescan needed).
    pending_paths = {a.path for a in pending}
    base_library = sum(1 for a in albums if a.state in terminal)
    base_needs_sync = sum(1 for a in albums if a.state == AlbumState.NEEDS_SYNC)
    base_new = sum(1 for a in albums if a.state == AlbumState.NEW and a.path not in pending_paths)
    base_inbox = sum(1 for a in albums if a.state not in terminal and a.path not in pending_paths)

    completed = 0
    reconciled_bandcamp = 0
    reconciled_manual = 0
    recovered_url = 0  # store URL recovered but no MBID yet → NEEDS_MBID
    adopted = 0  # TAGGING album whose sidecar adopted an external file re-tag
    skipped = 0
    errors = 0

    def _report() -> None:
        if status_updater:
            stuck = skipped + errors
            status_updater(
                completed=completed,
                library=base_library + reconciled_manual,
                needs_sync=base_needs_sync + reconciled_bandcamp,
                new=base_new + stuck,
                # NEEDS_MBID (recovered URL) is inbox but not new/needs_sync/library.
                inbox=base_inbox + reconciled_bandcamp + recovered_url + stuck,
            )

    if status_updater:
        status_updater(total=total)
    _report()  # publish the base (all-zero deltas) before the first album

    # Video-only media (#206), before the early return: the albums this applies
    # to are terminal Library albums missing a whole disc, not orphans.
    video_checked = (
        _record_video_media(albums, exempt, fetch_video_media)
        if fetch_video_media is not None
        else 0
    )

    # Re-tags done outside Harmonist (#220), before the early return: these are
    # terminal Library albums, not orphans.
    adopted_external = _adopt_external_retags(albums, exempt)

    if not total:
        # Nothing to do. Reconcile runs on startup and after every sync, so
        # announcing a no-op made it the feed's most frequent content — three
        # lines to report that nothing happened (#101). Still logged, so it
        # stays greppable when someone asks "did reconcile run?".
        log.info("Reconcile: nothing to reconcile (no new albums on disk)")
        return {
            "total": 0,
            "reconciled_bandcamp": 0,
            "reconciled_manual": 0,
            "recovered_url": 0,
            "adopted": 0,
            "video_checked": video_checked,
            "adopted_external": adopted_external,
            "skipped": 0,
            "errors": 0,
        }
    activity.record(f"Reconcile started — {total} album(s) to check")

    for album in background.items(pending):
        reservation = background.reserve(album)
        if reservation is None:
            continue
        # One action scope per ALBUM (#84): reconcile writes a sidecar and an
        # activity entry for each, so each is separately revertible. A run-wide
        # scope would lump every album's audit records under a single id.
        with reservation.executing(), activity_store.action():
            label = f"{album.artist} / {album.title}"
            # The feed's album column: same "Artist — Title" shape the rest of the
            # log uses (the status bar keeps `label`'s " / " form).
            feed_label = f"{album.artist} — {album.title}".strip(" —")
            if status_updater:
                status_updater(current_item=label)
            try:
                sc = reconcile.reconcile_album(
                    album.path, fetch_urls=fetch_urls, recover_url=recover
                )
            except Exception:
                # Per-album boundary: one failure must not stop the rest of the
                # adoption pass, but it must remain visible as a failed lookup.
                log.exception("Reconcile failed for %s", label)
                errors += 1
                _report()
                continue
            # Record the resulting transition in the Activity feed (and server log).
            # Reconcile writes a sidecar; the scanner derives the state, but we know
            # the outcome here from the sidecar shape:
            #   MBID + store_url  → Needs Linking   (tagged Bandcamp album)
            #   MBID, no store_url→ Library      (tagged, non-Bandcamp)
            #   store_url, no MBID→ Needs MBID   (recovered URL on an untagged album)
            #   None              → stays New    (nothing to reconcile)
            if sc is None:
                skipped += 1
                # Nothing to do (no MBID, no recoverable URL). Kept out of the feed —
                # it floods on a large untagged library; the status bar shows each
                # album as it's checked, and the closing summary reports the count.
                log.debug("%s: nothing to reconcile (no MBID or Bandcamp URL)", label)
            elif album.state == AlbumState.TAGGING:
                # The sidecar adopted the file tags (external Picard re-tag). The new
                # state (Library / Needs Linking) settles on the post-reconcile rescan.
                adopted += 1
                # Id read back from disk AFTER reconcile_album wrote the sidecar —
                # it just moved the album's identity, so a pre-write id is dead (#65).
                activity.warning(
                    f"Adopted external re-tag — sidecar now {sc.mb_release_id}",
                    album_id=sidecar.album_id_for(album.path),
                    album_label=feed_label,
                )
            elif sc.mb_release_id and sc.store_url:
                reconciled_bandcamp += 1
                live_counts.move(AlbumState.NEW, AlbumState.NEEDS_SYNC)
                activity.record(
                    "New → Needs Linking (reconciled from tags)",
                    album_id=sidecar.album_id_for(album.path),
                    album_label=feed_label,
                )
            elif sc.mb_release_id:
                reconciled_manual += 1
                # → Library; COMPLETE is the proxy bucket (the scan reset splits
                # COMPLETE/INCOMPLETE exactly — only the library *total* matters here).
                live_counts.move(AlbumState.NEW, AlbumState.COMPLETE)
                activity.record(
                    "New → Library (reconciled from tags)",
                    album_id=sidecar.album_id_for(album.path),
                    album_label=feed_label,
                )
            else:
                recovered_url += 1
                live_counts.move(AlbumState.NEW, AlbumState.NEEDS_MBID)
                activity.record(
                    (
                        "New → Needs MBID (barcode match suggested for review)"
                        if sc.mb_match_candidate
                        else "New → Needs MBID (look up the barcode to choose a release)"
                        if not sc.store_url
                        else "New → Needs MBID (recovered Bandcamp URL from tags)"
                    ),
                    album_id=sidecar.album_id_for(album.path),
                    album_label=feed_label,
                )
            completed += 1
            _report()
        # No explicit pacing: reconcile_album now derives the store_url from the
        # embedded ©cmt URL (no network) for the common case, and the rare MB
        # url-rel lookups are already paced to 1/sec by the shared client's
        # rate limiter (do_rate_limit=True). The old per-album sleep made a nuke
        # reconcile take ~16 min even though almost no album hit the network.

    adopted_note = f", {adopted} re-tag(s) adopted" if adopted else ""
    activity.record(
        f"Reconcile done: {reconciled_bandcamp + reconciled_manual + recovered_url} reconciled "
        f"({reconciled_bandcamp} → Needs Linking, {reconciled_manual} → Library, "
        f"{recovered_url} → Needs MBID){adopted_note}, {skipped} unchanged, {errors} failed"
    )
    return {
        "total": total,
        "reconciled_bandcamp": reconciled_bandcamp,
        "reconciled_manual": reconciled_manual,
        "recovered_url": recovered_url,
        "adopted": adopted,
        "video_checked": video_checked,
        "adopted_external": adopted_external,
        "skipped": skipped,
        "errors": errors,
    }


#: The counts in `reconcile_pending_orphans`' result that each stand for a
#: sidecar written. Every write the pass makes is one of these; a step added to
#: the pass that writes without counting here leaves the snapshot stale.
_WRITE_COUNTS = (
    "reconciled_bandcamp",
    "reconciled_manual",
    "recovered_url",
    "adopted",
    "video_checked",
    "adopted_external",
)


def wrote_anything(stats: dict[str, int]) -> bool:
    """True when a pass with these results changed a sidecar on disk (#891).

    `errors` is deliberately not among them: `sidecar.write` is the last thing
    each step does, it is atomic, and what it does after the rename is
    best-effort bookkeeping — so an album that failed was not written.
    """
    return any(stats[key] for key in _WRITE_COUNTS)


async def reconcile_pending_orphans_async(
    music_dir: Path,
    jobs: background.Jobs,
    *,
    status_updater: Callable[..., None] | None = None,
    exempt_paths: set[Path] | None = None,
    albums: list[Album] | None = None,
) -> dict[str, int]:
    """Own one complete album at a time, with no worker parked on MusicBrainz."""
    from harmonist import mb_lookup, reconcile, scanner
    from harmonist.models import AlbumState

    exempt = exempt_paths or set()
    if albums is None:
        await activity.record_async(jobs.store.events, "Reconcile: scanning the library…")
        albums = await jobs.io.run(partial(scanner.scan, music_dir))
    pending = [
        a
        for a in albums
        if a.state in (AlbumState.NEW, AlbumState.TAGGING) and a.path not in exempt
    ]
    stats = dict.fromkeys((*_WRITE_COUNTS, "skipped", "errors"), 0)
    stats["total"] = len(pending)
    pending_paths = {a.path for a in pending}
    terminal = {AlbumState.COMPLETE, AlbumState.INCOMPLETE}
    base_library = sum(a.state in terminal for a in albums)
    base_sync = sum(a.state == AlbumState.NEEDS_SYNC for a in albums)
    base_new = sum(a.state == AlbumState.NEW and a.path not in pending_paths for a in albums)
    base_inbox = sum(a.state not in terminal and a.path not in pending_paths for a in albums)
    completed = 0

    def report() -> None:
        if status_updater:
            stuck = stats["skipped"] + stats["errors"]
            status_updater(
                total=len(pending),
                completed=completed,
                library=base_library + stats["reconciled_manual"],
                needs_sync=base_sync + stats["reconciled_bandcamp"],
                new=base_new + stuck,
                inbox=base_inbox + stats["reconciled_bandcamp"] + stats["recovered_url"] + stuck,
            )

    report()
    for album in background.items(albums):
        if album.path in exempt:
            continue
        video = reconcile.needs_video_media(album)
        external = reconcile.looks_externally_retagged(album)
        if not video and not external:
            continue
        written = album.files_written_at
        if (
            external
            and written is not None
            and await _harmonist_wrote_last_async(album.id, written, jobs)
        ):
            external = False
        if not video and not external:
            continue
        try:
            reservation = await jobs.writes.reserve_async(album.folders, jobs.io)
        except album_writes.Busy:
            continue

        async def maintain(
            album: Album = album,
            video: bool = video,
            external: bool = external,
            written: datetime | None = written,
        ) -> None:
            with activity_store.action():
                current = await jobs.write_io.run(partial(sidecar.read, album.path))
                if current != album.sidecar:
                    return
                if video and current is not None and current.mb_release_id:
                    positions = await mb_lookup.fetch_video_media_async(current.mb_release_id)
                    recorded = await jobs.write_io.run(
                        partial(
                            reconcile.record_video_media,
                            album.path,
                            fetch_video_media=lambda _: positions,
                        )
                    )
                    if recorded is not None:
                        stats["video_checked"] += 1
                        if positions and album.absent_media <= set(positions):
                            await activity.record_async(
                                jobs.store.events,
                                f"Disc(s) {', '.join(str(p) for p in sorted(album.absent_media))} are video-only — no longer counted as missing",
                                album_id=album.id,
                                album_label=f"{album.artist} — {album.title}".strip(" —"),
                            )
                if external and written is not None:
                    # Admission can wait behind another write. History must be
                    # asked again before calling its outcome an external edit.
                    if await _harmonist_wrote_last_async(album.id, written, jobs):
                        return
                    if await jobs.write_io.run(
                        partial(reconcile.adopt_external_retag, album.path, written)
                    ):
                        stats["adopted_external"] += 1
                        await activity.record_async(
                            jobs.store.events,
                            "Noticed these files were re-tagged outside Harmonist",
                            album_id=album.id,
                            album_label=f"{album.artist} — {album.title}".strip(" —"),
                        )

        try:
            await reservation.run_complete_async(maintain, jobs.write_io)
        except Exception as error:
            await activity.log_async(
                jobs.store.events,
                partial(
                    log.error, "Reconcile maintenance failed for %s", album.path, exc_info=error
                ),
            )

    if pending:
        await activity.record_async(
            jobs.store.events, f"Reconcile started — {len(pending)} album(s) to check"
        )
    for album in background.items(pending):
        try:
            reservation = await jobs.writes.reserve_async(album.folders, jobs.io)
        except album_writes.Busy:
            continue
        if status_updater:
            status_updater(current_item=f"{album.artist} / {album.title}")

        async def adopt(album: Album = album) -> None:
            with activity_store.action():
                sc = await reconcile.reconcile_album_async(album.path, jobs)
                if sc is None:
                    stats["skipped"] += 1
                    return
                level = activity_store.Level.INFO
                if album.state == AlbumState.TAGGING:
                    key, message = (
                        "adopted",
                        f"Adopted external re-tag — sidecar now {sc.mb_release_id}",
                    )
                    level = activity_store.Level.WARNING
                elif sc.mb_release_id and sc.store_url:
                    key, message = (
                        "reconciled_bandcamp",
                        "New → Needs Linking (reconciled from tags)",
                    )
                    live_counts.move(AlbumState.NEW, AlbumState.NEEDS_SYNC)
                elif sc.mb_release_id:
                    key, message = "reconciled_manual", "New → Library (reconciled from tags)"
                    live_counts.move(AlbumState.NEW, AlbumState.COMPLETE)
                else:
                    key = "recovered_url"
                    message = (
                        "New → Needs MBID (barcode match suggested for review)"
                        if sc.mb_match_candidate
                        else "New → Needs MBID (look up the barcode to choose a release)"
                        if not sc.store_url
                        else "New → Needs MBID (recovered Bandcamp URL from tags)"
                    )
                    live_counts.move(AlbumState.NEW, AlbumState.NEEDS_MBID)
                stats[key] += 1
                identity = await jobs.write_io.run(partial(sidecar.album_id_for, album.path))
                await activity.record_async(
                    jobs.store.events,
                    message,
                    level,
                    album_id=identity,
                    album_label=f"{album.artist} — {album.title}".strip(" —"),
                )

        try:
            await reservation.run_complete_async(adopt, jobs.write_io)
        except Exception as error:
            stats["errors"] += 1
            await activity.log_async(
                jobs.store.events,
                partial(log.error, "Reconcile failed for %s", album.path, exc_info=error),
            )
        else:
            completed += 1
        report()
    if pending:
        adopted_note = f", {stats['adopted']} re-tag(s) adopted" if stats["adopted"] else ""
        await activity.record_async(
            jobs.store.events,
            f"Reconcile done: {stats['reconciled_bandcamp'] + stats['reconciled_manual'] + stats['recovered_url']} reconciled "
            f"({stats['reconciled_bandcamp']} → Needs Linking, {stats['reconciled_manual']} → Library, "
            f"{stats['recovered_url']} → Needs MBID){adopted_note}, {stats['skipped']} unchanged, {stats['errors']} failed",
        )
    return stats


async def _harmonist_wrote_last_async(
    album_id: str, written_at: datetime, jobs: background.Jobs
) -> bool:
    from harmonist import reconcile

    try:
        history = await jobs.store.album_history(album_id, with_detail=False)
    except activity_store.StoreUnavailableError as error:
        await activity.log_async(
            jobs.store.events,
            partial(
                log.warning,
                "could not read the history for %s — not reporting a re-tag",
                album_id,
                exc_info=error,
            ),
        )
        return True
    since = written_at - reconcile.RETAG_MARGIN
    return any(
        e.source is activity_store.Source.AUDIT
        and e.message.partition(" ")[0] in _OWN_WRITES
        and e.ts >= since
        for e in history.events
    )


def _record_video_media(
    albums: list[Album],
    exempt: set[Path],
    fetch_video_media: Callable[[str], tuple[int, ...]],
) -> int:
    """Ask MusicBrainz which media are video-only, for the albums it changes.

    Bounded to albums missing a WHOLE medium that have not been asked about —
    knowable from the tags alone, and a small set. An album whose media are all
    present never needs this, which is nearly all of them. That is the
    difference from #187's per-album backfill, which was bounded only by library
    size and cost ~16 minutes on a 958-album library.

    Each answer removes its album from the candidate set permanently, including
    a negative one: `()` means "asked, none are video", which is why the field
    distinguishes that from `None`. Without it a release with no video at all
    would be re-fetched on every pass forever.

    A failure writes nothing and retries next pass — recording "no video media"
    from a request that never succeeded would silently mark the album incomplete
    forever on evidence nobody gathered.
    """
    from harmonist import reconcile

    pending = [a for a in albums if reconcile.needs_video_media(a) and a.path not in exempt]
    if not pending:
        return 0

    activity.record(f"Checking MusicBrainz for video-only discs — {len(pending)} album(s)")
    checked = 0
    for album in background.items(pending):
        reservation = background.reserve(album)
        if reservation is None:
            continue
        with reservation.executing(), activity_store.action():
            try:
                positions = reconcile.record_video_media(
                    album.path, fetch_video_media=fetch_video_media
                )
            except Exception as e:
                # Warning, not exception: on a library-wide pass a stack trace
                # per unreachable album buries the run, and the next pass retries.
                log.warning("could not check video media for %s: %s", album.path, e)
                continue
            if positions is None:
                continue
            checked += 1
            if positions and album.absent_media <= set(positions):
                activity.record(
                    f"Disc(s) {', '.join(str(p) for p in sorted(album.absent_media))} "
                    "are video-only — no longer counted as missing",
                    album_id=sidecar.album_id_for(album.path),
                    album_label=f"{album.artist} — {album.title}".strip(" —"),
                )
    return checked


#: The line Harmonist records for each file it writes, just AFTER the write:
#: `tag.track` for a tagging or an artwork change (the record History renders
#: and Undo reads), `tag.revert.track` and `artwork.restore` for the two Undos.
#: An action's own summary line (`tag.album`, `artwork.update`) is recorded
#: before its first write, so it cannot account for the files as they were left.
_OWN_WRITES = frozenset({"tag.track", "tag.revert.track", "artwork.restore"})


def _adopt_external_retags(albums: list[Album], exempt: set[Path]) -> int:
    """Notice albums re-tagged outside Harmonist, say so, and adopt the change.

    Harmonist asks users to re-tag in Picard; it should not then be the last to
    know. `reconcile_album` already adopts an external re-tag whose RELEASE
    changed, which is the rarer case — this covers the commoner one, where the
    release stayed and everything else was corrected.

    Bounded to albums whose files are newer than their `tagged_at`, which the
    scan already knows, and self-clearing: adopting moves `tagged_at` to the
    files, so the notice cannot repeat.
    """
    from harmonist import reconcile

    candidates = [
        a for a in albums if reconcile.looks_externally_retagged(a) and a.path not in exempt
    ]
    if not candidates:
        return 0

    adopted = 0
    for album in background.items(candidates):
        sc = album.sidecar
        written = album.files_written_at
        if sc is None or sc.tagged_at is None or written is None:
            continue
        if _harmonist_wrote_last(album.id, written):
            # Its own doing. Writing artwork, and undoing a tagging or an
            # artwork change, write the files without moving `tagged_at`, so by
            # mtime alone each is indistinguishable from a Picard re-tag — and
            # reporting the user's own change back to them as somebody else's
            # would be the confident lie this codebase spends its time not
            # telling (#979). The album stays a candidate, at one history read
            # per pass, until a tagging or an adopted re-tag moves `tagged_at`.
            continue
        reservation = background.reserve(album)
        if reservation is None:
            continue
        with reservation.executing(), activity_store.action():
            try:
                if sidecar.read(album.path) != sc or _harmonist_wrote_last(album.id, written):
                    continue
                if not reconcile.adopt_external_retag(album.path, written):
                    continue
            except Exception:
                log.exception("could not adopt the external re-tag at %s", album.path)
                continue
            adopted += 1
            activity.record(
                "Noticed these files were re-tagged outside Harmonist",
                album_id=sidecar.album_id_for(album.path),
                album_label=f"{album.artist} — {album.title}".strip(" —"),
            )
    return adopted


def _harmonist_wrote_last(album_id: str, written_at: datetime) -> bool:
    """True when Harmonist made the newest write to this album's files.

    Read from the audit log, which is the only record of who did what — the
    filesystem cannot tell an undo from a Picard re-tag. Each of Harmonist's
    file writes is recorded just after it lands, so its own leaves a line at or
    after `written_at`, the files' newest mtime, less `RETAG_MARGIN` for a clock
    or a mount a shade off. Any write since `tagged_at` is not enough: that
    would let one artwork update hide every later re-tag of the album for good.

    Errs towards SILENCE: an unreadable store means "assume it was us", because
    a missed notice is a smaller wrong than telling the user their own undo was
    somebody else's.
    """
    from harmonist import reconcile

    try:
        history = activity_store.album_history(album_id, limit=200)
    except Exception:
        log.warning("could not read the history for %s — not reporting a re-tag", album_id)
        return True
    since = written_at - reconcile.RETAG_MARGIN
    return any(
        e.source is activity_store.Source.AUDIT
        and e.message.partition(" ")[0] in _OWN_WRITES
        and e.ts >= since
        for e in history
    )
