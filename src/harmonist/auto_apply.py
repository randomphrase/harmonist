"""Applying the tag updates nobody has to review (#273), and the ones the user
selected in the Inbox (#814), which are written the same way.

The user chooses the highest significance Harmonist may write by itself
(`GardenerConfig.apply_up_to`). This pass writes every waiting update in that
range, and holds back, with a reason, anything that cannot be written with
nobody watching. A held update waits in the Inbox, which is where whatever
auto-tagging could not handle is meant to turn up.

**Written from the stored release.** The verdict an album is judged by comes
from the release in `mb_cache`, so that is what is written, as a reviewed
confirmation writes what its review showed (#532): no MusicBrainz request, and
no chance of writing a newer release than the one judged. Each album is
re-judged against it at write time, because a flag can be older than the
payload beside it.

**Tag writes leave artwork alone.** They pass `artwork_included=False`, so the
artwork store's *no backup, no overwrite* rule has nothing to govern there.

**Artwork is added, never replaced** (#853). The same pass writes the artwork
updates the user trusts Harmonist with, which can only be additions: an image
where a track or the folder has none, so nothing is overwritten and nothing
needs a backup. An album is judged by its whole plan, so one that would also
replace anything waits for a person, additions and all. The plan is rebuilt
from the files at write time, and only its additions are written. The archive's
image comes from the local cache, as on the album page: no request.

**Lyrics cleanup** (#1367) removes only exact duplicates. It uses the same
local checks, backups and History as a selection from the Inbox.

**An artist's NFO is created once** (#1381). Creating one overwrites nothing,
so what needs a person is an artist who had one from Harmonist and has it no
longer: creating it again would undo their Undo.

**An identified artist's update** (#1382) is written by thresholds of its own,
through the artist runtime rather than an album's reservation, so the caller
finds what's due and supplies the write. A merge is written whatever they say,
alone where the rest of its update is for a person, as a replacement biography
always is. An update a person has undone is ignored, so it never gets here.

**Held updates live in memory**. Tag updates are keyed to their MusicBrainz
version, artwork and lyrics to the fingerprint of their plan, an artist's to
what it would write, and an NFO to create to the folder it would go in. A failed
update waits for review until that changes or the application restarts.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Awaitable, Callable, Container, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .findability import Proposal

from . import (
    activity,
    activity_store,
    album_artwork,
    album_writes,
    artist_updates,
    artwork,
    artwork_updates,
    async_workers,
    background,
    caa_cache,
    cover_art,
    derived,
    gardener,
    library_titles,
    lyric_choices,
    lyric_coverage,
    lyric_writes,
    mb_cache,
    progress,
    retag,
)
from . import config as config_mod
from . import sidecar as sidecar_mod
from . import tagger as tagger_mod
from .artist_nfo import Profile
from .artists import NfoToCreate
from .formats import owned
from .models import Album, AlbumState, Release

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Held:
    version: str | None
    reason: str


@dataclass(frozen=True)
class PassResult:
    applied: int
    held: int
    #: Albums whose artwork the pass added (#853).
    artwork: int = 0
    lyrics: int = 0
    #: Artists whose NFO the pass updated (#1382).
    artists: int = 0


_held: dict[str, _Held] = {}
#: Artwork updates the pass could not write (#853), each against the scan's
#: fingerprint of its plan (`artwork_updates.fingerprint`) rather than a
#: MusicBrainz version, which an artwork update does not have.
_artwork_held: dict[str, _Held] = {}
_lyrics_held: dict[str, _Held] = {}
#: Artists' NFOs the pass could not create (#1381), by page key, each against
#: the token of the folder it would go in.
_nfo_held: dict[str, _Held] = {}
#: NFOs the pass could not update (#1382), each against what it would have
#: written (`artist_updates.Update.token`).
_artist_held: dict[Path, _Held] = {}
_held_lock = threading.Lock()
# One pass at a time: the tick, a Settings save and the Settings re-check can
# all start one, and two over the same albums would write each one twice.
# The selection `write_claimed` is working through, by album id, so each Inbox
# card can say whether it is waiting its turn or being written. Artwork's
# (#859) is kept apart, so an album with both a tag and an artwork card shows
# queued only on the one that was selected.


def held_reason(album: Album) -> str | None:
    """Why this album's update was not applied, while that still holds."""
    with _held_lock:
        entry = _held.get(album.id)
    return entry.reason if entry is not None and entry.version == album.mb_version else None


def is_held(album: Album) -> bool:
    return held_reason(album) is not None


def artwork_held_reason(album: Album) -> str | None:
    """Why this album's artwork update was not applied, while that still holds:
    until the files or the archive's answer change what it would write."""
    with _held_lock:
        entry = _artwork_held.get(album.id)
    if entry is None or entry.version != artwork_updates.fingerprint(album):
        return None
    return entry.reason


def is_artwork_held(album: Album) -> bool:
    return artwork_held_reason(album) is not None


def lyrics_held_reason(album: Album, plan: lyric_coverage.LyricsPlan) -> str | None:
    with _held_lock:
        entry = _lyrics_held.get(album.id)
    return entry.reason if entry and entry.version == plan.fingerprint else None


def nfo_held_reason(card: NfoToCreate, created: Container[str]) -> str | None:
    """Why this artist's NFO isn't created without asking (#1381). `created`
    is every artist Harmonist has created one for: theirs is gone, by an Undo
    or by hand, so making another is for a person to say."""
    if card.artist.key in created:
        return "the one Harmonist created was removed"
    with _held_lock:
        entry = _nfo_held.get(card.artist.key)
    return entry.reason if entry is not None and entry.version == card.token else None


def hold_nfo(chosen: ChosenNfo, reason: str) -> None:
    """An NFO that couldn't be written waits in the Inbox (#1381), rather than
    fail again every ten minutes."""
    with _held_lock:
        _nfo_held[chosen.key] = _Held(chosen.token, reason)


