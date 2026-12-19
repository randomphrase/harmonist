"""Artwork eligibility decisions; proposals use the ordinary artwork plan (#586)."""

from __future__ import annotations

import threading
from collections.abc import Sequence
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path

from . import (
    activity_store,
    album_writes,
    artwork,
    caa_async,
    caa_cache,
    cover_art,
    derived,
    formats,
    mb_cache,
    mb_lookup,
    sidecar,
)
from .models import Album, ArtworkWatch, Release, Sidecar


@dataclass(frozen=True)
class Image:
    candidate: cover_art.Candidate
    image: formats.EmbeddedArt | None


# Fronts and watched alternatives are published and reset together. File
# readers run outside this lock, including standalone tagging workers.
observation_lock = threading.Lock()
_observed: dict[str, tuple[Image, ...]] = {}


def reset() -> None:
    _observed.clear()


def active(sc: Sidecar | None) -> ArtworkWatch | None:
    watch = sc.artwork_watch if sc else None
    return watch if watch and sc and watch.release == sc.mb_release_id else None


def sources(mbid: str, *, reads: caa_cache.Reads | None = None) -> tuple[tuple[str, str], ...]:
    if reads is None:
        return _sources(mbid, mb_cache.stored_release(mbid))
    cached = reads.rows.get((mbid, mb_cache._key(mb_lookup.RELEASE_INCLUDES)))
    return _sources(mbid, cached.payload if cached is not None else None)


def _sources(mbid: str, release: Release | None) -> tuple[tuple[str, str], ...]:
    group = (release.get("release-group") or {}).get("id") if release else None
    return (("release", mbid),) + ((("release-group", group),) if isinstance(group, str) else ())


def due(mbid: str, *, reads: caa_cache.Reads | None = None) -> bool:
    scope = sources(mbid, reads=reads)
    return len(scope) < 2 or any(
        caa_cache.stored_listing(kind, key, fresh=True, reads=reads) is None for kind, key in scope
    )


def check(mbid: str, *, fresh: bool = False) -> None:
    if len(sources(mbid)) < 2:
        release = mb_cache.fetch_release(mbid, max_age=mb_cache.FRESH)
        if release.get("id") != mbid or len(sources(mbid)) < 2:
            raise mb_lookup.MBError("The watched release or its group changed; refresh its match.")
    for kind, key in sources(mbid):
        caa_cache.listing(kind, key, max_age=caa_cache.FRESH if fresh else None)


async def check_async(mbid: str, archive: caa_async.Archive, *, fresh: bool = False) -> None:
    scope = _sources(mbid, await mb_cache.stored_release_async(mbid, archive.jobs.store))
    if len(scope) < 2:
        release = await archive.jobs.read(
            partial(mb_cache.fetch_release_async, mbid, archive.jobs.store, max_age=mb_cache.FRESH)
        )
        scope = _sources(mbid, await mb_cache.stored_release_async(mbid, archive.jobs.store))
        if release.get("id") != mbid or len(scope) < 2:
            raise mb_lookup.MBError("The watched release or its group changed; refresh its match.")
    for kind, key in scope:
        await archive.listing(kind, key, max_age=caa_cache.FRESH if fresh else None)


def _listed(mbid: str, reads: caa_cache.Reads | None = None) -> tuple[cover_art.Candidate, ...]:
    found: dict[str, cover_art.Candidate] = {}
    for kind, key in sources(mbid, reads=reads):
        for candidate in caa_cache.stored_listing(kind, key, reads=reads) or ():
            found.setdefault(candidate.image_id, candidate)
    return tuple(found.values())


def prepare(albums: Sequence[Album]) -> None:
    """Fetch only as far as the first eligible alternative for each copy.

    Explicit watches allow smaller originals. Cached uploads are shared; no
    sibling browse, measurements, or music writes are needed here.
    """
    for album in albums:
        candidates, carried = _alternatives(album)
        for candidate in candidates:
            original = cover_art.candidate_image(candidate)
            image = formats.EmbeddedArt.of(original.data, original.mime)
            if image.digest not in carried:
                break


def _alternatives(
    album: Album, reads: caa_cache.Reads | None = None
) -> tuple[tuple[cover_art.Candidate, ...], set[str]]:
    watch = active(album.sidecar)
    local = album.artwork_local
    if watch is None or album.sidecar is None or local is None or local.unreadable:
        return (), set()
    carried = {a.digest for _, a in local.tracks if a}
    if local.cover:
        carried.add(local.cover.image.digest)
    return (
        tuple(
            c
            for c in _listed(watch.release, reads)
            if c.front and c.image_id not in album.sidecar.artwork_rejected
        ),
        derived.carried(carried),
    )


