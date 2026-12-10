"""A TTL cache in front of the Cover Art Archive's front-cover check (#436).

`mb_cache` for the other service Harmonist asks about a release, and deliberately
the same shape: **ask when the stored answer is missing or older than a TTL, and
serve it from the store otherwise.** That is the property that makes the
MusicBrainz check invisible while browsing, and the reason the archive check was
not — nothing consulted the stored answer's age, so the choice was between asking
every single time and asking never, and never was the safe one.

Hence a layer *above* `cover_art` rather than inside it, exactly as `mb_cache`
sits above `mb_lookup`: `cover_art` stays a plain archive client that knows
nothing about SQLite, and demo mode keeps working by monkey-patching its
functions — this module calls `check_front` through the module attribute, so a
patched check is still what gets called.

## Where the two services differ, and why the TTL is so much longer

MusicBrainz rate-limits **per request**, so a conditional GET saves nothing and
not asking is the only real economy. The archive's constraint is the opposite:
its cost is *bytes and seconds*. A check is up to three requests, it is served
from the Internet Archive, and one measured **sixteen seconds** over a remote
link — while `If-None-Match` genuinely works (a 304 with zero bytes), because
unlike MusicBrainz's, the archive's ETag is a real content validator.

Two consequences:

* **the TTL is days, not hours.** An album's cover art changes far less often
  than its tags, and the archive is the slowest thing Harmonist talks to;
* **a stale row is still worth sending back.** `check_front` is given the stored
  answer whatever its age, so a re-check of a release whose art has not changed
  costs one request and no transfer. Expiry means "ask again", never "forget" —
  the same rule `mb_cache` states, reached from the other direction.

## Storing "the archive has nothing" is safe *because* of the TTL

`musicbrainz-query` rule 3 forbids caching a negative, and this module does cache
one: "no front cover for this release" is the commonest answer for a private
Bandcamp release, and #276 stores it so the next check does not ask again. What
makes that survivable here is exactly what was missing before — the answer now
expires. A cover uploaded to the archive today is found within a TTL by itself,
and the album page's control (#419) is the way to not wait.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from . import activity_store, album_writes, background, cover_art, mb_cache, mb_lookup, timing

if TYPE_CHECKING:
    from .job_store import JobStore

log = logging.getLogger(__name__)

# How stale a stored answer may be before the page asks again. Configured at
# startup; the default matches `CoverArtConfig.cache_ttl_seconds` so an
# unconfigured process (tests, a script) behaves like a default install rather
# than like a disabled cache.
_ttl = timedelta(days=7)

# What a caller passes to mean "ask the archive, whatever is stored" — the album
# page's re-ask control, which exists precisely to say "look again". Named for
# the reason `mb_cache.FRESH` is: a bare `timedelta(0)` at a call site reads like
# an oversight rather than a decision.
#
# It still goes THROUGH this module rather than round it: a forced check refreshes
# the stored row, and passes the stored etag, so the forced path is the cheap one
# too.
FRESH = timedelta(0)

# When a check is slow enough to be worth a line in the log (#300).
#
# Far above `mb_cache._SLOW_FETCH`, because a healthy check here is far slower: it
# is up to three requests (a release listing, a release-group listing, a ranged
# read of the image), served through a redirect to the Internet Archive, and one
# measured sixteen seconds over a remote link. A threshold near MusicBrainz's
# would warn on ordinary checks, which is the warning nobody reads.
#
# Sixty seconds is past the point where two of `cover_art.DEFAULT_TIMEOUT`'s
# thirty-second windows have gone by — so the line means "this did not merely
# take the long path", which is the only thing worth waking someone for.
_SLOW_CHECK = timedelta(seconds=60)


def configure(ttl: timedelta) -> None:
    """Set the freshness window (called once from `create_app`).

    A zero (or negative) TTL disables *serving*, so every album page open asks
    the archive — the same meaning `mb_cache.configure` gives it, and a costlier
    one here. The check lands out of band either way, so the page still paints.
    """
    global _ttl
    _ttl = ttl


def _fresh(known: activity_store.CachedCoverArt, max_age: timedelta) -> bool:
    """Whether a stored answer may be served without asking.

    The same predicate as `mb_cache._fresh`, negative age included — a row
    stamped in the future is a clock that has gone backwards, which on a NAS
    after an NTP correction is ordinary, and treating it as stale means the worst
    a bad clock can do is cost a request. Its own six lines rather than a shared
    helper: the two caches store different types, and neither module has any
    other reason to import the other.
    """
    return _fresh_since(known.fetched_at, max_age)


def _fresh_since(fetched_at: datetime, max_age: timedelta) -> bool:
    """`_fresh`, for anything stored with a date — the listings below too."""
    if max_age <= timedelta(0):
        return False
    age = datetime.now(UTC) - fetched_at
    return timedelta(0) <= age < max_age


@dataclass(frozen=True)
class Reads:
    """Selected evidence for one read operation; never retained for a later write."""

    fronts: dict[str, activity_store.CachedCoverArt]
    rows: dict[tuple[str, str], activity_store.CachedRelease]


async def read_async(
    mbids: Iterable[str], store: JobStore, *, siblings: bool = False, measurements: bool = False
) -> Reads:
    """Prepare selected artwork evidence before entering file/render workers.

    Batches contain only these releases, their groups and (for a picker) the
    siblings its stored browse names. Missing rows are evidence too. Nothing
    fetches, and timestamps remain paired with their payloads.
    """
    wanted = set(mbids)
    fronts = await store.cached_cover_arts(wanted)
    rows: dict[tuple[str, str], activity_store.CachedRelease] = {}

    async def read(ids: Iterable[str], inc: str) -> dict[str, activity_store.CachedRelease]:
        found = await store.cached_releases(ids, inc)
        rows.update(((key, inc), value) for key, value in found.items())
        return found

    releases = await read(wanted, mb_cache._key(mb_lookup.RELEASE_INCLUDES))
    groups = {
        group
        for cached in releases.values()
        if isinstance(group := (cached.payload.get("release-group") or {}).get("id"), str)
    }
    listed_releases = set(wanted)
    if siblings:
        editions = await read(groups, mb_cache._group_key())
        for cached in editions.values():
            if parsed := mb_cache._editions(cached):
                listed_releases.update(
                    str(r["id"])
                    for r in parsed[0]
                    if (r.get("cover-art-archive") or {}).get("artwork") != "false"
                )
    listings = await read(listed_releases, _listing_key("release"))
    group_listings = await read(groups, _listing_key("release-group"))
    if measurements:
        images = {
            candidate.image_id
            for key, cached in [*listings.items(), *group_listings.items()]
            if key in wanted or key in groups or _fresh_since(cached.fetched_at, _ttl)
            for candidate in cover_art.parse_listing(cached.payload)
        }
        await read(images, _MEASURE_KEY)
    return Reads(fronts, rows)


def _stored_row(
    mbid: str, inc: str, reads: Reads | None = None
) -> activity_store.CachedRelease | None:
    if reads is not None:
        return reads.rows.get((mbid, inc))
    if (jobs := background.current()) is not None:
        return jobs.sync(
            lambda: jobs.store.cached_release(mbid, inc),
            completing=album_writes.executing() or jobs.owns_current_job(),
        )
    return activity_store.cached_release(mbid, inc)


def stored(
    mbid: str, *, release_only: bool = False, reads: Reads | None = None
) -> activity_store.CachedCoverArt | None:
    """What the archive last said about `mbid`, or None if we never asked.

    **Reads the store and never the network**, whatever the row's age — what
    every render of the Artwork section uses, so drawing a page costs nothing
    however old the answer is. Age is the caller's to report, not this
    function's to act on: the panel says how old it is (#276) and offers the
    control that gets a newer one (#419).
    """
    if reads is not None:
        known = reads.fronts.get(mbid)
    elif (jobs := background.current()) is not None:
        known = jobs.sync(
            lambda: jobs.store.cached_cover_art(mbid),
            completing=album_writes.executing() or jobs.owns_current_job(),
        )
    else:
        known = activity_store.cached_cover_art(mbid)
    if release_only and known is not None and known.from_release_group:
        return None
    return known


def due(mbid: str, *, keep_if_wider_than: int | None, reads: Reads | None = None) -> bool:
    """Whether this release is worth asking the archive about again.

    Asked by the album page to decide whether to send the out-of-band check —
    which is why it is a question of its own rather than a side effect of
    `front`. The section must render from what is known *before* anything leaves
    the machine, so the decision has to be made without making the request.

    `keep_if_wider_than` is the caller's download threshold, as `front` takes
    it, and has no default: a fresh answer may still be owed a useful picture.
    """
    return (
        front_due(mbid, keep_if_wider_than=keep_if_wider_than, reads=reads)
        or stored_listing("release", mbid, reads=reads) is None
    )


def front_due(mbid: str, *, keep_if_wider_than: int | None, reads: Reads | None = None) -> bool:
    """The front check's own freshness, independent of the interactive picker."""
    known = stored(mbid, reads=reads)
    return (
        known is None
        # The ordinary album page permits group fallback. A sibling review's
        # release-only absence has not answered that broader question yet.
        or (not known.has_art and known.source == "release")
        or not _fresh(known, _ttl)
        # A winner whose picture the image cache has since evicted (#439).
        # `front` fetches only the picture, but it has to be sent to.
        or cover_art.unfetched_winner(mbid, known, keep_if_wider_than) is not None
    )


def front(
    mbid: str,
    *,
    release_group_mbid: str | None = None,
    keep_if_wider_than: int | None = None,
    max_age: timedelta | None = None,
    release_only: bool = False,
) -> activity_store.CachedCoverArt:
    """`cover_art.check_front`, served from the store when it is fresh enough.

    `max_age=FRESH` forces a live check and refreshes the stored row — what the
    album page's re-ask control passes.

    `release_only` excludes group observations, including their ETags, and
    never asks the group. A release-only negative cannot answer a later check
    that permits fallback: its `source` records which listing was checked.

    `CoverArtError` propagates untouched. A transport failure must never be
    recorded as "the archive has nothing": those are different facts, and the
    caller's job is to leave the stored answer — and its timestamp — exactly
    where they were, which is the honest signal that the check did not happen.
    """
    query = _front_query(
        mbid,
        release_group_mbid=release_group_mbid,
        keep_if_wider_than=keep_if_wider_than,
        max_age=max_age,
        release_only=release_only,
    )
    if query.ready is not None:
        # Fresh, but its winning picture may have been evicted from the image
        # cache since (#439). The measurement stands, so only the picture is
        # fetched — through the module attribute, for demo mode's patch.
        if url := query.image_url:
            with timing.warn_if_slow("Cover Art Archive image fetch", _SLOW_CHECK, mbid=mbid):
                cover_art.fetch_image(mbid, url)
        return query.ready
    with timing.warn_if_slow("Cover Art Archive check", _SLOW_CHECK, mbid=mbid):
        # Through the module attribute, so demo mode's patch lands.
        #
        # `known` is passed even though it was too old to serve: it carries the
        # etag, and an unchanged listing then answers 304 with no body. Staleness
        # decides whether to ASK, not whether the previous answer is of any use.
        answer = cover_art.check_front(
            mbid,
            release_group_mbid=query.group,
            known=query.known,
            keep_if_wider_than=keep_if_wider_than,
        )
    return _store_front(mbid, query, answer)


@dataclass(frozen=True)
class _FrontQuery:
    known: activity_store.CachedCoverArt | None
    prior: activity_store.CachedCoverArt | None
    group: str | None
    release_only: bool
    ready: activity_store.CachedCoverArt | None = None
    image_url: str | None = None


def _front_query(
    mbid: str,
    *,
    release_group_mbid: str | None = None,
    keep_if_wider_than: int | None = None,
    max_age: timedelta | None = None,
    release_only: bool = False,
) -> _FrontQuery:
    return _query_front(
        mbid,
        stored(mbid),
        release_group_mbid=release_group_mbid,
        keep_if_wider_than=keep_if_wider_than,
        max_age=max_age,
        release_only=release_only,
    )


def _query_front(
    mbid: str,
    prior: activity_store.CachedCoverArt | None,
    *,
    release_group_mbid: str | None = None,
    keep_if_wider_than: int | None = None,
    max_age: timedelta | None = None,
    release_only: bool = False,
) -> _FrontQuery:
    """Shared cache policy and file checks, using one stored observation."""
    known = None if release_only and prior and prior.from_release_group else prior
    if release_only:
        release_group_mbid = None
    elif release_group_mbid and known and not known.has_art and known.source == "release":
        known = None
    if known is not None and _fresh(known, _ttl if max_age is None else max_age):
        return _FrontQuery(
            known,
            None,
            release_group_mbid,
            release_only,
            ready=known,
            image_url=cover_art.unfetched_winner(mbid, known, keep_if_wider_than),
        )
    # Capture the old digest before a changed listing retires its cached bytes.
    if prior is not None and prior.has_art and prior.digest is None:
        prior = replace(prior, digest=cover_art.held_digest(mbid))
    return _FrontQuery(known, prior, release_group_mbid, release_only)


def _store_front(
    mbid: str, query: _FrontQuery, answer: activity_store.CachedCoverArt
) -> activity_store.CachedCoverArt:
    answer = _front_answer(query, answer)
    activity_store.store_cover_art(mbid, answer)
    return answer


def _front_answer(
    query: _FrontQuery, answer: activity_store.CachedCoverArt
) -> activity_store.CachedCoverArt:
    if query.release_only and not answer.has_art:
        answer = replace(answer, source="release")
    return _with_replaced(query.prior, answer, release_only=query.release_only)


def _with_replaced(
    prior: activity_store.CachedCoverArt | None,
    answer: activity_store.CachedCoverArt,
    *,
    release_only: bool,
) -> activity_store.CachedCoverArt:
    """`answer`, carrying the front it replaced (#886).

    Any change of front counts, removal and demotion alike: either is an
    editor saying the old image is not the cover. An unchanged front carries
    the earlier record forward, since the row is REPLACEd on every check and
    the album may still carry what the last change retired.

    A release-only question about a release whose front came from its group
    is narrower, not different: the group's front was not asked about, so it
    has not been replaced.
    """
    if prior is None:
        return answer
    narrower = release_only and prior.from_release_group
    if prior.image_url is None or prior.image_url == answer.image_url or narrower:
        same = prior.image_url == answer.image_url
        return replace(
            answer,
            digest=answer.digest or (prior.digest if same else None),
            replaced=prior.replaced,
        )
    return replace(
        answer,
        replaced=activity_store.ReplacedFront(
            image_url=prior.image_url,
            digest=prior.digest,
            width=prior.width,
            height=prior.height,
            length=prior.length,
        ),
    )


# ---------------------------------------------------------------------------
# Every image a listing offers (#659)
# ---------------------------------------------------------------------------
#
# The picker's candidates: every image the archive lists for a release or a
# release group, not just the front `front` measures. Same rules as above — ask
# when the stored answer is missing or past its TTL, serve it otherwise, and
# never store a failure — and the same reason the empty answer may be kept: it
# expires.
#
# Kept in the generic payload store (`mb_release_cache`) under a key of their
# own, as the release-group browse is: every reader of that table asks by key,
# so a listing can never be served as a release, and it needs no table of its
# own for a JSON blob and a date.


def _listing_key(kind: str) -> str:
    return f"caa-listing:{kind}"


def stored_listing(
    kind: str, mbid: str, *, fresh: bool = False, reads: Reads | None = None
) -> list[cover_art.Candidate] | None:
    """The candidates last listed for this release or release group, or None if
    it has never been asked. **Never the network** — what the section renders
    from.

    Whatever the age, unless `fresh`: then None once the listing has outlived
    the TTL. The album's own listings are refreshed by the archive check, which
    the section sends whenever they are stale; another release's is listed only
    when someone steps to it (#659), so a stale one is dropped from the picker
    and listed again on the next step, rather than shown with an age nobody can
    see."""
    known = _stored_row(mbid, _listing_key(kind), reads)
    if known is None or (fresh and not _fresh_since(known.fetched_at, _ttl)):
        return None
    return cover_art.parse_listing(known.payload)


def listed_at(kind: str, mbid: str, *, reads: Reads | None = None) -> datetime | None:
    """When this release's or release group's listing was last stored, or None
    if it never has been. **Never the network.**"""
    known = _stored_row(mbid, _listing_key(kind), reads)
    return known.fetched_at if known is not None else None


def listing(kind: str, mbid: str, *, max_age: timedelta | None = None) -> list[cover_art.Candidate]:
    """`cover_art.fetch_listing`, served from the store when it is fresh enough.

    `CoverArtError` propagates and nothing is stored: "could not ask" must
    never be recorded as "the archive has no images".
    """
    age = _ttl if max_age is None else max_age
    if (
        age > FRESH
        and (jobs := background.current()) is not None
        and (archive := jobs.cover_archive) is not None
    ):
        return jobs.sync(lambda: archive.listing(kind, mbid, max_age=age))
    known = _fresh_listing(kind, mbid, max_age)
    if known is not None:
        return known
    with timing.warn_if_slow("Cover Art Archive listing", _SLOW_CHECK, mbid=mbid):
        # Through the module attribute, so demo mode's patch lands.
        candidates = cover_art.fetch_listing(kind, mbid)
    activity_store.store_release(mbid, _listing_key(kind), _as_listing(candidates))
    return candidates


def _fresh_listing(
    kind: str, mbid: str, max_age: timedelta | None
) -> list[cover_art.Candidate] | None:
    known = _stored_row(mbid, _listing_key(kind))
    return _listing_from_cache(known, max_age)


def _listing_from_cache(
    known: activity_store.CachedRelease | None, max_age: timedelta | None
) -> list[cover_art.Candidate] | None:
    if known is not None and _fresh_since(known.fetched_at, _ttl if max_age is None else max_age):
        return cover_art.parse_listing(known.payload)
    return None


#: Where an image's measurement is kept, beside the listings: by the image's
#: archive id, which names one upload's bytes for good — so it never goes stale.
_MEASURE_KEY = "caa-measure"


def stored_measure(image_id: str, *, reads: Reads | None = None) -> cover_art.Measure | None:
    """What a listed image was measured as, or None if it never has been.
    **Never the network** — what the picker's facts line renders from."""
    known = _stored_row(image_id, _MEASURE_KEY, reads)
    return _measure_from_cache(known)


def _measure_from_cache(known: activity_store.CachedRelease | None) -> cover_art.Measure | None:
    if known is None:
        return None
    p = known.payload

    def number(key: str) -> int | None:
        value = p.get(key)
        return value if isinstance(value, int) else None

    mime = p.get("mime")
    return cover_art.Measure(
        width=number("width"),
        height=number("height"),
        length=number("length"),
        mime=mime if isinstance(mime, str) else None,
    )


def measure(candidate: cover_art.Candidate) -> cover_art.Measure:
    """`cover_art.measure_candidate`, once per image (#659): the picker measures
    an image the first time it is shown, and every render after reads the
    answer. `CoverArtError` propagates and nothing is stored."""
    if (known := stored_measure(candidate.image_id)) is not None:
        return known
    measured = cover_art.measure_candidate(candidate)
    activity_store.store_release(
        candidate.image_id,
        _MEASURE_KEY,
        {
            "width": measured.width,
            "height": measured.height,
            "length": measured.length,
            "mime": measured.mime,
        },
    )
    return measured


def _as_listing(candidates: list[cover_art.Candidate]) -> dict[str, object]:
    """Candidates in the shape `cover_art.parse_listing` reads, so a stored
    listing and a fetched one are parsed by the same code."""
    return {
        "images": [
            {
                "id": c.image_id,
                "image": c.image_url,
                "thumbnails": {"500": c.thumbnail_url},
                "types": list(c.types),
                "front": c.front,
                "comment": c.comment or "",
            }
            for c in candidates
        ]
    }