def route_artist(
    card: artist_updates.Waiting,
    routing: config_mod.GardenerConfig,
    *,
    carried: Container[str],
) -> artist_updates.Waiting:
    """`card` with what of its update is about to be written without asking,
    and why, where something keeps any it could write for a person (#1382).

    The whole update or none of it, by its furthest-reaching change, as an
    album's is. A merge is the exception: it's always written, so where the
    rest isn't, the ID goes alone. `carried` is the artists with an NFO."""
    update = card.update
    with _held_lock:
        entry = _artist_held.get(card.profile.path)
    kept = entry.reason if entry is not None and entry.version == update.token else None
    if kept is None and update.merged_to is not None and update.merged_to in carried:
        # Two files would claim one artist, and neither would be used.
        kept = f"{update.name or update.merged_to} already has an NFO"

    level, why = update.significance, None
    if level is None or gardener.applies(level, routing.artist_apply_up_to):
        why = "it would replace the biography Harmonist wrote" if update.replaces else kept
        if why is None:
            return replace(card, due=update)
    if (merge := update.merge) is not None:
        return replace(card, due=None if kept else merge, why=why or kept)
    return replace(card, why=why)


def hold_artist(path: Path, update: artist_updates.Update, reason: str) -> None:
    """An update that couldn't be written waits in the Inbox (#1382) until
    there's something else to write. `update` is the whole of it, whichever
    part was tried: it's the file that can't be written, so a merge in it isn't
    tried on its own next."""
    with _held_lock:
        _artist_held[path] = _Held(update.token, reason)


def reset() -> None:
    """Forget all refusals when replacing the entire library."""
    with _held_lock:
        _held.clear()
        _artwork_held.clear()
        _lyrics_held.clear()
        _nfo_held.clear()
        _artist_held.clear()


def _hold(album: Album, reason: str) -> None:
    with _held_lock:
        _held[album.id] = _Held(album.mb_version, reason)


def _release_hold(album: Album) -> None:
    with _held_lock:
        _held.pop(album.id, None)


def due(
    albums: Sequence[Album],
    ignored: Mapping[str, activity_store.IgnoredUpdate],
    apply_up_to: config_mod.ReviewFrom,
) -> list[Album]:
    """Library albums with an update in the apply range, not ignored, not held."""
    return [
        a
        for a in albums
        if (level := gardener.waiting_at(a, ignored)) is not None
        and gardener.applies(level, apply_up_to)
        and not is_held(a)
    ]


async def apply_due(
    albums: Sequence[Album],
    cfg: config_mod.Config,
    tagger: tagger_mod.Tagger,
    ignored: Mapping[str, activity_store.IgnoredUpdate],
    *,
    io: async_workers.Workers,
    write_io: async_workers.Workers,
    on_processed: Callable[[Album], None] | None = None,
    artists: Sequence[artist_updates.Waiting] = (),
    write_artist: Callable[[artist_updates.Waiting], Awaitable[bool | str | None]] | None = None,
) -> PassResult:
    """Write every due update, shown in the status bar while it runs (#757).

    A pass already running is left to finish, and this returns having done
    nothing: it is working through the same albums.

    Coordination and database evidence stay on the loop. An admitted album's
    local reads and writes use `write_io`, retaining its reservation throughout.
    Path resolution uses `io` before occupying active write capacity.
    `on_processed` refreshes the snapshot after each attempt, even a failed one
    that may have written some of the files.

    `artists` are those with an update to write (#1382), after the albums', each
    through `write_artist`: True when written, why when it's held instead, None
    when there turned out to be nothing to write. It raises
    `background.Stopped` as a selection's does (`write_claimed_artists`).
    """
    owner = album_writes.current()
    if not owner.pass_lock.acquire(blocking=False):
        return PassResult(applied=0, held=0)
    try:
        todo = due(albums, ignored, cfg.gardener.apply_up_to)
        # An album whose tags this pass writes waits for the next one: its
        # snapshot predates that write, which can even move its release (#268).
        tagged = {a.id for a in todo}
        # Even a plan from the published snapshot can cold-load the durable
        # derived-image map. Keep that read off-loop without a worker handoff
        # when automatic artwork is disabled.
        if cfg.gardener.artwork_apply_up_to != "none" and (jobs := background.current()):
            await derived.originals_async(jobs.store)
        art_todo = (
            await io.run(
                partial(
                    artwork_updates.due,
                    albums,
                    cfg.gardener.artwork_apply_up_to,
                    held=is_artwork_held,
                )
            )
            if cfg.gardener.artwork_apply_up_to != "none"
            else []
        )
        art_todo = [a for a in art_todo if a.id not in tagged]
        # Never act twice on the same pre-write snapshot. Lyrics plans use
        # only the compact scan fields, including each pair's fingerprint.
        busy = tagged | {a.id for a in art_todo}
        lyrics_todo = (
            [
                (a, plan)
                for a in albums
                if a.id not in busy
                and (plan := lyric_coverage.cleanup(a))
                and gardener.lyrics_outcome(plan.significance, cfg.gardener) == "apply"
                and not lyrics_held_reason(a, plan)
            ]
            if cfg.gardener.lyrics_apply_up_to != "none"
            else []
        )
        artists_todo = artists if write_artist is not None else ()
        total = len(todo) + len(art_todo) + len(lyrics_todo) + len(artists_todo)
        if not total:
            return PassResult(applied=0, held=0)
        applied = held = added = cleaned = updated = 0
        # Artists' files are written one after another, faster than a page is
        # worth redrawing (#1389). An album's own write still redraws it at once.
        batch = bool(artists_todo)
        with progress.job("Applying updates", total=total, batch_refreshes=batch) as job:
            # Named, so the bar says which album its tracks belong to (#815).
            for album in background.items(job.items(todo, lambda a: a.label)):
                result = await _write_album(
                    album,
                    partial(_apply_one, album, cfg, tagger),
                    on_processed,
                    io=io,
                    write_io=write_io,
                    native=partial(_apply_one_async, album, cfg, tagger),
                )
                if result is not None:
                    written, judged = result
                    if written:
                        applied += 1
                    elif is_held(judged):
                        held += 1
            for album in background.items(job.items(art_todo, lambda a: a.label)):
                if await _write_album(
                    album,
                    partial(_apply_artwork_one, album, cfg),
                    on_processed,
                    io=io,
                    write_io=write_io,
                    native=partial(_apply_artwork_async, album, cfg),
                ):
                    added += 1
                elif is_artwork_held(album):
                    held += 1
            for album, proposal in background.items(
                job.items(lyrics_todo, lambda pair: pair[0].label)
            ):
                write = partial(
                    _apply_lyrics, album, proposal.fingerprint, automatic=True, demo=cfg.demo_mode
                )
                if await _write_album(
                    album,
                    write,
                    on_processed,
                    io=io,
                    write_io=write_io,
                ):
                    cleaned += 1
                elif lyrics_held_reason(album, proposal):
                    held += 1
            for card in background.items(job.items(artists_todo, lambda a: a.label)):
                assert write_artist is not None
                try:
                    outcome = await write_artist(card)
                except background.Stopped:
                    break
                if outcome is True:
                    updated += 1
                elif outcome is not None:
                    held += 1
            job.closing = _summary(
                applied, held, added, cleaned, artists=updated if artists_todo else None
            )
        log.info(
            "auto-apply: %d album(s) updated, artwork added to %d, lyrics cleaned on %d, "
            "%d artist(s) updated, %d held for review",
            applied,
            added,
            cleaned,
            updated,
            held,
        )
        return PassResult(
            applied=applied, held=held, artwork=added, lyrics=cleaned, artists=updated
        )
    finally:
        owner.pass_lock.release()


