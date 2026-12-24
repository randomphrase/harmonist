"""Library artwork findings and paced, review-only CAA discovery (#269, #276).

Scans retain descriptions, never image bytes. The shared artwork plan judges
those descriptions against the archive observation in memory. Filtering is pure;
only warming and checking read the durable cache, and only checking uses CAA.

Where a finding waits is routed as a tag update's is (#852): an album whose plan
does at least what the user's threshold names waits in the Inbox, and the rest
are found through the Library's Artwork updates filter. Nothing about it is
stored: it is a function of the same plan, rebuilt whenever it is asked.
"""

from __future__ import annotations

import contextlib
import logging
import math
import time
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

from . import (
    activity,
    activity_store,
    album_files,
    artwork,
    artwork_watch,
    background,
    caa_async,
    caa_cache,
    cover_art,
    derived,
    formats,
    mb_cache,
    mb_lookup,
    progress,
    upstream,
)
from .config import ArtworkReviewFrom, GardenerConfig
from .models import Album, AlbumState

log = logging.getLogger(__name__)
TICK = timedelta(minutes=10)
_WINDOW = timedelta(days=1)
_RETRY = timedelta(hours=1)
#: Albums an artwork update can be routed for, as for a tag update: one still in
#: an Inbox state is listed there under its state, which is the next thing to do.
_LIBRARY_STATES = frozenset({AlbumState.COMPLETE, AlbumState.INCOMPLETE})
#: Operations in the order a threshold ranks them, the least an update can do
#: first: an Inbox taking additions takes replacements too.
ORDER: tuple[artwork.Operation, ...] = (artwork.Operation.ADDITION, artwork.Operation.REPLACEMENT)
#: How many albums the pass's digest names one by one, as the tag digest does
#: (#600); past it, one counted line, so a burst cannot bury the feed.
_NAMED_MAX = 5


@dataclass
class _Failures:
    """Worker-local pacing, independent of per-release observations.

    Kept out of Activity (#864): the check changes nothing, retries on its own
    and never gives up, and an archive outage is not the user's to act on, as
    for the album page's own check (`_check_cover_art`). Nothing here is an
    archive answer, and restarting permits another attempt.
    """

    delay: float = 0
    retry_after: float = 0
    count: int = 0

    def failed(self) -> None:
        self.delay = min(max(TICK.total_seconds(), self.delay * 2), _RETRY.total_seconds())
        self.retry_after = time.monotonic() + self.delay
        self.count += 1

    def succeeded(self) -> None:
        if self.count:
            # This one check is evidence of progress, not proof that every
            # release endpoint has recovered.
            log.info("background artwork check succeeded after %d failed checks", self.count)
        self.delay = 0
        self.retry_after = 0
        self.count = 0


@dataclass(frozen=True)
class LocalArtwork:
    """What an album's files carry, for the plan and its download threshold.

    The audio facts are required: the page once built one of these
    without the audio facts, and its threshold downloaded nothing for an album
    the plan could embiggen (#872). mypy now names every construction that
    forgets one."""

    tracks: tuple[tuple[Path, formats.EmbeddedArt | None], ...]
    cover: artwork.FolderCover | None
    unreadable: bool
    #: Every audio file is lossless (`formats.all_lossless`), which lets the
    #: plan embiggen the tracks (#872).
    lossless: bool
    #: The audio files' combined size, from the scan's stat: what lossy
    #: embiggening's growth is measured against (#872).
    audio_bytes: int | None
    #: The initial scan saw embedded covers it left for the tag warm-up.
    pending: bool = False

    @property
    def complete(self) -> bool:
        return not self.pending and not self.unreadable

    @property
    def missing(self) -> bool:
        return self.complete and self.cover is None and not any(a for _, a in self.tracks)

    @property
    def missing_tracks(self) -> bool:
        return self.complete and any(a is None for _, a in self.tracks)

    @property
    def different_tracks(self) -> bool:
        return self.complete and artwork.has_per_track_art(
            a.digest if a else None for _, a in self.tracks
        )

    @property
    def oversize(self) -> bool:
        """Any image a player won't read (#889). Each track's image and the
        folder cover are separate files to a player, so one is enough. Not
        gated on `unreadable` as the others are: a file that can't be read
        hides nothing about an image that was."""
        images = [a for _, a in self.tracks] + [self.cover.image if self.cover else None]
        return any(a is not None and artwork.too_large(a) for a in images)


