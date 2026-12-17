"""Background runner for per-album reconciliation.

Mirror of `SyncRunner`'s shape: single-flight, application-owned, status pollable.
When the scanner sees Orphan albums, `/tasks` kicks this runner (subject to a
small debounce so back-to-back polls don't spawn redundant work).

The async pass discovers changes one album at a time and reserves the folders
only for a proposed change. The shared MusicBrainz client owns request pacing.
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
        # /tasks may admit a pass from a file/render worker while the loop runs
        # it and updates status. This lock protects that cross-thread handoff.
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
        """Admit an async reconciliation pass. Returns True if started, False if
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


#: The counts in `reconcile_pending_orphans_async`'s result that each stand for a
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
    """Keep provider discovery cancellable until there is a write to own.

    A scan snapshot bounds maintenance to missing whole media whose video status
    is unknown, and file writes newer than the last tagging. Successful answers
    clear their candidates: even an empty video tuple records that we checked,
    and an adopted external re-tag advances `tagged_at` to the files' mtime.
    Failures leave the evidence unchanged so a later pass can retry.
    """
    from harmonist import mb_lookup, reconcile, scanner
    from harmonist.models import AlbumState

    exempt = exempt_paths if exempt_paths is not None else set()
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
        if not (video or external) or jobs.writes.writing(album.folders):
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

        async def maintain(
            positions: tuple[int, ...] | None,
            album: Album = album,
            external: bool = external,
            written: datetime | None = written,
        ) -> None:
            with activity_store.action():
                current = await jobs.write_io.run(partial(sidecar.read, album.path))
                if current != album.sidecar or album.path in exempt:
                    return
                if positions is not None:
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
            positions = None
            if video:
                # A previous pass may already have recorded this answer. Check
                # before spending a request, then again under the reservation.
                current = await jobs.io.run(partial(sidecar.read, album.path))
                if current != album.sidecar or current is None or not current.mb_release_id:
                    continue
                positions = await jobs.read(
                    partial(mb_lookup.fetch_video_media_async, current.mb_release_id)
                )
            if album.path in exempt:
                continue
            reservation = await jobs.writes.reserve_async(album.folders, jobs.io)
            await reservation.run_complete_async(partial(maintain, positions), jobs.write_io)
        except album_writes.Busy:
            continue
        except background.Stopped:
            raise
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
        if album.path in exempt or jobs.writes.writing(album.folders):
            continue
        if status_updater:
            status_updater(current_item=f"{album.artist} / {album.title}")

        async def adopt(plan: reconcile.Reconciliation, album: Album = album) -> None:
            with activity_store.action():
                sc = None if album.path in exempt else await jobs.write_io.run(plan.apply)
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
            plan = await jobs.read(partial(reconcile.prepare_album_async, album.path, jobs))
            if plan is None or album.path in exempt:
                stats["skipped"] += 1
            else:
                reservation = await jobs.writes.reserve_async(album.folders, jobs.io)
                await reservation.run_complete_async(partial(adopt, plan), jobs.write_io)
        except album_writes.Busy:
            continue
        except background.Stopped:
            raise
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
    """Use audit evidence to distinguish our writes from an external re-tag.

    Each file write is recorded just after it lands. Only a record at or after
    the newest file mtime (less the clock/mount margin) explains that write;
    an older artwork update must not hide a later Picard re-tag. If history is
    unavailable, stay silent rather than misreporting our own work as external.
    """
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


#: The line Harmonist records for each file it writes, just AFTER the write:
#: `tag.track` for a tagging or an artwork change (the record History renders
#: and Undo reads), `tag.revert.track` and `artwork.restore` for the two Undos.
#: An action's own summary line (`tag.album`, `artwork.update`) is recorded
#: before its first write, so it cannot account for the files as they were left.
_OWN_WRITES = frozenset({"tag.track", "tag.revert.track", "artwork.restore"})