async def _write_album[T](
    album: Album,
    fn: Callable[[], T],
    on_processed: Callable[[Album], None] | None,
    *,
    io: async_workers.Workers,
    write_io: async_workers.Workers,
    native: Callable[[background.Jobs], Awaitable[T]] | None = None,
    selected: bool = False,
) -> T | None:
    try:
        reservation = await album_writes.current().reserve_async(album.folders, io)
    except album_writes.Busy as error:
        # Automatic work retries at the next tick. A selected item needs a
        # visible refusal, since its pass will not silently retry the selection.
        if selected:
            report = partial(
                activity.warning,
                f"Not applied — {error}",
                album_id=album.id,
                album_label=album.label,
            )
            if jobs := background.current():
                await activity.log_async(jobs.store.events, report)
            else:
                # Standalone callers retain their explicit blocking adapter.
                await io.run(report)
            raise
        return None

    async def complete() -> T:
        try:
            if native is not None and (jobs := background.current()):
                return await native(jobs)
            # Local lyrics cleanup runs entirely on the write worker, as do
            # standalone callers without an application store owner.
            return await write_io.run(fn)
        finally:
            if selected:
                owner = album_writes.current()
                with owner.queue_lock:
                    owner.queue.pop(album.id, None)
                    owner.artwork_queue.pop(album.id, None)
                    owner.lyrics_queue.pop(album.id, None)
            if on_processed is not None:
                await write_io.run(partial(on_processed, album))

    # A selection may inherit its initiating request's action. Each album is
    # independently undoable, so its entire operation needs a fresh action.
    with activity_store.outside_action(), activity_store.action():
        return await reservation.run_complete_async(complete, write_io)


def _summary(
    applied: int, held: int, added: int = 0, cleaned: int = 0, *, artists: int | None = None
) -> str:
    """What the pass did. `artists` is None where it had none to update."""
    parts = []
    if applied or not (added or cleaned or artists is not None):
        parts.append(f"{applied} album updated" if applied == 1 else f"{applied} albums updated")
    if added:
        art = f"{added} album" if added == 1 else f"{added} albums"
        parts.append(f"artwork added to {art}" if parts else f"Artwork added to {art}")
    if cleaned:
        count = f"{cleaned} album" if cleaned == 1 else f"{cleaned} albums"
        parts.append(f"lyrics cleaned on {count}" if parts else f"Lyrics cleaned on {count}")
    if artists or (artists is not None and not parts):
        parts.append(f"{artists} artist updated" if artists == 1 else f"{artists} artists updated")
    if held:
        parts.append(f"{held} held for review")
    return ", ".join(parts)


def _apply_artwork_one(
    album: Album, cfg: config_mod.Config, *, reads: caa_cache.Reads | None = None
) -> bool:
    """Add one album's artwork, or hold it with a reason. True when written.

    Re-judged from the files at write time, as the album page's Apply is: the
    scan that routed it can be older than the files, and only what the files
    still need is written. If that has grown into a replacement, it is held for
    a person. If there is nothing left to add, as when the archive's image has
    left the cache until the background check fetches it again, nothing is
    written or held, and the next pass looks again.
    """
    key = artwork_updates.fingerprint(album)
    if not _same_sidecars(album):
        _hold_artwork(album, key, "The album changed while waiting; review it on its page")
        return False
    sc = album.sidecar
    mbid = sc.mb_release_id if sc else None
    # The folder cover as it is now, as the tracks are read as they are now: a
    # cover added since the scan can turn an addition into a replacement.
    album = replace(album, cover_path=cover_art.cached_cover(album.path))
    view = album_artwork.view(
        album,
        caa_cache.stored(mbid, reads=reads) if mbid else None,
        album_artwork.archive_image(mbid, reads=reads),
        folder_cover=cfg.tagging.folder_cover,
        reads=reads,
    )
    plan = view.plan
    op = plan.operation(artwork.Scope.ALL) if plan is not None else None
    if plan is None or op is None:
        _release_artwork_hold(album)
        return False
    if artwork_updates.watched(album):
        return False  # its watch asked to be shown, so it waits in the Inbox
    if not artwork_updates.applies(op, cfg.gardener.artwork_apply_up_to):
        _hold_artwork(album, key, "It would now replace artwork, so it is applied from its page")
        return False
    failure: str | None = None
    with activity_store.action():
        try:
            outcome = album_artwork.apply(
                album,
                plan,
                view.choices,
                scope=artwork.Scope.ADDITIONS,
                automatic=True,
                reads=reads,
            )
        except tagger_mod.ArtworkChangedError:
            failure = "Its artwork changed before it could be written"
        except Exception as e:
            # Boundary catch, per album, as for tags: one album that cannot be
            # written must not stop the rest. Loud, with the traceback.
            log.exception("could not add the artwork for %s", album.path)
            failure = f"Couldn't be written: {e}"
    if failure is None and (outcome.stale or outcome.failed):
        # Named per file in the Activity entry `apply` just recorded.
        failure = "Some of its files changed or couldn't be written"
    if failure is not None:
        _hold_artwork(album, key, failure)
        return False
    _release_artwork_hold(album)
    return outcome.changed > 0


def _hold_artwork(album: Album, key: str | None, reason: str) -> None:
    with _held_lock:
        _artwork_held[album.id] = _Held(key, reason)


def _release_artwork_hold(album: Album) -> None:
    with _held_lock:
        _artwork_held.pop(album.id, None)