@dataclass(frozen=True)
class Observation:
    answer: activity_store.CachedCoverArt | None
    image: formats.EmbeddedArt | None


_observed: dict[str, Observation] = {}
_attempted: dict[str, datetime] = {}
_failures = _Failures()
_revision = 0
_policy: Callable[[], artwork.FolderCoverPolicy] = lambda: artwork.FolderCoverPolicy.NEVER
_routing: Callable[[], GardenerConfig] = GardenerConfig


def configure(
    policy: Callable[[], artwork.FolderCoverPolicy],
    routing: Callable[[], GardenerConfig] = GardenerConfig,
) -> None:
    """Read the folder-cover policy and the routing thresholds through these,
    so a Settings save is live on the next check without reconfiguring."""
    global _policy, _routing, _revision, _failures
    _policy = policy
    _routing = routing
    with artwork_watch.observation_lock:
        _observed.clear()
        _attempted.clear()
        _failures = _Failures()
        _revision = 0
        artwork_watch.reset()


def revision() -> int:
    """A changed candidate refreshes an open Library through its status poll."""
    return _revision


def read_local(
    files: Sequence[Path],
    fields: Sequence[formats.ScanFields],
    cover_path: Path | None,
    audio_bytes: int | None,
) -> LocalArtwork:
    """Finish a scan's observation with one folder-image read on a cache miss."""
    unreadable = any(
        f.unreadable or (f.has_cover and f.art is None and not f.art_pending) for f in fields
    )
    cover = None
    if cover_path is not None:
        try:
            data = cover_path.read_bytes()
        except OSError:
            log.exception("could not assess artwork in %s", cover_path)
            unreadable = True
        else:
            cover = artwork.FolderCover(
                name=cover_path.name,
                path=cover_path,
                image=formats.EmbeddedArt.of(
                    data, "image/png" if cover_path.suffix.lower() == ".png" else "image/jpeg"
                ),
                beside=cover_art.covers_beside(cover_path),
            )
    return LocalArtwork(
        tuple((p, f.art) for p, f in zip(files, fields, strict=True) if not f.unreadable),
        cover,
        unreadable,
        formats.all_lossless(f.codec for f in fields),
        audio_bytes,
        pending=any(f.art_pending for f in fields),
    )


def finish_local(album: Album) -> Album:
    """Complete just the skipped tracks, including those on other discs.

    A tag assessment has normally just filled read_tags' file-version cache.
    An unmatched album can still complete without any provider observations.
    """
    local = album.artwork_local
    if local is None or not local.pending:
        return album
    measured: dict[Path, formats.EmbeddedArt] = {}
    for path, signature, fields in album.scanned_audio:
        if not fields.art_pending:
            continue
        try:
            tags = formats.read_tags(path)
            if album_files.signature(path.stat()) != signature:
                # The next scan owns this file. Never combine a new image
                # with the old file's identity or size.
                return album
        except formats.READ_ERRORS:
            log.exception("Could not assess embedded artwork in %s", path)
            continue
        if tags.unreadable or tags.art is None:
            log.warning("Could not read the embedded cover seen at startup in %s", path)
        else:
            measured[path] = tags.art
    return _completed(album, local, measured)


def carry_local(before: Album, album: Album) -> Album:
    """A folder-only rebuild can reuse the initial scan's deferred tag fields.
    Keep measured covers only for the exact same files, even across discs."""
    local = album.artwork_local
    if local is None or not local.pending:
        return album
    known = {(p, stamp): f.art for p, stamp, f in before.scanned_audio}
    measured: dict[Path, formats.EmbeddedArt] = {}
    for path, signature, fields in album.scanned_audio:
        if fields.art_pending:
            image = known.get((path, signature))
            if image is None:
                return album  # The rebuilt-album pass still owes this reading.
            measured[path] = image
    return _completed(album, local, measured)


def _completed(
    album: Album, local: LocalArtwork, measured: dict[Path, formats.EmbeddedArt]
) -> Album:
    unreadable = local.unreadable or any(
        f.art_pending and p not in measured for p, _, f in album.scanned_audio
    )
    return replace(
        album,
        scanned_audio=tuple(
            (p, stamp, f._replace(art=measured.get(p), art_pending=False) if f.art_pending else f)
            for p, stamp, f in album.scanned_audio
        ),
        artwork_local=replace(
            local,
            tracks=tuple((path, measured.get(path, art)) for path, art in local.tracks),
            unreadable=unreadable,
            pending=False,
        ),
    )


