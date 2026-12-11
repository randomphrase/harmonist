"""Per-album reconciliation: derive a sidecar from existing tags + MB lookup.

For an album that's already tagged (has a `MusicBrainz Album Id` atom) but
has no `.harmonist.json` sidecar, reconcile_album decides what `store_url`
to record (if any):

  * If the file's `©cmt` tag contains any `bandcamp.com` URL **and** MB has
    a Bandcamp URL relationship for the release → `store_url` set to MB's
    canonical URL, `bandcamp.item_id=None`. The album shows as NEEDS_SYNC
    until the next sync fills in item_id by matching against the user's
    purchase list.

  * Otherwise → no `store_url`. Album shows as DONE.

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
from dataclasses import replace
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


async def reconcile_album_async(album_dir: Path, jobs: background.Jobs) -> Sidecar | None:
    """Reconcile inside an admitted reservation, awaiting discovery on the loop.

    The final local snapshot check also catches edits by Picard while a lookup
    was waiting. No provider call is made by the bounded sidecar writer.
    """

    def inspect() -> tuple[
        tuple[tuple[Path, int, int, int], ...], Sidecar | None, list[Path], str | None, str | None
    ]:
        stamp = album_writes.snapshot([album_dir])
        existing = sidecar_mod.read(album_dir)
        files = album_files.audio_files(album_dir)
        mbid = _consistent_file_mbid(files) if existing else _read_album_id_and_comment(files)[0]
        return stamp, existing, files, mbid, url_recovery.recover_store_url(album_dir)

    stamp, existing, files, mbid, url = await jobs.write_io.run(inspect)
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
        fields = await jobs.write_io.run(lambda: [formats.read_scan_fields(f) for f in files])
        evidence = barcodes.evidence(fields)
        if evidence is None:
            return None
        results, total = await mb_search.search_barcode_async(evidence)
        album = await jobs.write_io.run(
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
            candidate = await jobs.write_io.run(partial(match.assess_match, album_dir, release))
            result = replace(
                result, mb_match_candidate=replace(candidate, found_by=FoundBy.BARCODE)
            )

    def write() -> Sidecar | None:
        if album_writes.snapshot([album_dir]) != stamp:
            return None
        sidecar_mod.write(album_dir, result)
        return result

    return await jobs.write_io.run(write)


@album_writes.protect("album_dir")
def reconcile_album(
    album_dir: Path,
    *,
    fetch_urls: Callable[[str], list[str]],
    recover_url: Callable[[Path], str | None] = url_recovery.recover_store_url,
) -> Sidecar | None:
    """Inspect the album, write a sidecar, return it. None if nothing to do.

    Two jobs:
      * No sidecar → derive one from the file tags (or recover a Bandcamp URL).
      * Sidecar present but its `mb_release_id` disagrees with a *consistent*
        file MBID → **adopt the file tags** (the user re-tagged in Picard, as we
        ask them to). Otherwise leave an existing sidecar untouched.
    """
    files = album_files.audio_files(album_dir)
    if not files:
        return None

    existing: Sidecar | None = None
    if sidecar_mod.has_sidecar(album_dir):
        try:
            existing = sidecar_mod.read(album_dir)
        except Exception:
            return None  # unreadable sidecar — don't touch it
    if existing is not None:
        # Adopt an external re-tag: the files now carry a different consistent
        # MBID than the sidecar records (the TAGGING-state mismatch). Files win —
        # re-point the sidecar, keeping store_url / item_id (same purchase), and
        # clear the now-stale candidate + expected-track-count. Scoped to a
        # sidecar that HAS an MBID, so a surrendered album (no MBID, but files
        # still carry the old one) is NOT re-promoted.
        file_mbid = _consistent_file_mbid(files)
        if existing.mb_release_id and file_mbid and file_mbid != existing.mb_release_id:
            adopted = replace(
                existing,
                mb_release_id=file_mbid,
                mb_match_candidate=None,
                tagged_at=datetime.now(UTC),
            )
            sidecar_mod.write(album_dir, adopted)
            return adopted
        return None  # sidecar present + consistent (or files untagged) → leave it

    mbid, _comment = _read_album_id_and_comment(files)
    now = datetime.now(UTC)

    if not mbid:
        # No MBID atom — try to recover the Bandcamp store URL from the comment
        # so the album can advance NEW → NEEDS_MBID instead of stalling in NEW.
        return _reconcile_untagged(album_dir, recover_url, now)

    # Derive the store_url EMBEDDED-FIRST (the ©cmt's precise /album/ URL — the
    # actual purchase URL), falling back to an MB url-rel only when there's no
    # precise embedded URL. The MB-first path made one rate-limited MB call PER
    # album (~16 min to reconcile a 960-album library after a nuke); the embedded
    # URL needs no network and is a better match key (it's what the user bought).
    bandcamp_url = store_url_for_tagging(album_dir, mbid, fetch_urls=fetch_urls)
    sc = Sidecar(
        store_url=bandcamp_url,
        mb_release_id=mbid,
        added_at=now,
        tagged_at=now,
    )
    sidecar_mod.write(album_dir, sc)
    return sc


def _reconcile_untagged(
    album_dir: Path, recover_url: Callable[[Path], str | None], now: datetime
) -> Sidecar | None:
    """Adopt an untagged album using a store URL or consistent barcode evidence.

    Returns a Needs MBID sidecar (possibly with a barcode suggestion), or None
    when neither source supplies identity. Discovery failures propagate.
    """
    try:
        recovered = recover_url(album_dir)
    except Exception as e:
        log.warning("URL recovery failed for %s: %s", album_dir, e)
        return None
    if not recovered:
        files = album_files.audio_files(album_dir)
        fields = [formats.read_scan_fields(f) for f in files]
        evidence = barcodes.evidence(fields)
        if evidence is None:
            return None
        results, total = mb_search.search_barcode(evidence)
        # Adoption creates an ordinary Needs MBID album even when discovery is
        # ambiguous/empty. It is not a negative search cache: explicit lookup
        # always searches again. Existing sidecars bypass initial adoption.
        sc = Sidecar(added_at=now)
        album = scanner.build_album(album_dir, files, scanner.AlbumIO(None, fields, None))
        release = mb_search.barcode_suggestion(
            evidence, results, total, origin=provenance.origin(album), track_count=len(files)
        )
        if release is not None:
            sc = replace(
                sc,
                mb_match_candidate=replace(
                    match.assess_match(album_dir, release), found_by=FoundBy.BARCODE
                ),
            )
        if sidecar_mod.has_sidecar(album_dir):
            return None  # a user action adopted the album while the lookup ran
        sidecar_mod.write(album_dir, sc)
        return sc
    sc = Sidecar(
        store_url=recovered,
        mb_release_id=None,  # untagged — lands in NEEDS_MBID, not NEEDS_SYNC
        added_at=now,
    )
    sidecar_mod.write(album_dir, sc)
    return sc


def reconcile_pending(
    album_dirs: list[Path],
    *,
    fetch_urls: Callable[[str], list[str]],
    recover_url: Callable[[Path], str | None] = url_recovery.recover_store_url,
) -> dict[str, int]:
    """Reconcile a batch of album dirs. Returns a stats summary."""
    stats = {"reconciled_bandcamp": 0, "reconciled_manual": 0, "skipped": 0, "errors": 0}
    for d in album_dirs:
        try:
            sc = reconcile_album(d, fetch_urls=fetch_urls, recover_url=recover_url)
        except Exception as e:
            log.warning("reconcile failed for %s: %s", d, e)
            stats["errors"] += 1
            continue
        if sc is None:
            stats["skipped"] += 1
        elif sc.store_url:
            stats["reconciled_bandcamp"] += 1
        else:
            stats["reconciled_manual"] += 1
    return stats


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

    Harmonist asks users to re-tag in Picard, and `reconcile_album` already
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

    The same move the release-changed branch of `reconcile_album` makes, and for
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