async def _apply_artwork_async(
    album: Album,
    cfg: config_mod.Config,
    jobs: background.Jobs,
    *,
    fingerprint: str | None = None,
) -> bool | str | None:
    mbid = album.sidecar.mb_release_id if album.sidecar else None
    reads = await caa_cache.read_async(
        [mbid] if mbid else [], jobs.store, siblings=True, measurements=True
    )
    await derived.originals_async(jobs.store)
    write = (
        partial(_apply_artwork_one, album, cfg, reads=reads)
        if fingerprint is None
        else partial(_apply_chosen_artwork_one, album, fingerprint, cfg, reads=reads)
    )
    return await jobs.write_io.run(write)


async def _apply_one_async(
    album: Album, cfg: config_mod.Config, tagger: tagger_mod.Tagger, jobs: background.Jobs
) -> tuple[bool, Album]:
    if not await jobs.write_io.run(partial(_same_sidecars, album)):
        _hold(album, "The album changed while waiting; review it on its page")
        return False, album
    mbid = album.sidecar.mb_release_id if album.sidecar else None
    release = await mb_cache.stored_release_async(mbid, jobs.store) if mbid else None
    if mbid is None or release is None:
        _hold(album, "Its MusicBrainz release isn't stored, so it is applied from its page")
        return False, album
    await derived.originals_async(jobs.store)
    assessment = await gardener.refresh_flag_async(album, release, jobs)
    if not assessment.accepted:
        return False, album
    album = assessment.album
    if not album.update_available or album.update_significance is None:
        _release_hold(album)
        return False, album
    level = owned.Significance(album.update_significance)
    if not gardener.applies(level, cfg.gardener.apply_up_to):
        _hold(album, f"Its update now reaches {level.value}")
        return False, album
    if album.state == AlbumState.INCOMPLETE:
        _hold(album, "Tracks are missing, so it is applied from its page")
        return False, album
    failure = await _write_async(
        album,
        mbid,
        release,
        cfg,
        tagger,
        jobs,
        incomplete=bool(album.included_pregap_count),
        outcome=f"Tag update applied automatically ({level.value})",
    )
    if failure is not None:
        _hold(album, failure)
        return False, album
    _release_hold(album)
    return True, album


async def _write_async(
    album: Album,
    mbid: str,
    release: Release,
    cfg: config_mod.Config,
    tagger: tagger_mod.Tagger,
    jobs: background.Jobs,
    *,
    incomplete: bool,
    outcome: str,
    report_failure: bool = False,
) -> str | None:
    paths = list(album.folders)
    tagging = library_titles.choices(cfg.tagging.choices(), excluding=paths)
    reviewed = retag.release_fingerprint(release, mbid, tagging)
    failure: str | None = None
    with activity_store.action():
        try:
            prepared = await retag.prepare_tagging_async(
                album.path,
                mbid,
                cfg,
                jobs,
                paths=paths,
                artwork_included=False,
                expected_release=reviewed,
            )
            await retag.validate_prepared_async(prepared, jobs.store)

            def write() -> None:
                if not _same_sidecars(album):
                    raise retag.ConfirmationChanged(
                        "The album changed before its update was written"
                    )
                retag.tag_with_release(
                    album.path,
                    mbid,
                    cfg,
                    tagger,
                    incomplete=incomplete,
                    paths=paths,
                    artwork_included=False,
                    expected_release=reviewed,
                    prepared=prepared,
                )

            await jobs.write_io.run(write)
        except tagger_mod.TrackAssignmentRequired:
            failure = "Track assignments need review"
        except (retag.ConfirmationChanged, tagger_mod.TagMismatchError) as error:
            failure = str(error)
        except Exception as error:
            # Per-album boundary: a failure must not retire the rest of a pass.
            await activity.log_async(
                jobs.store.events,
                partial(log.exception, "could not write the tag update for %s", album.path),
            )
            failure = f"Couldn't be written: {error}"
        album_id = await jobs.write_io.run(partial(sidecar_mod.album_id_for, album.path))
        album_label = tagger_mod.album_label(release, album.path)
        if failure is None:
            await activity.record_async(
                jobs.store.events, outcome, album_id=album_id, album_label=album_label
            )
        elif report_failure:
            await activity.log_async(
                jobs.store.events,
                partial(_report, failure, album_id=album_id, album_label=album_label),
            )
    await gardener.refresh_flag_async(album, release, jobs)
    return failure


def _apply_one(
    album: Album, cfg: config_mod.Config, tagger: tagger_mod.Tagger
) -> tuple[bool, Album]:
    """Write or hold one update; return whether it wrote and the judged value."""
    if not _same_sidecars(album):
        _hold(album, "The album changed while waiting; review it on its page")
        return False, album
    sc = album.sidecar
    mbid = sc.mb_release_id if sc else None
    release = mb_cache.stored_release(mbid) if mbid else None
    if mbid is None or release is None:
        # The flag was judged against a stored release; without one there is
        # nothing to write from, and fetching one is not this pass's to spend.
        _hold(album, "Its MusicBrainz release isn't stored, so it is applied from its page")
        return False, album
    assessment = gardener.refresh_flag(album, release)
    if not assessment.accepted:
        return False, album
    album = assessment.album
    if not album.update_available or album.update_significance is None:
        _release_hold(album)
        return False, album  # the files caught up on their own; nothing to write
    level = owned.Significance(album.update_significance)
    if not gardener.applies(level, cfg.gardener.apply_up_to):
        _hold(album, f"Its update now reaches {level.value}")
        return False, album
    if album.state == AlbumState.INCOMPLETE:
        # Writing a short album's tags needs the tagger's incomplete mode, which
        # is a decision about that album (#252) and not one to take unattended.
        _hold(album, "Tracks are missing, so it is applied from its page")
        return False, album
    # A pregap the user counted as present is written as the page writes it
    # (#242); otherwise the file-count guard applies.
    failure = _write(
        album,
        mbid,
        release,
        cfg,
        tagger,
        incomplete=bool(album.included_pregap_count),
        outcome=f"Tag update applied automatically ({level.value})",
    )
    if failure is not None:
        # Held, so the Inbox says why, and not retried until MusicBrainz moves.
        _hold(album, failure)
        return False, album
    _release_hold(album)
    return True, album