def _read_observation(
    mbid: str, reads: caa_cache.Reads
) -> tuple[Observation, tuple[artwork_watch.Image, ...]]:
    answer = caa_cache.stored(mbid, reads=reads)
    front = cover_art.cached_front(mbid)
    observation = Observation(
        answer,
        formats.EmbeddedArt.of(front.data, front.mime) if front is not None else None,
    )
    return observation, artwork_watch.read_observation(mbid, reads)


def _notify_observations() -> None:
    global _revision
    with artwork_watch.observation_lock:
        _revision += 1


def _publish_observation(
    mbid: str,
    observation: Observation,
    watch: tuple[artwork_watch.Image, ...],
    previous: Observation | None,
    watched: tuple[artwork_watch.Image, ...] | None,
) -> bool:
    global _revision
    if _observed.get(mbid) is not previous or artwork_watch._observed.get(mbid) is not watched:
        return False  # Another preparation won while these images were being read.
    answer = observation.answer
    _observed[mbid] = observation
    watch_changed = artwork_watch.publish(mbid, watch, watched)
    changed = (
        watch_changed
        or (previous.image if previous else None) != observation.image
        or (
            bool(previous and previous.answer and previous.answer.from_release_group)
            != bool(answer and answer.from_release_group)
        )
        or (previous.answer.replaced if previous and previous.answer else None)
        != (answer.replaced if answer else None)
    )
    if changed and not progress.defer_refresh(_notify_observations):
        _revision += 1
    return True


async def observe_async(mbid: str, jobs: background.Jobs, *, completing: bool = False) -> None:
    generation = activity_store.generation()
    read = partial(caa_cache.read_async, [mbid], jobs.store)
    # A completed provider observation still owes publication and its Activity
    # outcome. Its job owns storage until that cache-only completion drains.
    while generation == activity_store.generation():
        previous = _observed.get(mbid)
        watched = artwork_watch._observed.get(mbid)
        reads = await read() if completing else await jobs.read(read)
        observation, watch = await jobs.io.run(partial(_read_observation, mbid, reads))
        with artwork_watch.observation_lock:
            if generation != activity_store.generation() or _publish_observation(
                mbid, observation, watch, previous, watched
            ):
                return
        # A racing publication may have read older OR newer evidence. Re-read
        # the cache, so whichever finishes last cannot leave an older answer.


async def warm_async(albums: Sequence[Album], jobs: background.Jobs) -> None:
    """Read each unseen release once. Only show progress when there is work."""
    unread = [
        mbid
        for mbid in dict.fromkeys(a.sidecar.mb_release_id for a in albums if a.sidecar)
        if mbid and mbid not in _observed
    ]
    if not unread:
        return
    generation = activity_store.generation()
    watched = {mbid: artwork_watch._observed.get(mbid) for mbid in unread}
    with progress.job("Reading artwork", total=len(unread), batch_refreshes=True) as job:
        reads = await jobs.read(partial(caa_cache.read_async, unread, jobs.store))
        for mbid in background.items(unread):
            observation, watch = await jobs.io.run(partial(_read_observation, mbid, reads))
            with artwork_watch.observation_lock:
                if activity_store.generation() != generation:
                    return
                _publish_observation(mbid, observation, watch, None, watched[mbid])
            job.advance()


def operation(album: Album) -> artwork.Operation | None:
    """The default review's operation, independent of tag significance/ignores."""
    plan = _plan(album)
    return plan.operation(artwork.Scope.ALL) if plan is not None else None


def _plan(album: Album) -> artwork.ArtworkPlan | None:
    """The default review's plan, from the scan's descriptions and the archive
    observation in memory: no file reads and no requests. Built afresh on each
    call, which costs microseconds per album, so nothing can serve one that a
    rescan, an observation or a setting has since made stale."""
    local = album.artwork_local
    if local is None or not local.complete:
        return None
    sc = album.sidecar
    observed = _observed.get(sc.mb_release_id) if sc and sc.mb_release_id else None
    image = observed.image if observed else None
    own = (
        observed
        and observed.answer
        and observed.answer.has_art
        and not observed.answer.from_release_group
    )
    borrowed = (
        frozenset(b.digest for b in sc.borrowed_artwork if b.release == sc.mb_release_id)
        if sc and own
        else frozenset()
    )
    choices, picks = artwork_watch.proposal(sc, local.tracks, local.cover, _policy())
    return artwork.plan(
        album.path,
        local.tracks,
        local.cover,
        image,
        # A replaced front gives way to whichever front the archive has now,
        # the group's included: unlike a stand-in, it was never this release's
        # to wait for (#886).
        stand_ins=borrowed | _superseded(album),
        choices=choices,
        picks=picks,
        excluded_archive=artwork_watch.excluded(sc, image),
        folder_cover=_policy(),
        lossless=local.lossless,
        audio_bytes=local.audio_bytes,
        # A copy squished to fit holds its original (#888).
        originals=derived.originals(),
    )


