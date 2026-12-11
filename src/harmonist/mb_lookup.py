"""MusicBrainz lookups: by Bandcamp URL, plus full release fetch.

The primary lookup path is by URL relationship — given a Bandcamp album URL,
return the linked MB release MBID. This is exact, unlike the legacy
artist+title fuzzy search.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Mapping
from functools import partial
from typing import Any

from harmonist import mb_client

from . import activity, mb_tracks
from .config import parse_user_agent
from .job_store import JobStore
from .models import Release

# The picker lists at most this many candidate releases for a store URL — beyond
# a handful, MusicBrainz's own search is the better tool. (A single store URL
# rarely maps to more than a few releases anyway.)
MAX_URL_CANDIDATES = 5

# What each get-by-id fetch asks MusicBrainz for. Module constants rather than
# literals at the request, because `mb_cache` keys its rows on these (#127): a
# release fetched with `url-rels` and one fetched with the tracklist are
# different payloads under the same MBID, and serving one to a caller expecting
# the other is wrong data rather than a miss.
#
# Sharing the tuple is what makes that safe. Were the cache to name its own copy
# of the includes, adding one here would leave the key unchanged and every stale
# row would keep being served under it — a drift nothing could detect, since the
# payload would still parse. One definition, used for the request AND the key.
#
# **Changing it orphans every stored row** (#599). Each existing install's cache
# goes unread at once: the Update available filter is empty after the upgrade,
# and the update check refills the cache at its own pace, costing one request per
# album. That cost is accepted. The older rows are not read as a fallback, since
# they lack whatever the new include adds.
RELEASE_INCLUDES = (
    "artist-credits",
    "recordings",
    "release-groups",
    "labels",
    "media",
    "isrcs",
    "url-rels",
    # Every credited artist's aliases (#678): the evidence "standardize artist
    # name variations only" needs to tell a former name from a variation. In
    # this tuple rather than a request of its own, because the rate limit is per
    # request, not per byte; and so an alias edit moves the release's version
    # like any other edit.
    "aliases",
    # Composer, lyricist, writer and work credits (#680): the recordings' links
    # to the works they perform, the people credited on those works, and any
    # the release credits itself. Every artist relationship comes with them,
    # performers and engineers included, since the service can't be asked for
    # some types only; that roughly doubles a stored release. Above 500
    # recordings the service leaves the recordings' relationships out, which
    # `credits.relationships_answered` accounts for.
    "artist-rels",
    "work-rels",
    "recording-level-rels",
    "work-level-rels",
)
RELEASE_URL_INCLUDES = ("url-rels",)

log = logging.getLogger(__name__)


class MBError(Exception):
    """Raised on transient MB API failures (network errors, non-404 HTTP errors)."""


class ReleaseGoneError(MBError):
    """MusicBrainz 404s the release: it is no longer there.

    A subclass, so every existing `except MBError` keeps working and only the
    callers that can offer a remedy have to know the difference.

    **A 404 is an answer, not a failure**, and that is the whole point of
    separating it. A network error, a timeout or a 503 means "ask again later";
    a 404 from a service that is plainly working means the release has been
    deleted, and asking again next startup will get the same answer forever.

    Deleted, not merged: MusicBrainz *redirects* a merged MBID, so a bare 404
    with no redirect means the entity was removed outright. Observed on
    `7b598009-…`, an edition of Voices From the Lake's *II* that MB no longer
    has — while the album's Bandcamp URL still resolves to two live releases,
    one of which matches the files exactly. So this is usually recoverable, and
    the album should be told to re-match rather than left broken.
    """


class ArtistNotFoundError(MBError):
    """MusicBrainz 404s the artist ID: there is no such artist (#981).

    A subclass for the reason `ReleaseGoneError` is one: a 404 is an answer, so
    the review says the ID is unknown instead of "try again later". A merged
    artist redirects instead, and comes back under the ID it has now.
    """


def configure(user_agent: str) -> None:
    """Update the current application's MusicBrainz user-agent.

    `user_agent` is expected in the form "Name/Version ( contact )", which
    `MusicBrainzConfig` has already checked for any value from the config.
    """
    mb_client.set_useragent(*parse_user_agent(user_agent))


def lookup_by_bandcamp_url(bandcamp_url: str) -> list[str]:
    """Return the MB release MBIDs linked to this Bandcamp album URL.

    A single Bandcamp store URL can be attached to *more than one* MB
    release — e.g. a long-form digital edition and a shorter CD mix sold
    from the same Bandcamp page. We return every linked release MBID and
    leave it to the caller (``match.match_releases``) to pick the one whose
    tracklist matches the files on disk.

    Hits MB's URL relationship endpoint — if the URL isn't known to MB,
    we get a 404, which we translate to an empty list (a "no match", not
    an error).
    """
    try:
        result = mb_client.browse_urls(resource=bandcamp_url, includes=["release-rels"])
    except mb_client.ResponseError as e:
        if _is_not_found(e):
            return []
        raise MBError(f"MB ResponseError: {e}") from e
    except (mb_client.NetworkError, mb_client.AuthenticationError) as e:
        raise MBError(f"MB request failed: {e}") from e

    return _linked_releases(result)


async def lookup_by_bandcamp_url_async(bandcamp_url: str) -> list[str]:
    """An exact, uncached URL relationship lookup on the shared client."""
    try:
        result = await mb_client.browse_urls_async(resource=bandcamp_url, includes=["release-rels"])
    except mb_client.NotFoundError:
        return []  # An unknown URL is an ordinary negative, never stored.
    except (mb_client.ResponseError, mb_client.NetworkError) as exc:
        raise MBError(f"MB request failed: {exc}") from exc
    return _linked_releases(result)


def _linked_releases(result: dict[str, Any]) -> list[str]:
    url_data = result.get("url") or {}
    rels = url_data.get("release-relation-list") or []
    # Dedupe (order-preserving): MB lists a release once per URL relationship,
    # so a release linked via several relationship types comes back repeatedly —
    # which otherwise shows up as duplicate rows in the picker and makes a single
    # release look like "multiple matches" to the post-download auto-resolve.
    mbids: list[str] = []
    seen: set[str] = set()
    for rel in rels:
        release = rel.get("release") or {}
        mbid = release.get("id")
        if mbid and str(mbid) not in seen:
            seen.add(str(mbid))
            mbids.append(str(mbid))
    return mbids


def fetch_release(mbid: str) -> Release:
    """Fetch a full MB release with everything the tagger needs.

    Raises `ReleaseGoneError` — a subclass of `MBError` — when MusicBrainz 404s
    the release, so a caller can tell "gone" from "try again later" (#194).
    """
    try:
        result = mb_client.get_release_by_id(mbid, includes=list(RELEASE_INCLUDES))
    except mb_client.ResponseError as e:
        if _is_not_found(e):
            raise ReleaseGoneError(f"MusicBrainz no longer has release {mbid}") from e
        raise MBError(f"MB request failed: {e}") from e
    except (
        mb_client.NetworkError,
        mb_client.AuthenticationError,
    ) as e:
        raise MBError(f"MB request failed: {e}") from e

    release: Release = result["release"]
    return release


async def fetch_release_async(mbid: str) -> Release:
    """The live release lookup on the application's shared async client."""
    try:
        result = await mb_client.get_release_by_id_async(mbid, includes=list(RELEASE_INCLUDES))
    except mb_client.NotFoundError as exc:
        raise ReleaseGoneError(f"MusicBrainz no longer has release {mbid}") from exc
    except (mb_client.ResponseError, mb_client.NetworkError) as exc:
        raise MBError(f"MB request failed: {exc}") from exc
    release: Release = result["release"]
    return release


def fetch_artist(mbid: str) -> dict[str, Any]:
    """Fetch one MusicBrainz artist: the ID, names, disambiguation, type,
    gender and life span an artist NFO maps (#981), and its links, among them
    the Wikidata item its biography is found through (#1018). The links come in
    the same request, so they cost no budget of their own.

    Raises `ArtistNotFoundError` when MusicBrainz has no artist with this ID.
    """
    try:
        result = mb_client.get_artist_by_id(mbid, includes=["url-rels"])
    except mb_client.ResponseError as e:
        if _is_not_found(e):
            raise ArtistNotFoundError(f"MusicBrainz has no artist {mbid}") from e
        raise MBError(f"MB request failed: {e}") from e
    except (
        mb_client.NetworkError,
        mb_client.AuthenticationError,
    ) as e:
        raise MBError(f"MB request failed: {e}") from e
    artist: dict[str, Any] = result["artist"]
    return artist


async def fetch_artist_async(mbid: str) -> dict[str, Any]:
    """The same live artist lookup, without occupying a synchronous worker."""
    try:
        result = await mb_client.get_artist_by_id_async(mbid, includes=["url-rels"])
    except mb_client.NotFoundError as exc:
        raise ArtistNotFoundError(f"MusicBrainz has no artist {mbid}") from exc
    except (mb_client.ResponseError, mb_client.NetworkError) as exc:
        raise MBError(f"MB request failed: {exc}") from exc
    artist: dict[str, Any] = result["artist"]
    return artist


def artist_summary(artist: Mapping[str, Any]) -> dict[str, Any]:
    """What tells one MusicBrainz artist from another at a glance: the name and
    disambiguation, type, area and life span (#981). The same shape from a
    lookup and from a search, so a search row and a review draw it alike."""
    life = artist.get("life-span") or {}
    return {
        "id": str(artist.get("id", "")),
        "name": str(artist.get("name", "")),
        "disambiguation": str(artist.get("disambiguation") or "").strip(),
        "type": artist.get("type"),
        "area": (artist.get("area") or {}).get("name"),
        "begin": life.get("begin"),
        "end": life.get("end"),
    }


def fetch_video_media(mbid: str) -> tuple[int, ...]:
    """Which of the release's media hold nothing but video, by position.

    The one fact about a release that CANNOT be read off the files, which is why
    it earns a sidecar field (#206): a medium the user never ripped has no files
    to carry it. Midnight Oil's *Best of Both Worlds* is a 44-track DVD-Video
    plus a 16-track CD; the files say "disc 2 of 2, 16 tracks" and stop.

    "Nothing but video" is the whole test, and it is deliberately per-TRACK
    rather than per-format. `Wish You Were Here 50` is a single Blu-ray carrying
    45 audio tracks and 4 videos — judging by the medium's format would call the
    entire album video and expect nothing of it.

    Returns positions, which is what survives: a medium's index in the release is
    stable in a way its format string is not.
    """
    try:
        result = mb_client.get_release_by_id(mbid, includes=["media", "recordings"])
    except mb_client.ResponseError as e:
        if _is_not_found(e):
            raise ReleaseGoneError(f"MusicBrainz no longer has release {mbid}") from e
        raise MBError(f"MB request failed: {e}") from e
    except (mb_client.NetworkError, mb_client.AuthenticationError) as e:
        raise MBError(f"MB request failed: {e}") from e

    return video_media_of(result["release"])


async def fetch_video_media_async(mbid: str) -> tuple[int, ...]:
    """The same once-per-album video observation without a network worker."""
    try:
        result = await mb_client.get_release_by_id_async(mbid, includes=["media", "recordings"])
    except mb_client.NotFoundError as exc:
        raise ReleaseGoneError(f"MusicBrainz no longer has release {mbid}") from exc
    except (mb_client.ResponseError, mb_client.NetworkError) as exc:
        raise MBError(f"MB request failed: {exc}") from exc
    return video_media_of(result["release"])


def video_media_of(release: Release) -> tuple[int, ...]:
    """`fetch_video_media`'s answer, read off a release already in hand.

    Pure — no request. `fetch_release` asks for `recordings`, so the per-track
    `video` flag is already on every release the album page and the tagger hold,
    and asking MusicBrainz again for a fact sitting in memory would spend a
    rate-limited request on nothing (#237).

    Kept beside the fetch rather than in `models`, because what counts as a
    video medium is a MusicBrainz question and the answer must not drift between
    the two callers.
    """
    positions: list[int] = []
    for medium in release.get("medium-list") or []:
        tracks = mb_tracks.tracks_of(medium)
        if not tracks:
            continue
        if all((t.get("recording") or {}).get("video") == "true" for t in tracks):
            try:
                positions.append(int(medium.get("position", 0)))
            except TypeError, ValueError:
                continue
    return tuple(sorted(positions))


def fetch_release_urls(mbid: str) -> list[str]:
    """Return the list of URL relationships attached to an MB release.

    Lighter than fetch_release — only requests url-rels. Used by reconciliation
    to find Bandcamp URLs linked to an album we already have on disk.
    """
    try:
        result = mb_client.get_release_by_id(mbid, includes=list(RELEASE_URL_INCLUDES))
    except (
        mb_client.NetworkError,
        mb_client.ResponseError,
        mb_client.AuthenticationError,
    ) as e:
        raise MBError(f"MB request failed: {e}") from e

    release = result.get("release") or {}
    rels = release.get("url-relation-list") or []
    return [r["target"] for r in rels if isinstance(r, dict) and r.get("target")]


async def fetch_release_urls_async(mbid: str) -> list[str]:
    """The URL-only query through the same native client and request budget."""
    try:
        result = await mb_client.get_release_by_id_async(mbid, includes=list(RELEASE_URL_INCLUDES))
    except (
        mb_client.NetworkError,
        mb_client.ResponseError,
        mb_client.AuthenticationError,
    ) as error:
        raise MBError(f"MB request failed: {error}") from error
    release = result.get("release") or {}
    rels = release.get("url-relation-list") or []
    return [r["target"] for r in rels if isinstance(r, dict) and r.get("target")]


def browse_release_group_releases(release_group_mbid: str) -> list[tuple[str, list[str]]]:
    """Return the sibling releases in a release group, each as
    ``(release_mbid, [url targets])``.

    One request (`browse_releases` with `url-rels`) yields every edition in the
    group plus its URL relationships — used to spot a mis-tag: an on-disk album
    tagged as one edition while the user owns a *different* edition (a Bandcamp
    URL) from the same group. Release groups hold a handful of editions, so the
    default page size is plenty.
    """
    try:
        result = mb_client.browse_releases(
            release_group=release_group_mbid, includes=["url-rels"], limit=100
        )
    except (
        mb_client.NetworkError,
        mb_client.ResponseError,
        mb_client.AuthenticationError,
    ) as e:
        raise MBError(f"MB request failed: {e}") from e

    return _group_urls(result)


async def browse_release_group_releases_async(
    release_group_mbid: str,
) -> list[tuple[str, list[str]]]:
    try:
        result = await mb_client.browse_releases_async(
            release_group=release_group_mbid, includes=["url-rels"], limit=100
        )
    except (mb_client.NetworkError, mb_client.ResponseError) as exc:
        raise MBError(f"MB request failed: {exc}") from exc
    return _group_urls(result)


def _group_urls(result: dict[str, Any]) -> list[tuple[str, list[str]]]:
    out: list[tuple[str, list[str]]] = []
    for rel in result.get("release-list") or []:
        if not isinstance(rel, dict) or not rel.get("id"):
            continue
        urls = [
            r["target"]
            for r in (rel.get("url-relation-list") or [])
            if isinstance(r, dict) and r.get("target")
        ]
        out.append((str(rel["id"]), urls))
    return out


# One definition for the request and for `mb_cache`'s row key, so a change here
# re-keys the stored browses rather than serving stale ones under the old key.
RELEASE_GROUP_EDITION_INCLUDES: tuple[str, ...] = ("media", "url-rels", "artist-credits", "labels")


def browse_release_group_editions(release_group_mbid: str) -> tuple[list[Release], int]:
    """One fresh page of editions, with media and links for contribution review.

    Return the total as well: a truncated group cannot prove a digital edition
    is absent. No per-edition requests; `mb_cache` stores the page it returns.
    """
    try:
        result = mb_client.browse_releases(
            release_group=release_group_mbid,
            includes=list(RELEASE_GROUP_EDITION_INCLUDES),
            limit=100,
        )
    except (
        mb_client.NetworkError,
        mb_client.ResponseError,
        mb_client.AuthenticationError,
    ) as exc:
        raise MBError(f"Could not check releases in the release group: {exc}") from exc
    releases = result.get("release-list") or []
    return releases, int(result.get("release-count", len(releases)))


async def browse_release_group_editions_async(release_group_mbid: str) -> tuple[list[Release], int]:
    """One fresh page of editions, sharing the synchronous browse's budget."""
    try:
        result = await mb_client.browse_releases_async(
            release_group=release_group_mbid,
            includes=list(RELEASE_GROUP_EDITION_INCLUDES),
            limit=100,
        )
    except (mb_client.NetworkError, mb_client.ResponseError) as exc:
        raise MBError(f"Could not check releases in the release group: {exc}") from exc
    releases = result.get("release-list") or []
    return releases, int(result.get("release-count", len(releases)))


def _media_summary(media: list[dict[str, Any]]) -> str:
    """Summarise a release's media/format the way MusicBrainz does: 'CD',
    a 2-disc CD as '2{cross}CD', 'CD + Digital Media'. Empty when no format
    info is available. ({cross} = U+00D7 multiplication sign at runtime.)"""
    formats = [str(m.get("format") or "Media") for m in media]
    if not formats:
        return ""
    cross = "\N{MULTIPLICATION SIGN}"  # ASCII-safe source, real glyph at runtime
    # Counter keeps first-seen (disc) order in 3.7+.
    return " + ".join(f"{n}{cross}{fmt}" if n > 1 else fmt for fmt, n in Counter(formats).items())


def release_summary(release: Release) -> dict[str, Any]:
    """A compact, UI-ready summary of a full MB release (from `fetch_release`).

    The shape matches `mb_search.search_releases` rows so one results partial
    renders both the store-URL picker and the artist/title search.
    """
    media = release.get("medium-list") or []
    track_count = sum(mb_tracks.track_total(m) for m in media)
    label = None
    catalog = None
    for li in release.get("label-info-list") or []:
        if label is None and (name := (li.get("label") or {}).get("name")):
            label = str(name)
        if catalog is None and (cn := li.get("catalog-number")):
            catalog = str(cn)
    return {
        "id": release.get("id"),
        "title": release.get("title") or "",
        "disambiguation": (release.get("disambiguation") or "").strip(),
        "artist": (release.get("artist-credit-phrase") or "").strip(),
        "track_count": track_count or None,
        "media": _media_summary(media),
        "date": release.get("date"),
        "country": release.get("country"),
        "status": release.get("status"),
        "label": label,
        "catalog_number": catalog,
    }


def candidate_summaries_for_url(bandcamp_url: str) -> tuple[list[dict[str, Any]], int]:
    """Fresh lookup of the MB releases linked to a store URL, summarised for the
    picker. Returns (summaries capped at MAX_URL_CANDIDATES, total found) so the
    UI can note when it truncated. Re-queried on demand — never cached — so an
    edit the user made on MusicBrainz is picked up the next time they look.
    """
    mbids = lookup_by_bandcamp_url(bandcamp_url)
    summaries: list[dict[str, Any]] = []
    for mbid in mbids[:MAX_URL_CANDIDATES]:
        try:
            summaries.append(release_summary(fetch_release(mbid)))
        except MBError:
            continue
    return summaries, len(mbids)


async def candidate_summaries_for_url_async(
    bandcamp_url: str, store: JobStore
) -> tuple[list[dict[str, Any]], int]:
    from . import mb_cache

    mbids = await lookup_by_bandcamp_url_async(bandcamp_url)
    summaries = []
    for mbid in mbids[:MAX_URL_CANDIDATES]:
        try:
            release = await mb_cache.fetch_release_async(mbid, store, max_age=mb_cache.FRESH)
        except MBError:
            # Keep the picker's existing partial-page behavior. Its total is
            # still every linked ID, so a failed read cannot imply uniqueness.
            await activity.log_async(
                store.events,
                partial(log.warning, "Could not read URL candidate %s", mbid, exc_info=True),
            )
            continue
        summaries.append(release_summary(release))
    return summaries, len(mbids)


def _is_not_found(exc: mb_client.ResponseError) -> bool:
    """A typed 404 answer; provider text is never evidence of an HTTP status."""
    return isinstance(exc, mb_client.NotFoundError)