def _write(
    album: Album,
    mbid: str,
    release: Release,
    cfg: config_mod.Config,
    tagger: tagger_mod.Tagger,
    *,
    incomplete: bool,
    outcome: str,
    report_failure: bool = False,
) -> str | None:
    """Write `album`'s update from `release`, tags only, as one action with its
    own History entry. None when written; otherwise why not, recorded in
    Activity too when `report_failure` says nobody else will say it."""
    # As the album page passes them, so the fingerprint is taken under exactly
    # the spelling settings `tag_with_release` will check it against.
    paths = list(album.folders)
    tagging = library_titles.choices(cfg.tagging.choices(), excluding=paths)
    reviewed = retag.release_fingerprint(release, mbid, tagging)
    failure: str | None = None
    with activity_store.action():
        try:
            retag.tag_with_release(
                album.path,
                mbid,
                cfg,
                tagger,
                incomplete=incomplete,
                paths=paths,
                artwork_included=False,
                expected_release=reviewed,
            )
        except tagger_mod.TrackAssignmentRequired:
            failure = "Track assignments need review"
        except (retag.ConfirmationChanged, tagger_mod.TagMismatchError) as e:
            failure = str(e)
        except Exception as e:
            # Boundary catch, per album: one album that cannot be written must not
            # stop the rest, and nobody may be watching this pass. Loud, with the
            # traceback.
            log.exception("could not write the tag update for %s", album.path)
            failure = f"Couldn't be written: {e}"
        # Read after the write: tagging can move an album's id (event-recording §2).
        # Inside the action, so a failure sits with whatever part of it was written.
        album_id = sidecar_mod.album_id_for(album.path)
        album_label = tagger_mod.album_label(release, album.path)
        if failure is None:
            activity.record(outcome, album_id=album_id, album_label=album_label)
        elif report_failure:
            _report(failure, album_id=album_id, album_label=album_label)
    gardener.refresh_flag(album, release)
    return failure


def _same_sidecars(album: Album) -> bool:
    """A queued snapshot cannot choose identity or policy for a newer album.

    Split parts may have distinct provenance; their shared release still has
    to agree. The primary sidecar also carries the decisions used by the plan.
    Files and cached provider answers are re-judged by each operation below.
    """
    current = sidecar_mod.read(album.path)
    expected = album.sidecar
    if current is not None and expected is not None:
        # Completed writes update observations. They do not revoke an old
        # selection whose plan now correctly says there is nothing left to do.
        expected = replace(
            expected,
            added_at=current.added_at,
            tagged_at=current.tagged_at,
            video_media=current.video_media,
            borrowed_artwork=current.borrowed_artwork,
        )
    if current != expected:
        return False
    mbid = album.sidecar.mb_release_id if album.sidecar else None
    for folder in album.folders:
        if folder == album.path:
            continue
        current = sidecar_mod.read(folder)
        if current is None or current.mb_release_id != mbid:
            return False
    return True


def _report(failure: str, *, album_id: str | None, album_label: str | None) -> None:
    activity.warning(
        f"Tag update not applied: {failure}", album_id=album_id, album_label=album_label
    )


@dataclass(frozen=True)
class ChosenResult:
    applied: int
    failed: int


def claim(albums: Sequence[Album], chosen: Mapping[str, str | None]) -> list[Album] | None:
    """Take the pass for the albums the user selected in the Inbox (#814) and
    mark them queued, or None while another pass is writing: it may be working
    through the same albums. `write_claimed` must follow. Two calls rather than
    one so the caller can claim before handing the writing to an owned task: the
    Inbox redrawn in between already shows the selection queued."""
    owner = album_writes.current()
    if not owner.pass_lock.acquire(blocking=False):
        return None
    todo = [a for a in albums if a.id in chosen]
    with owner.queue_lock:
        owner.queue.update({a.id: "queued" for a in todo})
    return todo


async def write_claimed(
    todo: Sequence[Album],
    chosen: Mapping[str, str | None],
    cfg: config_mod.Config,
    tagger: tagger_mod.Tagger,
    ignored: Mapping[str, activity_store.IgnoredUpdate],
    *,
    io: async_workers.Workers,
    write_io: async_workers.Workers,
    on_processed: Callable[[Album], None] | None = None,
) -> ChosenResult:
    """Write the selected updates `claim` returned, each against the
    MusicBrainz version its card showed (`chosen`, album id to version), and
    release the pass.

    The selection is a review, so it is written as a reviewed confirmation is
    (#532): from the stored release, refused where that release has moved since,
    and whatever the apply threshold says. Tags only, as the pass above writes
    them, since the card shows no artwork. Never Structure, which the Inbox does
    not offer. A failure is reported in Activity rather than held: the user is
    there to try again.

    Await each complete album operation; `on_processed` as for `apply_due`.
    """
    try:
        applied = failed = 0
        with progress.job("Applying updates", total=len(todo)) as job:
            for album in background.items(job.items(todo, lambda a: a.label)):
                owner = album_writes.current()
                with owner.queue_lock:
                    owner.queue[album.id] = "applying"
                try:
                    outcome = await _write_album(
                        album,
                        partial(_apply_chosen_one, album, chosen[album.id], cfg, tagger, ignored),
                        on_processed,
                        io=io,
                        write_io=write_io,
                        native=partial(
                            _apply_chosen_one_async, album, chosen[album.id], cfg, tagger, ignored
                        ),
                        selected=True,
                    )
                    if outcome is True:
                        applied += 1
                    elif outcome is not None:
                        failed += 1
                except album_writes.Busy:
                    failed += 1
                finally:
                    # Before the refresh, so the Inbox it prompts no longer
                    # marks this album as waiting its turn.
                    with owner.queue_lock:
                        owner.queue.pop(album.id, None)
            job.closing = _chosen_summary(applied, failed)
        log.info("bulk apply: %d album(s) updated, %d not", applied, failed)
        return ChosenResult(applied=applied, failed=failed)
    finally:
        release_claim()


def release_claim() -> None:
    """Release a selected pass, including one shutdown refused to admit."""
    owner = album_writes.current()
    with owner.queue_lock:
        owner.queue.clear()
    owner.pass_lock.release()


def is_applying() -> bool:
    """Whether a selection, of tag, artwork or artist updates, is being
    applied: the Inbox offers no other while it is, since one would be
    refused."""
    owner = album_writes.current()
    with owner.queue_lock:
        return bool(owner.queue or owner.artwork_queue or owner.lyrics_queue or owner.artist_queue)


def any_queued[T](place: Callable[[T], str | None], items: Iterable[T]) -> bool:
    """Whether any of `items` is in the selection being applied, asked of each
    as its card asks it (`place`, such as `queued`): so a group says it is
    applying only when its own cards are (#1219), not whenever another
    group's selection holds the pass, and agrees with its cards by
    construction."""
    return any(place(item) is not None for item in items)


