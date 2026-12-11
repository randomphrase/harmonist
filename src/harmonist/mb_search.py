"""MB name-based search — used as a manual-ingest helper only.

The primary lookup path for Bandcamp albums is `mb_lookup.lookup_by_bandcamp_url`
(exact, by URL relationship). This module is the fallback for non-Bandcamp
ingests, where the user has artist + title text and we surface candidate
releases for them to pick from.
"""

from __future__ import annotations

import logging
import re
from datetime import timedelta
from typing import Any

from harmonist import mb_client

from . import barcodes, mb_cache, mb_lookup, mb_tracks
from .job_store import JobStore
from .models import Release, host_is
from .provenance import Origin

log = logging.getLogger(__name__)

# Enrich only a handful of barcode hits; larger sets remain manual choices.
MAX_BARCODE_CANDIDATES = 5


class MBSearchError(Exception):
    pass


def matches_barcode(release: Release, evidence: barcodes.Evidence) -> bool:
    """Verify the identifier only; names and medium format are review evidence."""
    expected = barcodes.normalise(evidence.barcode)
    return expected is not None and barcodes.normalise(release.get("barcode") or "") == expected


def search_barcode(evidence: barcodes.Evidence) -> tuple[list[dict[str, Any]], int]:
    """One bounded, uncached search; verify barcodes instead of trusting score.

    Query every equivalent spelling. A truncated answer cannot prove uniqueness;
    its total remains the unfiltered count so callers offer choices instead.
    """
    spellings = barcodes.variants(evidence.barcode)
    if not spellings:
        return [], 0
    query = "barcode:(" + " OR ".join(spellings) + ")"
    try:
        response = mb_client.search_releases(query=query, limit=100)
    except (
        mb_client.NetworkError,
        mb_client.ResponseError,
        mb_client.AuthenticationError,
    ) as exc:
        raise MBSearchError(f"MusicBrainz barcode lookup failed: {exc}") from exc
    return _barcode_results(response, evidence)


async def search_barcode_async(evidence: barcodes.Evidence) -> tuple[list[dict[str, Any]], int]:
    spellings = barcodes.variants(evidence.barcode)
    if not spellings:
        return [], 0
    try:
        response = await mb_client.search_releases_async(
            query="barcode:(" + " OR ".join(spellings) + ")", limit=100
        )
    except (mb_client.NetworkError, mb_client.ResponseError) as exc:
        raise MBSearchError(f"MusicBrainz barcode lookup failed: {exc}") from exc
    return _barcode_results(response, evidence)


def _barcode_results(
    response: dict[str, Any], evidence: barcodes.Evidence
) -> tuple[list[dict[str, Any]], int]:
    releases = response.get("release-list", [])
    total = int(response["release-count"])
    results: dict[str, dict[str, Any]] = {}
    for release in releases:
        if matches_barcode(release, evidence):
            results[release["id"]] = mb_lookup.release_summary(release)
    return list(results.values()), total if total > len(releases) else len(results)


def search_disc_id(disc_id: str) -> tuple[list[dict[str, Any]], int]:
    """The releases this exact disc ID is attached to (#984): one uncached request.

    No table of contents goes with it, because that turns a miss into
    MusicBrainz's fuzzy match on track lengths. A 404 is the ordinary answer for
    a disc nobody has submitted, so it is an empty result rather than a failure.
    """
    try:
        response = mb_client.get_releases_by_discid(
            disc_id, includes=["artist-credits", "labels"], cdstubs=False
        )
    except (
        mb_client.NetworkError,
        mb_client.ResponseError,
        mb_client.AuthenticationError,
    ) as exc:
        if isinstance(exc, mb_client.ResponseError) and mb_lookup._is_not_found(exc):
            return [], 0
        raise MBSearchError(f"MusicBrainz disc ID lookup failed: {exc}") from exc
    releases = response["disc"]["release-list"]
    return [mb_lookup.release_summary(release) for release in releases], len(releases)