def _superseded(album: Album) -> frozenset[str]:
    """What the album carries of a front the archive has since replaced (#886),
    from the observation in memory."""
    local = album.artwork_local
    sc = album.sidecar
    observed = _observed.get(sc.mb_release_id) if sc and sc.mb_release_id else None
    if local is None or observed is None or observed.answer is None:
        return frozenset()
    carried = [a for _, a in local.tracks if a is not None]
    if local.cover is not None:
        carried.append(local.cover.image)
    return artwork.superseded(observed.answer.replaced, carried, originals=derived.originals())


def reviews(op: artwork.Operation, review_from: ArtworkReviewFrom) -> bool:
    """Whether an artwork update doing `op` waits in the Inbox under the
    threshold `review_from` (#852): that operation and every one after it."""
    return review_from != "none" and ORDER.index(op) >= ORDER.index(review_from)


def applies(op: artwork.Operation, apply_up_to: ArtworkReviewFrom) -> bool:
    """Whether an artwork update doing `op` is written without asking (#853):
    that operation and every one before it, never a replacement. The config
    refuses replacement as a threshold, and this refuses it as an operation,
    so nothing written with nobody watching overwrites an image."""
    return (
        apply_up_to != "none"
        and op is not artwork.Operation.REPLACEMENT
        and ORDER.index(op) <= ORDER.index(apply_up_to)
    )


def records(op: artwork.Operation, activity_from: ArtworkReviewFrom) -> bool:
    """Whether a newly found artwork update doing `op` is recorded in the
    Activity feed under the threshold `activity_from` (#1024): that operation
    and every one after it."""
    return activity_from != "none" and ORDER.index(op) >= ORDER.index(activity_from)


def outcome(op: artwork.Operation, routing: GardenerConfig) -> str:
    """Where an artwork update doing `op` goes: "apply", "review" or "library",
    from the same rules the pass and the Inbox follow, for the Settings grid."""
    if applies(op, routing.artwork_apply_up_to):
        return "apply"
    if reviews(op, routing.artwork_review_from):
        return "review"
    return "library"


def waiting(album: Album) -> artwork.Operation | None:
    """A Library album's artwork update, if it has one."""
    return operation(album) if album.state in _LIBRARY_STATES else None


def watched(album: Album) -> bool:
    return artwork_watch.active(album.sidecar) is not None


def routed(
    album: Album, routing: GardenerConfig, held: Callable[[Album], bool] = lambda _: False
) -> bool:
    """Whether this album's artwork update waits in the Inbox (#852).

    One the review threshold takes, less one about to be applied (#853), plus
    one the apply pass had to hold back: the Inbox is where an update Harmonist
    was trusted with and could not write turns up. Any update an album's
    "Better artwork wanted" watch found waits there whatever the thresholds
    say: the watch was a request to be told, and is never applied unattended.
    Without a threshold or a watch, no plan is built, so the defaults cost one
    sidecar look per album.
    """
    is_watched = watched(album)
    if (
        routing.artwork_review_from == "none"
        and routing.artwork_apply_up_to == "none"
        and not is_watched
    ):
        return False
    op = waiting(album)
    if op is None:
        return False
    if is_watched:
        return True
    if applies(op, routing.artwork_apply_up_to):
        return held(album)
    return reviews(op, routing.artwork_review_from)


def for_review(
    albums: Sequence[Album],
    routing: GardenerConfig,
    held: Callable[[Album], bool] = lambda _: False,
) -> list[Album]:
    """The albums whose artwork update waits in the Inbox, by `routed`."""
    return [a for a in albums if routed(a, routing, held)]


def due(
    albums: Sequence[Album], apply_up_to: ArtworkReviewFrom, held: Callable[[Album], bool]
) -> list[Album]:
    """Library albums whose artwork update the apply pass writes (#853): in the
    apply range, not watched, not held. Without a threshold, no plan is built."""
    if apply_up_to == "none":
        return []
    return [
        a
        for a in albums
        if not watched(a)
        and (op := waiting(a)) is not None
        and applies(op, apply_up_to)
        and not held(a)
    ]