def queued(album: Album) -> str | None:
    """Where this album stands in the selection being applied: "queued",
    "applying", or None when it is not part of one."""
    owner = album_writes.current()
    with owner.queue_lock:
        return owner.queue.get(album.id)


def artwork_queued(album: Album) -> str | None:
    """`queued`, for a selection of artwork updates (#859)."""
    owner = album_writes.current()
    with owner.queue_lock:
        return owner.artwork_queue.get(album.id)


def lyrics_queued(album: Album) -> str | None:
    owner = album_writes.current()
    with owner.queue_lock:
        return owner.lyrics_queue.get(album.id)


def claim_lyrics(albums: Sequence[Album], chosen: Mapping[str, str]) -> list[Album] | None:
    return _claim_selection(albums, chosen, album_writes.current().lyrics_queue)


def claim_artwork(albums: Sequence[Album], chosen: Mapping[str, str]) -> list[Album] | None:
    """Take the pass for the artwork updates the user selected in the Inbox
    (#859) and mark them queued, or None while another pass is writing, as
    `claim` does for tags. `write_claimed_artwork` must follow."""
    return _claim_selection(albums, chosen, album_writes.current().artwork_queue)


def _claim_selection(
    albums: Sequence[Album], chosen: Mapping[str, str], queue: dict[str, str]
) -> list[Album] | None:
    owner = album_writes.current()
    if not owner.pass_lock.acquire(blocking=False):
        return None
    todo = [a for a in albums if a.id in chosen]
    with owner.queue_lock:
        queue.update({a.id: "queued" for a in todo})
    return todo


async def write_claimed_artwork(
    todo: Sequence[Album],
    chosen: Mapping[str, str],
    cfg: config_mod.Config,
    *,
    io: async_workers.Workers,
    write_io: async_workers.Workers,
    on_processed: Callable[[Album], None] | None = None,
) -> ChosenResult:
    """Write the selected artwork updates `claim_artwork` returned, each
    against the plan its card showed (`chosen`, album id to the scan's
    fingerprint of it), and release the pass.

    The selection is a review, so it is written as the album page's Apply is:
    replacements included, under the artwork store's *no backup, no overwrite*
    rule, and a watched album too, whose watch ends if everything planned is
    written. An album whose plan has moved since is refused rather than written
    under a card that described something else. A failure is reported in
    Activity rather than held: the user is there to try again.

    Await each complete album operation; `on_processed` as for `apply_due`.
    """
    return await _write_selection(
        todo,
        "Applying artwork",
        album_writes.current().artwork_queue,
        release_artwork_claim,
        lambda album: _apply_chosen_artwork_one(album, chosen[album.id], cfg),
        lambda album, jobs: _apply_artwork_async(album, cfg, jobs, fingerprint=chosen[album.id]),
        io=io,
        write_io=write_io,
        on_processed=on_processed,
    )


def _apply_lyrics(
    album: Album,
    fingerprint: str,
    *,
    keep: bool = False,
    automatic: bool = False,
    demo: bool = False,
) -> bool:
    """Under the same album reservation for both selected and unattended cleanup."""
    try:
        if automatic and not demo and not activity_store.persistent():
            raise lyric_choices.Stale("History is unavailable. No files changed.")
        count = lyric_writes.cleanup(album, fingerprint, keep=keep)
    except lyric_choices.Stale as error:
        reason = str(error)
        activity.warning(
            f"Lyrics cleanup skipped — {reason}", album_id=album.id, album_label=album.label
        )
    except Exception as error:
        # Album boundary. One failed file must not stop unrelated albums.
        reason = str(error) or type(error).__name__
        log.exception(
            "Could not update duplicate lyrics for %s", album.path, extra={"_activity": True}
        )
        activity.error(
            f"Lyrics cleanup failed — {reason}", album_id=album.id, album_label=album.label
        )
    else:
        with _held_lock:
            _lyrics_held.pop(album.id, None)
        outcome = "Kept duplicate lyrics" if keep else "Removed duplicate lyrics"
        activity.info(
            f"{outcome} — {count} track{'s' if count != 1 else ''}",
            album_id=album.id,
            album_label=album.label,
        )
        return True
    if automatic:
        with _held_lock:
            _lyrics_held[album.id] = _Held(fingerprint, reason)
    return False


async def write_claimed_lyrics(
    todo: Sequence[Album],
    chosen: Mapping[str, str],
    jobs: background.Jobs,
    *,
    keep: bool,
    timing: Callable[[Album, background.Jobs], Awaitable[bool]] | None = None,
) -> ChosenResult:
    """Share the pass, claims and History boundaries for both kinds of lyrics review."""

    def write(album: Album) -> bool:
        if timing is not None:
            raise RuntimeError("Timing review requires the application job owner")
        return _apply_lyrics(album, chosen[album.id], keep=keep)

    label = "Keeping duplicate lyrics" if keep else "Removing duplicate lyrics"
    if timing is not None:
        label = "Updating lyric timing"
    return await _write_selection(
        todo,
        label,
        album_writes.current().lyrics_queue,
        release_lyrics_claim,
        write,
        timing or (lambda album, owner: owner.write_io.run(partial(write, album))),
        io=jobs.io,
        write_io=jobs.write_io,
    )


async def _write_selection(
    todo: Sequence[Album],
    label: str,
    queue: dict[str, str],
    release: Callable[[], None],
    write: Callable[[Album], bool | str | None],
    native: Callable[[Album, background.Jobs], Awaitable[bool | str | None]],
    *,
    io: async_workers.Workers,
    write_io: async_workers.Workers,
    on_processed: Callable[[Album], None] | None = None,
) -> ChosenResult:
    try:
        applied = failed = 0
        with progress.job(label, total=len(todo)) as job:
            for album in background.items(job.items(todo, lambda a: a.label)):
                owner = album_writes.current()
                with owner.queue_lock:
                    queue[album.id] = "applying"
                try:
                    outcome = await _write_album(
                        album,
                        partial(write, album),
                        on_processed,
                        io=io,
                        write_io=write_io,
                        native=partial(native, album),
                        selected=True,
                    )
                    if outcome is True:
                        applied += 1
                    elif outcome is not None:
                        failed += 1
                except album_writes.Busy:
                    failed += 1
                finally:
                    with owner.queue_lock:
                        queue.pop(album.id, None)
            job.closing = _chosen_summary(applied, failed)
        log.info("%s: %d album(s) updated, %d not", label, applied, failed)
        return ChosenResult(applied=applied, failed=failed)
    finally:
        release()


