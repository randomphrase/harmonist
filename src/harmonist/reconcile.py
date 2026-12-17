"""Per-album reconciliation: derive a sidecar from existing tags + MB lookup.

For an album with a `MusicBrainz Album Id` atom but no sidecar,
`reconcile_album_async` adopts the tagged release. A precise embedded Bandcamp
URL is already purchase evidence; an artist-root URL can be refined by the
release's MusicBrainz relationships. If that optional lookup fails or has no
Bandcamp URL, the embedded artist-root URL remains. Without embedded Bandcamp
evidence, the album is adopted as a manual release without a store link.

If the album has **no** MBID atom (e.g. a Bandcamp download added by hand,
never run through Picard), we instead try to recover its Bandcamp store URL
from the `©cmt` comment. On success we write a sidecar with that `store_url`
and no MBID, so the album advances NEW → NEEDS_MBID (then, once tagged,
NEEDS_SYNC picks up its Bandcamp item_id). Without this an untagged download
would sit in NEW forever, or tag straight to COMPLETE and never sync.

When no store URL is embedded, consistent UPC/barcode tags
permit a bounded MusicBrainz search. A unique result is a review suggestion,
never an automatic tag; an empty or ambiguous result still adopts the folder
into Needs MBID with an explicit barcode lookup available.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

from . import (
    activity,
    album_files,
    album_writes,
    background,
    barcodes,
    formats,
    match,
    mb_cache,
    mb_lookup,
    mb_search,
    provenance,
    scanner,
    url_recovery,
)
from . import sidecar as sidecar_mod
from .models import Album, FoundBy, Sidecar, is_bandcamp_url

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Reconciliation:
    """A proposed sidecar and the local inputs it was derived from."""

    album_dir: Path
    stamp: tuple[tuple[Path, int, int, int], ...]
    result: Sidecar

    def apply(self) -> Sidecar | None:
        """Recheck under the folder reservation, including edits made during discovery."""
        if album_writes.snapshot([self.album_dir]) != self.stamp:
            return None
        sidecar_mod.write(self.album_dir, self.result)
        return self.result


async def reconcile_album_async(album_dir: Path, jobs: background.Jobs) -> Sidecar | None:
    """Complete an explicit Reconcile already accepted by the album page."""
    plan = await prepare_album_async(album_dir, jobs)
    return await jobs.write_io.run(plan.apply) if plan is not None else None


async def prepare_album_async(album_dir: Path, jobs: background.Jobs) -> Reconciliation | None:
    """Discover a change before the background pass takes write capacity (#1226).

    Existing sidecars change only when a consistent file MBID differs from the
    recorded release: an external re-tag wins, while a surrendered release is
    never re-promoted. New sidecars come from tagged releases, embedded purchase
    URLs, or barcode evidence; audio files are never changed here.

    An explicit Reconcile is already admitted and uses its dedicated file pool.
    """
    io = jobs.write_io if album_writes.executing() else jobs.io

    def inspect() -> tuple[
        tuple[tuple[Path, int, int, int], ...], Sidecar | None, list[Path], str | None, str | None
    ]:
        stamp = album_writes.snapshot([album_dir])
        existing = sidecar_mod.read(album_dir)
        files = album_files.audio_files(album_dir)
        mbid = _consistent_file_mbid(files) if existing else _read_album_id_and_comment(files)[0]
        return stamp, existing, files, mbid, url_recovery.recover_store_url(album_dir)

    stamp, existing, files, mbid, url = await io.run(inspect)
    if not files:
        return None
    now = datetime.now(UTC)
    if existing is not None:
        if not existing.mb_release_id or not mbid or mbid == existing.mb_release_id:
            return None
        result = replace(existing, mb_release_id=mbid, mb_match_candidate=None, tagged_at=now)
    elif mbid:
        if url and "/album/" not in url and "/track/" not in url:
            try:
                urls = await mb_cache.fetch_release_urls_async(mbid, jobs.store)
            except mb_lookup.MBError as error:
                # Embedded purchase evidence still permits adoption; the
                # optional canonical URL can be resolved by a later sync.
                await activity.log_async(
                    jobs.store.events,
                    partial(log.warning, "MB url-rels lookup failed for %s", mbid, exc_info=error),
                )
            else:
                url = next((candidate for candidate in urls if is_bandcamp_url(candidate)), url)
        result = Sidecar(store_url=url, mb_release_id=mbid, added_at=now, tagged_at=now)
    elif url:
        result = Sidecar(store_url=url, added_at=now)
    else:
        fields = await io.run(lambda: [formats.read_scan_fields(f) for f in files])
        evidence = barcodes.evidence(fields)
        if evidence is None:
            return None
        results, total = await mb_search.search_barcode_async(evidence)
        album = await io.run(
            partial(scanner.build_album, album_dir, files, scanner.AlbumIO(None, fields, None))
        )
        release = await mb_search.barcode_suggestion_async(
            evidence,
            results,
            total,
            origin=provenance.origin(album),
            track_count=len(files),
            store=jobs.store,
        )
        result = Sidecar(added_at=now)
        if release is not None:
            candidate = await io.run(partial(match.assess_match, album_dir, release))
            result = replace(
                result, mb_match_candidate=replace(candidate, found_by=FoundBy.BARCODE)
            )

    return Reconciliation(album_dir, stamp, result)


def _consistent_file_mbid(files: list[Path]) -> str | None:
    """The single MB Album Id shared by all tagged files, or None if no file is
    tagged or they disagree (we don't pick a winner among inconsistent tags —
    those are surfaced as INCONSISTENT for the user to split into folders)."""
    ids = {mid for f in files if (mid := formats.read_album_id(f))}
    return next(iter(ids)) if len(ids) == 1 else None


def _read_album_id_and_comment(files: list[Path]) -> tuple[str | None, str]:
    """Return (mbid, comment) from the first file that has an MBID atom."""
    for f in files:
        mbid = formats.read_album_id(f)
        if mbid:
            return mbid, formats.read_comment(f) or ""
    return None, ""


def store_url_for_tagging(
    album_dir: Path,
    mbid: str,
    *,
    fetch_urls: Callable[[str], list[str]],
) -> str | None:
    """The best deterministic Bandcamp store URL for an album being tagged to
    `mbid`, or None — used at tag time so a manually-assigned download reaches
    Needs Link (not Complete) when it's a Bandcamp purchase.

    No guessing, three sources in preference order (precise first):
      1. The fully-formed `/album/` (or `/track/`) URL embedded in the file's
         `©cmt` — the actual purchase URL.
      2. MB's canonical Bandcamp URL for the release (a precise `/album/` URL).
      3. Last resort: the artist-root Bandcamp URL from the `©cmt` (e.g.
         `artist.bandcamp.com`) as a placeholder — enough to mark the album a
         Bandcamp purchase; the sync then links it to a purchase by title.

    Everything is gated by Bandcamp evidence in the `©cmt`: with no Bandcamp URL
    in the comment at all, returns None (a CD rip stays Complete, not Needs Link).
    """
    files = album_files.audio_files(album_dir)
    if not files:
        return None
    comment = formats.read_comment(files[0]) or ""
    url = url_recovery.extract_bandcamp_url(comment)
    if url is None:
        # No Bandcamp evidence → not treated as a Bandcamp purchase (→ Complete,
        # not Needs Link). Observability: when there IS a comment but no
        # bandcamp.com URL (e.g. "Visit https://3six.net", or a Picard-stripped
        # tag), log it so a genuinely-purchased album silently landing in Library
        # is explainable from the logs — the fuzzy potential-download match is the
        # recovery path for these. Empty comments (plain CD rips) aren't logged.
        if comment.strip():
            log.info(
                'no Bandcamp store URL for "%s": ©cmt has no bandcamp.com URL: %r',
                album_dir.name,
                comment[:160],
            )
        return None
    # 1. A precise release URL embedded in the comment is the real purchase URL.
    if "/album/" in url or "/track/" in url:
        return url
    # 2. Otherwise prefer MB's canonical /album/ URL when it has one.
    if mb_url := matching_bandcamp_url(mbid, comment, fetch_urls):
        return mb_url
    # 3. Fall back to the artist-root URL as a placeholder (→ title-linked on sync).
    return url


def matching_bandcamp_url(
    mbid: str,
    comment: str,
    fetch_urls: Callable[[str], list[str]],
) -> str | None:
    """Return MB's canonical Bandcamp URL for the release, or None.

    Requires BOTH:
      - The file's ©cmt tag mentions a bandcamp.com URL (evidence of purchase).
      - MB has at least one Bandcamp URL relationship for the release.

    Used as the fallback when no fully-formed Bandcamp URL is embedded in the
    comment; the recorded URL is MB's canonical one.
    """
    if url_recovery.extract_bandcamp_url(comment) is None:
        return None
    try:
        urls = fetch_urls(mbid)
    except Exception as e:
        log.warning("MB url-rels lookup failed for %s: %s", mbid, e)
        return None
    for url in urls:
        if is_bandcamp_url(url):
            return url
    return None


# ---------------------------------------------------------------------------
# Video-only media: the one release fact the files cannot carry (#206)
# ---------------------------------------------------------------------------


def needs_video_media(album: Album) -> bool:
    """True when this album is missing a whole medium and nobody has asked
    MusicBrainz what was on it.

    Bounded by exactly the albums the answer changes — an album whose media are
    all present never needs it, which is nearly all of them. That is what makes
    the lookup affordable where #187's per-album backfill was not.
    """
    sc = album.sidecar
    return bool(
        album.absent_media
        and sc is not None
        and sc.mb_release_id is not None
        and sc.video_media is None
    )


@album_writes.protect("album_dir")
def record_video_media(
    album_dir: Path,
    *,
    fetch_video_media: Callable[[str], tuple[int, ...]],
) -> tuple[int, ...] | None:
    """Ask MusicBrainz which of the release's media are video-only, and record it.

    Returns what was recorded, or None when there was nothing to do. Raises
    whatever the lookup raises — a failed request must not be written down as
    "none of them are video", which would silently mark the album incomplete
    forever on evidence that was never gathered.

    Re-reads the sidecar rather than trusting the caller's snapshot: a scan is
    minutes old on a large library, and a tag or a re-match in between would
    make this write clobber a newer one.
    """
    sc = sidecar_mod.read(album_dir)
    if sc is None or sc.mb_release_id is None or sc.video_media is not None:
        return None
    positions = fetch_video_media(sc.mb_release_id)
    sidecar_mod.write(album_dir, replace(sc, video_media=positions))
    return positions


# ---------------------------------------------------------------------------
# Re-tags done outside Harmonist (#220)
# ---------------------------------------------------------------------------

#: How far a file's mtime may lead `tagged_at` before it counts as a separate
#: event. Harmonist writes the files and then the sidecar, so its own tagging
#: always leaves the sidecar a shade newer — but a filesystem with coarse
#: timestamps, or a slow network mount, can invert that by a hair.
RETAG_MARGIN = timedelta(seconds=5)


def looks_externally_retagged(album: Album) -> bool:
    """True when this album's files were written after Harmonist last tagged it.

    Harmonist asks users to re-tag in Picard, and `reconcile_album_async` already
    adopts one — but only when the RELEASE changes, which is the rarer case. A
    re-tag that keeps the release and corrects everything else (disc numbers,
    titles, totals) left the album deriving COMPLETE, reconcile never looking at
    it, and the change passing in silence (#220).

    Cheap: both sides are already in hand — the mtimes from the scan's own stat
    calls, and `tagged_at` from the sidecar.
    """
    sc = album.sidecar
    return bool(
        sc is not None
        and sc.mb_release_id is not None
        and sc.tagged_at is not None
        and album.files_written_at is not None
        and album.files_written_at > sc.tagged_at + RETAG_MARGIN
    )


@album_writes.protect("album_dir")
def adopt_external_retag(album_dir: Path, written_at: datetime) -> bool:
    """Bring `tagged_at` up to date with the tags actually on disk. True if written.

    The same move the release-changed branch of `reconcile_album_async` makes, and for
    the same reason: the files won, so the sidecar follows them. Only `tagged_at`
    moves — the album's identity, its store link and every decision recorded
    about it are untouched, because a re-tag changed none of those.

    This is also what stops the notice repeating: once `tagged_at` describes the
    tags on disk, the album no longer looks externally re-tagged.
    """
    sc = sidecar_mod.read(album_dir)
    if sc is None or sc.tagged_at is None or sc.tagged_at >= written_at:
        return False
    sidecar_mod.write(album_dir, replace(sc, tagged_at=written_at))
    return True