def fingerprint(album: Album) -> str | None:
    """What the scan says this album's artwork update would write, as a key a
    held update is kept against: it lapses once the files or the archive's
    answer change the plan."""
    plan = _plan(album)
    return plan.fingerprint(artwork.Scope.ALL) if plan is not None else None


def waiting_by_operation(albums: Sequence[Album]) -> dict[artwork.Operation, int]:
    """How many Library albums have an artwork update doing each operation,
    every operation present: what the Settings page counts beside each row."""
    counts = dict.fromkeys(ORDER, 0)
    for album in albums:
        if (op := waiting(album)) is not None:
            counts[op] += 1
    return counts


@dataclass(frozen=True)
class Proposal:
    """What an album's artwork update would write, as its Inbox card says it."""

    operation: artwork.Operation
    #: The change the card shows, as the two images side by side: what one
    #: target holds now, None for an addition, and what it would hold. A
    #: replacement's when there is one, since that is what the card's group is
    #: about and what someone deciding whether they mind needs to see.
    before: formats.EmbeddedArt | None
    after: formats.EmbeddedArt
    #: How many readable tracks the album has, for "3 of 12 tracks".
    tracks_total: int
    tracks_added: int
    tracks_replaced: int
    #: What it does to the folder cover, if anything, and the file's name.
    cover: artwork.Operation | None
    cover_name: str | None
    #: The plan's fingerprint, which a selection of this card carries (#859):
    #: what the user reviewed, so nothing else is written in its name.
    fingerprint: str
    #: The name the folder cover is renamed to with its image as it is: a
    #: cover named for the other type (#907).
    cover_renamed_to: str | None = None

    @property
    def summary(self) -> str:
        """Which files it writes, short enough for one line of a grid card:
        "Updates all 12 tracks", "Updates 3 of 12 tracks", "Updates cover.jpg
        only", "Updates all 12 tracks and cover.jpg", "Renames cover.jpg to
        cover.png".

        Whether it adds or replaces is the card's group heading, and the images
        beside it say what changes; this is only where. Counted in files, the
        folder cover by name, as the album page counts them.
        """
        n = self.tracks_added + self.tracks_replaced
        total = self.tracks_total
        if not n:
            tracks = None
        elif n == total and total > 1:
            tracks = f"all {total} tracks"
        elif n == total:
            tracks = "1 track"
        else:
            tracks = f"{n} of {total} tracks"
        cover = self.cover_name if self.cover is not None else None
        if cover and self.cover_renamed_to:
            renames = f"{cover} to {self.cover_renamed_to}"
            return f"Updates {tracks} and renames {renames}" if tracks else f"Renames {renames}"
        if tracks and cover:
            return f"Updates {tracks} and {cover}"
        if cover:
            return f"Updates {cover} only"
        return f"Updates {tracks}"

    @property
    def before_facts(self) -> str | None:
        """The facts line the album page's rows give an image, such as
        "1400×1400 · JPEG · 718 KB" (`artwork.describe`)."""
        return artwork.describe(self.before) if self.before is not None else None

    @property
    def after_facts(self) -> str:
        return artwork.describe(self.after)


def proposal(album: Album) -> Proposal | None:
    """`album`'s artwork update for its Inbox card, from the same plan that
    routed it: no file reads and no requests."""
    plan = _plan(album)
    if plan is None:
        return None
    op = plan.operation(artwork.Scope.ALL)
    changes = plan.scoped(artwork.Scope.ALL)
    if op is None or not changes:
        return None
    tracks = [c for c in changes if not c.folder_cover]
    cover = next((c for c in changes if c.folder_cover), None)
    shown = next((c for c in changes if c.operation is artwork.Operation.REPLACEMENT), changes[0])
    # The plan read its before-images off these same descriptions, so a
    # replaced image is always among them.
    before = _carried(album, shown.before) if shown.before is not None else None
    return Proposal(
        operation=op,
        before=before,
        after=plan.image_for(shown).image,
        tracks_total=len(album.artwork_local.tracks) if album.artwork_local else len(tracks),
        tracks_added=sum(1 for c in tracks if c.operation is artwork.Operation.ADDITION),
        tracks_replaced=sum(1 for c in tracks if c.operation is artwork.Operation.REPLACEMENT),
        cover=cover.operation if cover is not None else None,
        cover_name=cover.target.name if cover is not None else None,
        fingerprint=plan.fingerprint(artwork.Scope.ALL),
        cover_renamed_to=cover.rename_to.name
        if cover is not None and cover.rename_only and cover.rename_to
        else None,
    )