def release_lyrics_claim() -> None:
    owner = album_writes.current()
    with owner.queue_lock:
        owner.lyrics_queue.clear()
    owner.pass_lock.release()


def release_artwork_claim() -> None:
    owner = album_writes.current()
    with owner.queue_lock:
        owner.artwork_queue.clear()
    owner.pass_lock.release()


@dataclass(frozen=True)
class ChosenArtist:
    """An artist update the user selected in the Inbox (#1078): the file, by
    the key its card named it with, and the token of the update the card
    showed (`artist_updates.Update.token`), which is what they reviewed."""

    file_key: str
    profile: Profile
    token: str

    @property
    def label(self) -> str:
        return self.profile.name or self.profile.path.parent.name


def claim_artists(file_keys: Iterable[str]) -> bool:
    """Take the pass for the artist updates the user selected and mark them
    queued, or False while another pass is writing, as `claim` does for
    albums: the same lock, so one pass runs at a time whatever it writes.
    `write_claimed_artists` must follow."""
    owner = album_writes.current()
    if not owner.pass_lock.acquire(blocking=False):
        return False
    with owner.queue_lock:
        owner.artist_queue.update(dict.fromkeys(file_keys, "queued"))
    return True


async def write_claimed_artists(
    todo: Sequence[ChosenArtist], write: Callable[[ChosenArtist], Awaitable[bool | str | None]]
) -> ChosenResult:
    """Write the artist updates `claim_artists` took, each through `write`,
    and release the pass.

    `write` makes the artist page's check and write for one file (#1054): True
    when written, a reason already reported in Activity when not, None when
    there was nothing left to write. It raises `background.Stopped` once
    shutdown has stopped the artist runtime, which ends the pass between
    artists. The selection is a review, so the apply threshold has no say, and
    a failure is reported rather than held, as for albums.

    The pass awaits each owned write without occupying a worker itself."""
    result = await _write_artist_queue(
        todo,
        write,
        key=lambda c: c.file_key,
        label=lambda c: c.label,
        title="Applying updates",
        summary=_artists_summary,
    )
    log.info("bulk artist apply: %d artist(s) updated, %d not", result.applied, result.failed)
    return result


async def write_folder_fixes(
    todo: Sequence[Proposal], write: Callable[[Proposal], Awaitable[bool | str | None]]
) -> ChosenResult:
    """Only a selection from the Inbox can enter this pass."""

    def summary(applied: int, failed: int) -> str:
        done = f"{applied} folder change{'s' if applied != 1 else ''} applied"
        return f"{done}, {failed} skipped. See Activity." if failed else done

    return await _write_artist_queue(
        todo,
        write,
        key=lambda c: c.value,
        label=lambda c: c.label,
        title="Applying folder changes",
        summary=summary,
    )


async def _write_artist_queue[T](
    todo: Sequence[T],
    write: Callable[[T], Awaitable[bool | str | None]],
    *,
    key: Callable[[T], str],
    label: Callable[[T], str],
    title: str,
    summary: Callable[[int, int], str],
) -> ChosenResult:
    """Write each of `todo`, claimed by `claim_artists`, through `write`, in
    the status bar under `title` with each one's `label`, and release the
    pass. `key` is what its card is queued under."""
    try:
        applied = failed = 0
        with progress.job(title, total=len(todo), batch_refreshes=True) as job:
            for chosen in background.items(job.items(todo, label)):
                owner = album_writes.current()
                with owner.queue_lock:
                    owner.artist_queue[key(chosen)] = "applying"
                try:
                    outcome = await write(chosen)
                except background.Stopped:
                    break
                finally:
                    with owner.queue_lock:
                        owner.artist_queue.pop(key(chosen), None)
                if outcome is True:
                    applied += 1
                elif outcome is not None:
                    failed += 1
            job.closing = summary(applied, failed)
        return ChosenResult(applied=applied, failed=failed)
    finally:
        release_artist_claim()


@dataclass(frozen=True)
class ChosenNfo:
    """An artist to have an NFO created: one the user selected in the Inbox
    (#1186), or one the pass creates without asking (#1381). By page key, with
    the token of the folder its card showed (`artists.NfoToCreate.token`),
    since that's where they agreed to."""

    key: str
    label: str
    token: str

    @property
    def queue_key(self) -> str:
        return nfo_queue_key(self.key)


def nfo_queue_key(key: str) -> str:
    """Where an artist's NFO to create waits in the artist queue: beside the
    files whose updates are applied, under a key no file has."""
    return f"create:{key}"


async def create_claimed_nfos(
    todo: Sequence[ChosenNfo], create: Callable[[ChosenNfo], Awaitable[bool | str | None]]
) -> ChosenResult:
    """Create the NFOs `claim_artists` took (#1186), each through `create`,
    and release the pass, as `write_claimed_artists` writes updates: `create`
    says True when created, a reason already in Activity when not."""
    result = await _write_artist_queue(
        todo,
        create,
        key=lambda c: c.queue_key,
        label=lambda c: c.label,
        title="Creating artist NFOs",
        summary=_created_summary,
    )
    log.info("bulk NFO create: %d created, %d not", result.applied, result.failed)
    return result


def _created_summary(created: int, failed: int) -> str:
    if not created and not failed:
        return "Nothing created"
    done = f"{created} artist NFO created" if created == 1 else f"{created} artist NFOs created"
    return f"{done}, {failed} couldn't be: see Activity" if failed else done


def nfo_queued(key: str) -> str | None:
    """`queued`, for the card of an artist whose NFO is to be created."""
    return artist_queued(nfo_queue_key(key))


def release_artist_claim() -> None:
    """Release a selection of artist updates, including one shutdown refused
    to admit."""
    owner = album_writes.current()
    with owner.queue_lock:
        owner.artist_queue.clear()
    owner.pass_lock.release()


def artist_queued(file_key: str) -> str | None:
    """`queued`, for an artist update's card (#1078), by its file key."""
    owner = album_writes.current()
    with owner.queue_lock:
        return owner.artist_queue.get(file_key)