def barcode_suggestion(
    evidence: barcodes.Evidence,
    results: list[dict[str, Any]],
    total: int,
    *,
    origin: Origin,
    track_count: int,
    max_age: timedelta | None = None,
) -> Release | None:
    """A unique barcode hit, or one compatible Qobuz-linked hit, for review.

    Origin narrows only a complete result set. Missing relationships are not
    proof against another edition, so this never authorizes automatic tagging.
    Fetch every candidate before choosing: a failed fetch cannot vote against
    it. Duration confidence remains the caller's ordinary match assessment.
    """
    if not results or total != len(results):
        return None
    narrow = len(results) > 1
    if narrow and (origin is not Origin.QOBUZ or len(results) > MAX_BARCODE_CANDIDATES):
        return None
    candidates: dict[str, Release] = {}
    for result in results:
        release = mb_cache.fetch_release(result["id"], max_age=max_age)
        if not matches_barcode(release, evidence):
            raise MBSearchError("Release metadata changed since the barcode search")
        # A pending merge can make two search hits resolve to the same release.
        candidates[release["id"]] = release
    if narrow:
        candidates = {
            mbid: release
            for mbid, release in candidates.items()
            if _qobuz_compatible(release, track_count)
        }
    return next(iter(candidates.values())) if len(candidates) == 1 else None


async def search_disc_id_async(disc_id: str) -> tuple[list[dict[str, Any]], int]:
    try:
        response = await mb_client.get_releases_by_discid_async(
            disc_id, includes=["artist-credits", "labels"], cdstubs=False
        )
    except mb_client.NotFoundError:
        return [], 0  # An ID nobody submitted is an ordinary, uncached miss.
    except (mb_client.NetworkError, mb_client.ResponseError) as exc:
        raise MBSearchError(f"MusicBrainz disc ID lookup failed: {exc}") from exc
    releases = response["disc"]["release-list"]
    return [mb_lookup.release_summary(release) for release in releases], len(releases)


async def barcode_suggestion_async(
    evidence: barcodes.Evidence,
    results: list[dict[str, Any]],
    total: int,
    *,
    origin: Origin,
    track_count: int,
    store: JobStore,
    max_age: timedelta | None = None,
) -> Release | None:
    if not results or total != len(results):
        return None
    narrow = len(results) > 1
    if narrow and (origin is not Origin.QOBUZ or len(results) > MAX_BARCODE_CANDIDATES):
        return None
    candidates: dict[str, Release] = {}
    for result in results:
        release = await mb_cache.fetch_release_async(result["id"], store, max_age=max_age)
        if not matches_barcode(release, evidence):
            raise MBSearchError("Release metadata changed since the barcode search")
        candidates[release["id"]] = release
    if narrow:
        candidates = {
            mbid: release
            for mbid, release in candidates.items()
            if _qobuz_compatible(release, track_count)
        }
    return next(iter(candidates.values())) if len(candidates) == 1 else None


def _qobuz_compatible(release: Release, track_count: int) -> bool:
    media = release.get("medium-list") or []
    return (
        bool(media)
        and all(medium.get("format") == "Digital Media" for medium in media)
        and sum(mb_tracks.track_total(medium) for medium in media) == track_count
        and any(
            relation.get("type") in {"purchase for download", "streaming", "free streaming"}
            and host_is(relation.get("target"), "qobuz.com")
            for relation in release.get("url-relation-list") or []
        )
    )


def release_query(artist: str, title: str) -> str:
    """The Lucene query for `artist` + `title`; empty when both are blank."""
    parts = []
    if artist := (artist or "").strip():
        parts.append(f'artist:"{_escape(artist)}"')
    if title := (title or "").strip():
        parts.append(f'release:"{_escape(title)}"')
    return " AND ".join(parts)


def search_releases(artist: str, title: str, limit: int = 10) -> tuple[list[dict[str, Any]], int]:
    """Search MB for releases matching `artist` + `title`.

    Returns up to `limit` dicts with the fields the manual-ingest UI needs —
    id, title, artist, date, country, status, track_count, label,
    catalog_number — and MB's count of every match, so a caller can tell
    when the page was truncated.
    """
    query = release_query(artist, title)
    if not query:
        return [], 0

    try:
        result = mb_client.search_releases(query=query, limit=limit)
    except (
        mb_client.NetworkError,
        mb_client.ResponseError,
        mb_client.AuthenticationError,
    ) as e:
        raise MBSearchError(f"MB search failed: {e}") from e

    return _release_results(result)