def _carried(album: Album, digest: str) -> formats.EmbeddedArt | None:
    """The description of an image the album carries, by digest, from the scan."""
    local = album.artwork_local
    if local is None:
        return None
    carried = [a for _, a in local.tracks if a is not None]
    if local.cover is not None:
        carried.append(local.cover.image)
    return next((a for a in carried if a.digest == digest), None)


def threshold(album: Album) -> int | None:
    """Width a candidate must exceed to be useful; -1 means any image.

    A stand-in gives way regardless of dimensions, and so does a front the
    archive has since replaced (#886). Missing images can also
    take an unmeasurable candidate. Existing embedded art needs enlarging only
    on an album with no folder cover (#872): always if it's lossless, and if
    it's lossy, while that grows it little. The archive's byte size is known
    only once it's fetched, so a lossy album fetches by width like a lossless
    one, and the plan weighs the bytes.
    """
    local = album.artwork_local
    sc = album.sidecar
    borrowed = (
        frozenset(b.digest for b in sc.borrowed_artwork if b.release == sc.mb_release_id)
        if sc
        else frozenset()
    )
    return download_threshold(local, borrowed | _superseded(album))


def download_threshold(local: LocalArtwork | None, borrowed: frozenset[str]) -> int | None:
    """Shared by discovery and the album page: fetch what the plan could use."""
    if local is None:
        return -1
    if not local.complete:
        return None
    carried = {a.digest for _, a in local.tracks if a}
    if local.cover:
        carried.add(local.cover.image.digest)
    if carried & borrowed:
        return -1
    per_track = artwork.has_per_track_art(a.digest if a else None for _, a in local.tracks)
    if local.cover is None:
        if local.missing or _policy() is artwork.FolderCoverPolicy.IF_MISSING:
            return -1
        # The one album whose tracks a larger front can embiggen (#872).
        own = next((a for _, a in local.tracks if a), None)
        if (local.lossless or local.audio_bytes) and not per_track and own and own.size:
            return own.size.width
        return None
    if per_track:
        return None
    size = local.cover.image.size
    return size.width if size else None


def _out_of_step(
    mbid: str,
    group: str | None,
    answer: activity_store.CachedCoverArt,
    reads: caa_cache.Reads | None = None,
) -> list[tuple[str, str]]:
    """The stored listings whose front is not the one the check found (#927).

    The picker offers what a listing names, and After apply what the front
    check found. Each keeps its own date, so a front the check has just found
    can be missing from a listing still fresh by its own. The release's listing
    should name the answer's front unless that came from the group; the
    group's should name it when it did, and nothing when neither has one. A
    listing never stored is not out of step: the album page lists it when the
    album is first shown.
    """
    expected = {("release", mbid): None if answer.from_release_group else answer.image_url}
    if group is not None and (answer.from_release_group or not answer.has_art):
        expected[("release-group", group)] = answer.image_url
    return [
        (kind, key)
        for (kind, key), url in expected.items()
        if (listed := caa_cache.stored_listing(kind, key, reads=reads)) is not None
        and next((c.image_url for c in listed if c.front), None) != url
    ]


def _due(
    albums: Sequence[Album], limit: int | None, reads: caa_cache.Reads | None = None
) -> tuple[dict[str, list[Album]], list[tuple[datetime, str, int | None]]]:
    """Read cache dates and file presence off-loop, retaining the paced slice."""
    now = datetime.now(UTC)
    groups: dict[str, list[Album]] = {}
    for album in albums:
        if (
            (
                album.state in {AlbumState.COMPLETE, AlbumState.INCOMPLETE}
                or artwork_watch.active(album.sidecar)
            )
            and album.sidecar
            and album.sidecar.mb_release_id
        ):
            groups.setdefault(album.sidecar.mb_release_id, []).append(album)
    floor = datetime.min.replace(tzinfo=UTC)
    due: list[tuple[datetime, str, int | None]] = []
    for mbid, copies in groups.items():
        attempted = _attempted.get(mbid)
        if attempted and timedelta(0) <= now - attempted < _RETRY:
            continue
        width = min((w for a in copies if (w := threshold(a)) is not None), default=None)
        watching = any(artwork_watch.active(a.sidecar) for a in copies)
        if caa_cache.front_due(mbid, keep_if_wider_than=width, reads=reads) or (
            watching and artwork_watch.due(mbid, reads=reads)
        ):
            known = caa_cache.stored(mbid, reads=reads)
            due.append((max(known.fetched_at if known else floor, attempted or floor), mbid, width))
    due.sort()
    count = limit if limit is not None else math.ceil(len(due) * TICK / _WINDOW)
    return groups, due[:count]