async def prepare_async(albums: Sequence[Album], archive: caa_async.Archive) -> None:
    reads = await archive.jobs.read(
        lambda: caa_cache.read_async(
            (watch.release for a in albums if (watch := active(a.sidecar))), archive.jobs.store
        )
    )
    for album in albums:
        candidates, carried = await archive.jobs.io.run(partial(_alternatives, album, reads))
        for candidate in candidates:
            original = await archive.candidate_image(candidate)
            image = await archive.jobs.io.run(
                partial(formats.EmbeddedArt.of, original.data, original.mime)
            )
            if image.digest not in carried:
                break


def observe(mbid: str) -> bool:
    """Warm descriptions for pure Library filtering; no network."""
    generation = activity_store.generation()
    previous = _observed.get(mbid)
    observed = read_observation(mbid)
    with observation_lock:
        if generation != activity_store.generation():
            return False
        return publish(mbid, observed, previous)


def read_observation(mbid: str, reads: caa_cache.Reads | None = None) -> tuple[Image, ...]:
    """Describe cached bytes separately from publishing them."""
    answer = caa_cache.stored(mbid, reads=reads)
    result = []
    for candidate in _listed(mbid, reads):
        original = cover_art.cached_candidate_image(candidate.image_id)
        if original is None and answer and answer.image_url == candidate.image_url:
            original = cover_art.cached_front(mbid)
        result.append(
            Image(
                candidate,
                formats.EmbeddedArt.of(original.data, original.mime) if original else None,
            )
        )
    return tuple(result)


def publish(mbid: str, observed: tuple[Image, ...], previous: tuple[Image, ...] | None) -> bool:
    if _observed.get(mbid) is not previous:
        return False
    _observed[mbid] = observed
    return observed != previous


def excluded(sc: Sidecar | None, image: formats.EmbeddedArt | None) -> bool:
    return bool(
        sc
        and image
        and any(
            i.candidate.image_id in sc.artwork_rejected
            and i.image
            and i.image.digest == image.digest
            for i in _observed.get(sc.mb_release_id or "", ())
        )
    )


def proposal(
    sc: Sidecar | None,
    tracks: Sequence[tuple[Path, formats.EmbeddedArt | None]],
    cover: artwork.FolderCover | None,
    folder_cover: artwork.FolderCoverPolicy,
) -> tuple[dict[str, str], dict[str, formats.EmbeddedArt]]:
    """A review proposal, never permission for an unattended write."""
    watch = active(sc)
    if watch is None or sc is None:
        return {}, {}
    carried = {a.digest for _, a in tracks if a}
    if cover:
        carried.add(cover.image.digest)
    # A squished copy of an image is that image (#888).
    carried = derived.carried(carried)
    for item in _observed.get(watch.release, ()):
        image = item.image
        candidate = item.candidate
        if (
            not candidate.front
            or candidate.image_id in sc.artwork_rejected
            or image is None
            or image.digest in carried
        ):
            continue
        choices = (
            {}
            if artwork.has_per_track_art(a.digest if a else None for _, a in tracks)
            else {a.digest if a else artwork.GAP: candidate.image_id for _, a in tracks}
        )
        if cover is not None or folder_cover is artwork.FolderCoverPolicy.IF_MISSING:
            choices[artwork.COVER] = candidate.image_id
        return choices, {candidate.image_id: image}
    return {}, {}


@album_writes.protect("album")
def save(album: Album, watch: ArtworkWatch | None) -> bool:
    changed = False
    mbid = album.sidecar.mb_release_id if album.sidecar else None
    for folder in album.folders or [album.path]:
        sc = sidecar.read(folder)
        if sc is None or sc.mb_release_id != mbid:
            raise ValueError(
                "The album's release changed; reload before changing its artwork watch."
            )
        if sc.artwork_watch != watch:
            sidecar.write(folder, replace(sc, artwork_watch=watch))
            changed = True
    return changed


@album_writes.protect("album")
def reject(album: Album, image_id: str, rejected: bool) -> bool:
    changed = False
    for folder in album.folders or [album.path]:
        sc = sidecar.read(folder)
        if sc is None:
            raise ValueError("The album changed; reload before changing its artwork choices.")
        ids = (
            tuple(dict.fromkeys((*sc.artwork_rejected, image_id)))
            if rejected
            else tuple(i for i in sc.artwork_rejected if i != image_id)
        )
        if ids != sc.artwork_rejected:
            sidecar.write(folder, replace(sc, artwork_rejected=ids))
            changed = True
    return changed