def _artists_summary(applied: int, failed: int) -> str:
    if not applied and not failed:
        return "Nothing to apply: already up to date"
    done = f"{applied} artist updated" if applied == 1 else f"{applied} artists updated"
    return f"{done}, {failed} couldn't be: see Activity" if failed else done


def _apply_chosen_artwork_one(
    album: Album, fingerprint: str, cfg: config_mod.Config, *, reads: caa_cache.Reads | None = None
) -> bool | str | None:
    """True when written; a reason, already reported, when not; None when there
    was nothing left to write."""

    def refuse(reason: str) -> str:
        activity.warning(
            f"Artwork not applied: {reason}", album_id=album.id, album_label=album.label
        )
        return reason

    if not _same_sidecars(album):
        return refuse("The album changed after it was selected")
    sc = album.sidecar
    mbid = sc.mb_release_id if sc else None
    # Rebuilt from the files and folder cover as they are now, and written only
    # if that is still what the card showed. The scan's plan is built from the
    # same cache, so the files are the only judge needed.
    album = replace(album, cover_path=cover_art.cached_cover(album.path))
    view = album_artwork.view(
        album,
        caa_cache.stored(mbid, reads=reads) if mbid else None,
        album_artwork.archive_image(mbid, reads=reads),
        folder_cover=cfg.tagging.folder_cover,
        reads=reads,
    )
    plan = view.plan
    if plan is None or plan.operation(artwork.Scope.ALL) is None:
        return None  # applied, rejected or caught up since it was selected
    if plan.fingerprint(artwork.Scope.ALL) != fingerprint:
        return refuse("Its artwork changed after it was selected")
    failure: str | None = None
    with activity_store.action():
        try:
            outcome = album_artwork.apply(album, plan, view.choices, reads=reads)
        except tagger_mod.ArtworkChangedError:
            failure = "Its artwork changed before it could be written"
        except Exception as e:
            # Boundary catch, per album: one album that cannot be written must not
            # stop the rest. Loud, with the traceback.
            log.exception("could not apply the selected artwork for %s", album.path)
            failure = f"Couldn't be written: {e}"
    if failure is not None:
        return refuse(failure)
    # A partial write has already named each file it left alone in Activity.
    return True if outcome.changed else "Nothing could be written"


def _chosen_summary(applied: int, failed: int) -> str:
    if not applied and not failed:
        return "Nothing to apply: already up to date"
    done = f"{applied} album updated" if applied == 1 else f"{applied} albums updated"
    return f"{done}, {failed} couldn't be: see Activity" if failed else done


async def _apply_chosen_one_async(
    album: Album,
    version: str | None,
    cfg: config_mod.Config,
    tagger: tagger_mod.Tagger,
    ignored: Mapping[str, activity_store.IgnoredUpdate],
    jobs: background.Jobs,
) -> bool | str | None:
    async def refuse(reason: str) -> str:
        await activity.log_async(
            jobs.store.events, partial(_report, reason, album_id=album.id, album_label=album.label)
        )
        return reason

    if not await jobs.write_io.run(partial(_same_sidecars, album)):
        return await refuse("The album changed after it was selected")
    shown = gardener.waiting_at(album, ignored)
    if shown is None:
        return None
    if album.mb_version != version:
        return await refuse("MusicBrainz changed after it was selected")
    if shown == owned.Significance.STRUCTURE:
        return await refuse("A tracklist change is applied from its page")
    mbid = album.sidecar.mb_release_id if album.sidecar else None
    release = await mb_cache.stored_release_async(mbid, jobs.store) if mbid else None
    if mbid is None or release is None:
        return await refuse("Its MusicBrainz release isn't stored, so it is applied from its page")
    await derived.originals_async(jobs.store)
    assessment = await gardener.refresh_flag_async(album, release, jobs)
    if not assessment.accepted:
        return await refuse("The album changed after it was selected")
    album = assessment.album
    if not album.update_available or album.update_significance is None:
        return None
    if album.mb_version != version:
        return await refuse("MusicBrainz changed after it was selected")
    level = owned.Significance(album.update_significance)
    if owned.ranked(level) > owned.ranked(shown):
        return await refuse(f"Its update now reaches {level.value}")
    failure = await _write_async(
        album,
        mbid,
        release,
        cfg,
        tagger,
        jobs,
        incomplete=album.state == AlbumState.INCOMPLETE or bool(album.included_pregap_count),
        outcome=f"Tag update applied ({level.value})",
        report_failure=True,
    )
    return True if failure is None else failure


def _apply_chosen_one(
    album: Album,
    version: str | None,
    cfg: config_mod.Config,
    tagger: tagger_mod.Tagger,
    ignored: Mapping[str, activity_store.IgnoredUpdate],
) -> bool | str | None:
    """True when written; a reason, already reported, when not; None when there
    was nothing left to write."""

    def refuse(reason: str) -> str:
        _report(reason, album_id=album.id, album_label=album.label)
        return reason

    if not _same_sidecars(album):
        return refuse("The album changed after it was selected")
    shown = gardener.waiting_at(album, ignored)
    if shown is None:
        return None  # applied, ignored or caught up since it was selected
    if album.mb_version != version:
        return refuse("MusicBrainz changed after it was selected")
    if shown == owned.Significance.STRUCTURE:
        return refuse("A tracklist change is applied from its page")
    sc = album.sidecar
    mbid = sc.mb_release_id if sc else None
    release = mb_cache.stored_release(mbid) if mbid else None
    if mbid is None or release is None:
        return refuse("Its MusicBrainz release isn't stored, so it is applied from its page")
    # Re-judged at write time, as the pass above re-judges: the card can be
    # older than the files and the stored release beside it.
    assessment = gardener.refresh_flag(album, release)
    if not assessment.accepted:
        return refuse("The album changed after it was selected")
    album = assessment.album
    if not album.update_available or album.update_significance is None:
        return None
    if album.mb_version != version:
        return refuse("MusicBrainz changed after it was selected")
    level = owned.Significance(album.update_significance)
    if owned.ranked(level) > owned.ranked(shown):
        return refuse(f"Its update now reaches {level.value}")
    failure = _write(
        album,
        mbid,
        release,
        cfg,
        tagger,
        # As the album page's own Apply writes it: a short album in incomplete
        # mode, a counted pregap as present (#242).
        incomplete=album.state == AlbumState.INCOMPLETE or bool(album.included_pregap_count),
        outcome=f"Tag update applied ({level.value})",
        report_failure=True,
    )
    return True if failure is None else failure