async def sweep(
    albums: Sequence[Album],
    *,
    archive: caa_async.Archive,
    current: Callable[[Album], Album | None] = lambda a: a,
    limit: int | None = None,
) -> int:
    """Refresh a bounded oldest-first slice on CAA's own clock. Never write music.

    Provider waits yield; cache, image and recording work belongs to the job
    owner's bounded workers. Stop at the first service failure and back off
    across releases. MusicBrainz is read from its cache except when a watch's
    release-group identity needs refilling; its age never gates CAA work.
    """
    if time.monotonic() < _failures.retry_after:
        return 0
    routing = _routing()
    policy = _policy()
    io = archive.jobs.io

    async def due_reads() -> caa_cache.Reads:
        # Ordinary front freshness needs no full release JSON or listings.
        # Only watches need that evidence before selecting the paced slice.
        fronts = await archive.jobs.store.cached_cover_arts(
            (a.sidecar.mb_release_id for a in albums if a.sidecar and a.sidecar.mb_release_id),
        )
        watched = await caa_cache.read_async(
            (
                a.sidecar.mb_release_id
                for a in albums
                if a.sidecar and a.sidecar.mb_release_id and artwork_watch.active(a.sidecar)
            ),
            archive.jobs.store,
        )
        return caa_cache.Reads(fronts, watched.rows)

    reads = await archive.jobs.read(due_reads)
    with derived.using(
        await archive.jobs.read(lambda: derived.originals_async(archive.jobs.store))
    ):
        groups, due = await io.run(partial(_due, albums, limit, reads))
    deadline = time.monotonic() + TICK.total_seconds() / 2
    checked = 0
    found: list[tuple[Album, artwork.Operation]] = []
    for _, mbid, width in background.items(due):
        if time.monotonic() >= deadline:
            break
        _attempted[mbid] = datetime.now(UTC)
        # Judged before anything this check learns reaches the plan, so the
        # digest names only albums whose update this check itself found.
        before = await _before_async(mbid, groups[mbid], routing, reads, archive.jobs)
        release = await mb_cache.stored_release_async(mbid, archive.jobs.store)
        group = (release.get("release-group") or {}).get("id") if release else None
        try:
            if any(artwork_watch.active(a.sidecar) for a in groups[mbid]):
                await artwork_watch.check_async(mbid, archive)
                await artwork_watch.prepare_async(groups[mbid], archive)
            front = await archive.front(
                mbid,
                release_group_mbid=group if isinstance(group, str) else None,
                keep_if_wider_than=width,
            )
            # The picker beside the plan this check changes must offer what
            # it found, so a listing behind it is asked again now (#927).
            listed = await caa_cache.read_async([mbid], archive.jobs.store)
            outdated = _out_of_step(mbid, group if isinstance(group, str) else None, front, listed)
            for kind, key in outdated:
                await archive.listing(kind, key, max_age=caa_cache.FRESH)

            # The check was sized by what the albums carried before it learnt
            # one of those images is a front the archive has replaced (#886).
            # Its successor wins whatever it measures, so it is fetched now,
            # one image, rather than a whole check later.
            await observe_async(mbid, archive.jobs, completing=True)

            def successor(
                mbid: str = mbid,
                width: int | None = width,
                front: activity_store.CachedCoverArt = front,
            ) -> str | None:
                wanted = min(
                    (
                        w
                        for a in groups[mbid]
                        if current(a) is not None and (w := threshold(a)) is not None
                    ),
                    default=None,
                )
                return cover_art.unfetched_winner(mbid, front, wanted) if wanted != width else None

            if url := await io.run(successor):
                await archive.fetch_image(mbid, url)
        except background.Stopped:
            # Finish recording earlier discoveries before the owned pass exits.
            break
        except (cover_art.CoverArtError, mb_lookup.MBError) as error:
            _failures.failed()
            # Every attempt stays in the log. A local cache failure still needs
            # its traceback, even though it also stops this pass.
            if isinstance(error, mb_lookup.MBError):
                reason = upstream.musicbrainz_failure(error)
                trace = None
            else:
                reason = str(error)
                trace = error.exc_info
            await activity.log_async(
                archive.jobs.store.events,
                partial(
                    log.warning,
                    "background artwork check failed for %s: %s. Next check in at least %d minutes",
                    mbid,
                    reason,
                    _failures.delay // 60,
                    exc_info=trace,
                    extra={"_diagnostic": True},
                ),
            )
            break
        await observe_async(mbid, archive.jobs, completing=True)
        _failures.succeeded()
        checked += 1
        # A failed provenance read returns a degraded snapshot without warming
        # the cache. Supply that answer to planning instead of reading SQL here.
        with derived.using(await derived.originals_async(archive.jobs.store)):
            found.extend(
                _found([a for a in groups[mbid] if current(a) is not None], routing, before)
            )

    def record() -> None:
        if _routing() == routing and _policy() == policy:
            _record_digest([(a, op) for a, op in found if current(a) is not None])

    await activity.log_async(archive.jobs.store.events, record)
    return checked