async def search_releases_async(
    artist: str, title: str, limit: int = 10
) -> tuple[list[dict[str, Any]], int]:
    query = release_query(artist, title)
    if not query:
        return [], 0
    try:
        result = await mb_client.search_releases_async(query=query, limit=limit)
    except (mb_client.NetworkError, mb_client.ResponseError) as exc:
        raise MBSearchError(f"MB search failed: {exc}") from exc
    return _release_results(result)


def _release_results(result: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    out: list[dict[str, Any]] = []
    for rel in result.get("release-list", []):
        out.append(
            {
                "id": rel.get("id"),
                "title": rel.get("title"),
                "disambiguation": (rel.get("disambiguation") or "").strip(),
                "artist": rel.get("artist-credit-phrase") or _extract_artist(rel),
                "date": rel.get("date"),
                "country": rel.get("country"),
                "status": rel.get("status"),
                "track_count": rel.get("medium-track-count"),
                "media": mb_lookup._media_summary(rel.get("medium-list") or []),
                "label": _first_label(rel),
                "catalog_number": _first_catalog(rel),
            }
        )
    # Without a count, claim no more than was returned.
    return out, max(int(result.get("release-count", 0)), len(out))


def search_artists(name: str, limit: int = 10) -> tuple[list[dict[str, Any]], int]:
    """Search MB for artists named `name`, or known by it as an alias, for the
    user to pick the one an artist NFO describes (#981).

    Returns up to `limit` `mb_lookup.artist_summary` dicts, in MusicBrainz's
    order, and its count of every match. Not cached, like the release search:
    searching again means "I've just edited MusicBrainz".
    """
    name = (name or "").strip()
    if not name:
        return [], 0
    phrase = _escape(name)
    try:
        result = mb_client.search_artists(
            query=f'artist:"{phrase}" OR alias:"{phrase}"', limit=limit
        )
    except (
        mb_client.NetworkError,
        mb_client.ResponseError,
        mb_client.AuthenticationError,
    ) as e:
        raise MBSearchError(f"MB search failed: {e}") from e
    out = [mb_lookup.artist_summary(artist) for artist in result.get("artist-list", [])]
    return out, max(int(result.get("artist-count", 0)), len(out))


async def search_artists_async(name: str, limit: int = 10) -> tuple[list[dict[str, Any]], int]:
    name = (name or "").strip()
    if not name:
        return [], 0
    phrase = _escape(name)
    try:
        result = await mb_client.search_artists_async(
            query=f'artist:"{phrase}" OR alias:"{phrase}"', limit=limit
        )
    except (mb_client.NetworkError, mb_client.ResponseError) as exc:
        raise MBSearchError(f"MB search failed: {exc}") from exc
    out = [mb_lookup.artist_summary(artist) for artist in result.get("artist-list", [])]
    return out, max(int(result.get("artist-count", 0)), len(out))


_LUCENE_RESERVED = re.compile(r'([\\"])')


def _escape(s: str) -> str:
    """Escape backslash + quote for use inside a Lucene quoted string field."""
    return _LUCENE_RESERVED.sub(r"\\\1", s)


def _extract_artist(release: Release) -> str:
    parts = []
    for ac in release.get("artist-credit") or []:
        if isinstance(ac, str):
            parts.append(ac)
        elif isinstance(ac, dict):
            parts.append(ac.get("name") or ac.get("artist", {}).get("name", ""))
    return "".join(parts).strip()


def _first_label(release: Release) -> str | None:
    for li in release.get("label-info-list") or []:
        if name := li.get("label", {}).get("name"):
            return str(name)
    return None


def _first_catalog(release: Release) -> str | None:
    for li in release.get("label-info-list") or []:
        if catnum := li.get("catalog-number"):
            return str(catnum)
    return None