@contextlib.asynccontextmanager
async def recording_async(
    mbid: str, albums: Sequence[Album], jobs: background.Jobs
) -> AsyncIterator[None]:
    """Record only new findings from a successful album-page archive check."""
    routing = _routing()
    reads = await jobs.read(lambda: caa_cache.read_async([mbid], jobs.store))
    before = await _before_async(mbid, albums, routing, reads, jobs)
    yield
    found = await jobs.io.run(lambda: _found(albums, routing, before))
    await activity.log_async(jobs.store.events, partial(_record_digest, found))


@dataclass(frozen=True)
class _Before:
    """What an archive check's albums looked like before it (#1024)."""

    #: The albums whose update was already one Activity records, by `id`.
    waited: frozenset[int]
    #: Whether nothing was stored about the release: then nothing says the
    #: archive changed, and an update found may have waited for years.
    first_look: bool


async def _before_async(
    mbid: str,
    albums: Sequence[Album],
    routing: GardenerConfig,
    reads: caa_cache.Reads,
    jobs: background.Jobs,
) -> _Before:
    with derived.using(await jobs.read(lambda: derived.originals_async(jobs.store))):
        return _Before(
            frozenset(id(a) for a in albums if _recorded(a, routing)),
            caa_cache.stored(mbid, reads=reads) is None,
        )


def _found(
    albums: Sequence[Album], routing: GardenerConfig, before: _Before
) -> list[tuple[Album, artwork.Operation]]:
    """The albums whose artwork update a check found, as news Activity records."""
    if before.first_look:
        return []
    return [
        (a, op)
        for a in albums
        if id(a) not in before.waited and _recorded(a, routing) and (op := waiting(a)) is not None
    ]


def _recorded(album: Album, routing: GardenerConfig) -> bool:
    """Whether this album's artwork update is one the Activity feed records
    when it is found (#1024).

    The Activity threshold takes it, less one in the apply range, which the
    write records. A watched album's is recorded whatever the thresholds say,
    because the watch was a request to be told. Independent of the Inbox
    threshold.
    """
    op = waiting(album)
    if op is None:
        return False
    if watched(album):
        return True
    return records(op, routing.artwork_activity_from) and not applies(
        op, routing.artwork_apply_up_to
    )


def _record_digest(albums: Sequence[tuple[Album, artwork.Operation]]) -> None:
    """Tell the Activity feed which albums this check found an artwork update
    for (#852), as the tag update check does (#274, #600).

    **Only the transition**: an album whose update was already waiting is not
    news when the archive is asked about it again. **From the Activity level**
    (#1024), not the Inbox's: an update left to the Library filter is recorded
    too, since nothing else says when it arrived. **Not a first look**: with
    nothing stored about the release, the update may have waited for years. One
    the startup warm-up rebuilds is not announced either, since it is not new.

    No action scope: nothing was changed, so there is nothing to correlate or
    revert, and the album ids are safe to read because the check writes
    nothing that could move them.
    """
    if len(albums) > _NAMED_MAX:
        activity.record(f"Artwork check: {len(albums)} albums now have an artwork update")
        return
    for album, op in albums:
        activity.record(
            f"Artwork update available from the Cover Art Archive ({op.value})",
            album_id=album.id,
            album_label=album.label,
        )
