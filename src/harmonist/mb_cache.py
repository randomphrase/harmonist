"""A TTL cache in front of MusicBrainz's get-by-id fetches (#127).

MusicBrainz rate-limits at **one request per second, per request rather than per
byte**. That single fact shapes everything here:

* a conditional GET would not help. MusicBrainz's ETag is not a content
  validator — three identical requests return three different ETags — and a
  `304` consumes a rate-limit slot anyway, so it would save bandwidth and
  parsing but not the constraint that actually binds;
* **not asking at all** is the only real saving, which is what a TTL does, and
  it needs no client change whatsoever.

Hence a layer *above* `mb_lookup` rather than inside it. `mb_lookup` stays a
plain API client that knows nothing about SQLite, and demo mode keeps working by
monkey-patching its functions — this module calls them through the module
attribute, so a patched fetch is still what gets called.

## Who gets a cached answer and who does not

Display/comparison reads may be cached. Explicit refresh and unreviewed writes
fetch fresh; continuing or applying an explicitly reviewed snapshot never fetches.

* the album page's disk-vs-MB comparison, the mis-tag sweep, candidate
  assessment — cached. All of them are looking at a release, not acting on it,
  and the sweep's cost is bounded by library size rather than by a user's
  selection, which is the review-gate's call-budget concern exactly.
* `retag.tag_with_release` — fresh for unreviewed writes. Reviewed confirmation uses
  `stored_release` regardless of TTL and validates the supplied fingerprint.
  A missing or changed stored snapshot requires another review, not a fetch or
  substitution. The same applies to reviewed artwork and URL recovery (#532).
* Barcode and Store URL **Search** — never cached. The meaning of pressing it
  again is "I just edited MusicBrainz"; serving it a stored answer would make it
  a no-op and the user would have no way to tell.

## The row outlives the TTL on purpose

`max_age` decides whether a row may be *served*, not how long it is *kept*. An
expired row is still the last thing MusicBrainz said, and #32's gardener detects
change by comparing a fresh fetch against it — so expiry means "ask again", never
"forget". Eviction is deliberately absent for the same reason: once findings
exist (#271), a row is the evidence its finding was raised against, and dropping
it would leave a review the user could no longer be shown the basis for.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Any

from . import activity_store, album_writes, background, library_titles, mb_lookup, timing
from .artist_store import ArtistRead, ArtistStore
from .job_store import JobStore
from .models import Release

log = logging.getLogger(__name__)

# How stale a served payload may be. Configured at startup; the default matches
# `MusicBrainzConfig.cache_ttl_seconds` so an unconfigured process (tests, a
# script) behaves like a default install rather than like a disabled cache.
_ttl = timedelta(hours=1)

# What a caller passes to mean "ask MusicBrainz, whatever is stored". Named
# rather than written as `timedelta(0)` at ten call sites, because it is a
# decision — "this caller must not be served a cached answer" — and a bare zero
# reads like an oversight.
#
# Note it still goes THROUGH this module rather than round it: a forced fetch
# refreshes the stored row, which keeps the gardener's baseline current. Calling
# `mb_lookup` directly would bypass the fetch and the recording both.
FRESH = timedelta(0)

# When a live fetch is slow enough to be worth a line in the log (#300).
#
# Calibrated against the SLOWEST SUPPORTED TARGET, not the developer's machine
# (#314). The two are far enough apart to invert the answer: a dev Mac fetches a
# release in 0.6–3.3s (median ~2s), while the same fetch on a NAS costs ~7.3s
# every time — six-include releases (`RELEASE_INCLUDES`) are a large XML document
# and parsing one is CPU-bound, so the gap is the hardware, not the network.
#
# The first value here was five seconds, chosen against the one-per-second pacing
# floor (the shared client's one-second request interval), reasoning that a
# threshold near it would warn on every album. Wrong reference point: the floor is
# not the cost. On a NAS it warned on 11 fetches out of 11, which is the failure
# the reasoning was trying to avoid — and a warning that fires every time is one
# nobody reads, which costs us the stalled request (#299) the guard exists to
# catch.
#
# Twenty seconds sits well clear of ~7.3s with room for a slower box still, and
# well under the point a user would call the page hung. Raise it, don't lower it,
# if a supported platform ever reports normal fetches near this.
_SLOW_FETCH = timedelta(seconds=20)


def configure(ttl: timedelta) -> None:
    """Set the freshness window (called once from `create_app`).

    A zero (or negative) TTL disables *serving* — every read fetches — while
    still recording what came back, so the gardener's baseline keeps accruing and
    turning the cache off does not turn change detection off with it.
    """
    global _ttl
    _ttl = ttl


def _key(includes: tuple[str, ...]) -> str:
    """The `inc` half of a cache row's key.

    Sorted, so a reordering of the includes tuple cannot silently orphan every
    row written under the old order — the request is order-insensitive, and the
    key has to be too.
    """
    return "+".join(sorted(includes))


def _fresh(
    cached: activity_store.CachedRelease | activity_store.CachedArtist, max_age: timedelta
) -> bool:
    if max_age <= timedelta(0):
        return False
    age = datetime.now(UTC) - cached.fetched_at
    # A negative age means the row was stamped in the future — a clock that has
    # gone backwards, which on a NAS after an NTP correction is ordinary. Treat
    # it as stale rather than as infinitely fresh, so the worst a bad clock can
    # do is cost a request.
    return timedelta(0) <= age < max_age


async def fetch_release_async(
    mbid: str, store: JobStore, *, max_age: timedelta | None = None
) -> Release:
    """The same cache policy with native HTTP and aiosqlite-owned cache work."""
    inc = _key(mb_lookup.RELEASE_INCLUDES)
    age = _ttl if max_age is None else max_age
    generation = activity_store.generation()

    async def fetch() -> Release:
        # Decide freshness inside the winning operation, including an answer
        # another operation published before this task started executing.
        known = await store.cached_release(mbid, inc)
        if known is not None and _fresh(known, age):
            library_titles.observe(known.payload, generation=generation)
            return known.payload
        with timing.warn_if_slow("MusicBrainz release fetch", _SLOW_FETCH, mbid=mbid):
            release = await mb_lookup.fetch_release_async(mbid)
        if generation == activity_store.generation():
            await store.store_release(str(release["id"]), inc, release, generation=generation)
            library_titles.observe(release, generation=generation)
        return release

    if age <= FRESH:
        return await fetch()
    answer = await store.refreshes.run(
        (mbid, inc, age, generation),
        fetch,
        quiet=(mb_lookup.ReleaseGoneError,),
        completing=album_writes.executing(),
    )
    # Each reader can annotate its own comparison without changing another's.
    return deepcopy(answer)


def fetch_release(mbid: str, *, max_age: timedelta | None = None) -> Release:
    """`mb_lookup.fetch_release`, served from the cache when it is fresh enough.

    `max_age=timedelta(0)` forces a live fetch and refreshes the stored row —
    what the release searches and the album page's re-read control pass.

    `ReleaseGoneError` and `MBError` propagate untouched. A cache miss must not
    turn a deleted release into a stale-but-served one: #268's sibling case is
    that a 404 is an *answer*, and the album page has a whole response built for
    it (#194/#210).
    """
    age = _ttl if max_age is None else max_age
    if age > FRESH and (jobs := background.current()) is not None:
        return jobs.sync(
            lambda: fetch_release_async(mbid, jobs.store, max_age=age),
            completing=album_writes.executing(),
        )
    inc = _key(mb_lookup.RELEASE_INCLUDES)
    generation = activity_store.generation()
    cached = activity_store.cached_release(mbid, inc) if age > FRESH else None
    if cached is not None and _fresh(cached, _ttl if max_age is None else max_age):
        library_titles.observe(cached.payload, generation=generation)
        return cached.payload
    with timing.warn_if_slow("MusicBrainz release fetch", _SLOW_FETCH, mbid=mbid):
        release = mb_lookup.fetch_release(mbid)
    # Stored under the id the release ACTUALLY has, which after a merge is not
    # the one asked for (#268). Keying the row by the requested id would cache
    # the surviving release under a dead MBID — served to nobody, and leaving
    # the real id uncached.
    activity_store.store_release(str(release["id"]), inc, release, generation=generation)
    library_titles.observe(release, generation=generation)
    return release


def _stored(mbid: str, inc: str) -> activity_store.CachedRelease | None:
    """Join owned SQL at a blocking file boundary; CLI callers stay synchronous.

    Never reuse a page's evidence here: reviewed writes and assessment publication
    must see cache changes that happened while files were being read. An accepted
    write or owned background observation retains this read through shutdown,
    just like its recording completion.
    Application-loop callers await the store directly instead.
    """
    if (jobs := background.current()) is not None:
        return jobs.sync(
            lambda: jobs.store.cached_release(mbid, inc),
            completing=album_writes.executing() or jobs.owns_current_job(),
        )
    return activity_store.cached_release(mbid, inc)


def stored_release(mbid: str) -> Release | None:
    """What MusicBrainz last said about `mbid`, or None if we never asked.

    **Reads the store and never the network**, whatever the row's age. Warm-up
    rebuilds update findings from it (#287), comparisons render it immediately,
    and reviewed confirmation validates and applies it without fetching (#532).
    Background checks and explicit refresh are responsible for newer answers.

    Distinct from `fetch_release(max_age=...)`, which answers "give me a release"
    and will spend a request to do it. This answers "have we got one already",
    and a None is an answer rather than a reason to go and ask.
    """
    cached = stored_release_snapshot(mbid)
    return cached.payload if cached is not None else None


async def stored_release_async(mbid: str, store: JobStore) -> Release | None:
    """The stored baseline, whatever its age, without borrowing a file worker."""
    cached = await stored_release_snapshot_async(mbid, store)
    return cached.payload if cached is not None else None


def stored_release_snapshot(mbid: str) -> activity_store.CachedRelease | None:
    """A stored payload and its observation time from the same database read.

    Contribution warm-up needs both; two separate reads can pair a payload with
    the timestamp of a concurrent refresh, as well as parsing it twice per album.
    """
    generation = activity_store.generation()
    cached = _stored(mbid, _key(mb_lookup.RELEASE_INCLUDES))
    if cached is not None:
        library_titles.observe(cached.payload, generation=generation)
    return cached


async def stored_release_snapshot_async(
    mbid: str, store: JobStore
) -> activity_store.CachedRelease | None:
    """Read the payload and the date shown beside it together, without HTTP."""
    generation = activity_store.generation()
    cached = await store.cached_release(mbid, _key(mb_lookup.RELEASE_INCLUDES))
    if cached is not None:
        library_titles.observe(cached.payload, generation=generation)
    return cached


async def stored_releases_async(
    mbids: Iterable[str], store: JobStore
) -> dict[str, activity_store.CachedRelease]:
    """One page's selected releases, deduplicated and read in bounded batches."""
    generation = activity_store.generation()
    found = await store.cached_releases(mbids, _key(mb_lookup.RELEASE_INCLUDES))
    library_titles.observe_many(
        (cached.payload for cached in found.values()), generation=generation
    )
    return found


def release_answer_due(cached: activity_store.CachedRelease | None) -> bool:
    """Freshness of the answer a page actually renders, with no second read."""
    return cached is None or not _fresh(cached, _ttl)


def fetch_release_urls(mbid: str, *, max_age: timedelta | None = None) -> list[str]:
    """`mb_lookup.fetch_release_urls`, served from the cache when fresh enough.

    A separate row from `fetch_release`'s under the same MBID, because it is a
    different `inc=` and therefore a different payload — the whole reason the
    key is composite.
    """
    age = _ttl if max_age is None else max_age
    if age > FRESH and (jobs := background.current()) is not None:
        return jobs.sync(
            lambda: fetch_release_urls_async(mbid, jobs.store, max_age=age),
            completing=album_writes.executing(),
        )
    inc = _key(mb_lookup.RELEASE_URL_INCLUDES)
    cached = activity_store.cached_release(mbid, inc) if age > FRESH else None
    if cached is not None and _fresh(cached, _ttl if max_age is None else max_age):
        return _urls_of(cached.payload)
    urls = mb_lookup.fetch_release_urls(mbid)
    # Stored in the shape MusicBrainz returned, not as the flat list, so the row
    # stays a faithful record of the response — the gardener compares payloads,
    # and a list of targets has already thrown away the relationship types.
    activity_store.store_release(mbid, inc, {"url-relation-list": [{"target": u} for u in urls]})
    return urls


async def fetch_release_urls_async(
    mbid: str, store: JobStore, *, max_age: timedelta | None = None
) -> list[str]:
    age = _ttl if max_age is None else max_age
    inc = _key(mb_lookup.RELEASE_URL_INCLUDES)
    generation = activity_store.generation()

    async def fetch() -> Release:
        known = await store.cached_release(mbid, inc)
        if known is not None and _fresh(known, age):
            return known.payload
        urls = await mb_lookup.fetch_release_urls_async(mbid)
        payload: Release = {"url-relation-list": [{"target": url} for url in urls]}
        if generation == activity_store.generation():
            await store.store_release(mbid, inc, payload, generation=generation)
        return payload

    if age <= FRESH:
        return _urls_of(await fetch())
    return _urls_of(
        await store.refreshes.run(
            (mbid, inc, age, generation), fetch, completing=album_writes.executing()
        )
    )


def stored_release_urls(mbid: str) -> list[str]:
    """Known release URLs without a request, for applying a reviewed release.

    No stored answer means no known URLs; tag-time recovery can still use the
    file's own Bandcamp comment. Continuing a review must not fetch them.
    """
    cached = _stored(mbid, _key(mb_lookup.RELEASE_URL_INCLUDES))
    return _urls_of(cached.payload) if cached is not None else []


async def stored_release_urls_async(mbid: str, store: JobStore) -> list[str]:
    cached = await store.cached_release(mbid, _key(mb_lookup.RELEASE_URL_INCLUDES))
    return _urls_of(cached.payload) if cached is not None else []


def _urls_of(payload: dict[str, Any]) -> list[str]:
    rels = payload.get("url-relation-list") or []
    return [r["target"] for r in rels if isinstance(r, dict) and r.get("target")]


def _group_key() -> str:
    # Prefixed so a release group's browse can never be mistaken for a release
    # row sharing the table, whatever the includes happen to be.
    return "browse-editions:" + _key(mb_lookup.RELEASE_GROUP_EDITION_INCLUDES)


def fetch_release_group_editions(release_group_mbid: str) -> tuple[list[Release], int]:
    """Browse a release group's releases, always live, and store the page (#618).

    Always fresh: the only readers are the album page, where opening it is how
    the user sees an edit they just made, the artwork picker stepping on to
    another release (#659), and the background check, whose job is to look
    again. The stored page feeds the Library's Possible release mismatch and MB
    contributions filters without a request, and tells the picker which stored
    listings are the group's releases'.

    It records an absence (no release links the store URL) that may be gone by
    tomorrow, so nothing that decides what to offer is served it: the album page
    offers edits only from its own live browse, and a stale filter entry is put
    right by opening the album. Failures propagate and store nothing.
    """
    with timing.warn_if_slow(
        "MusicBrainz release group browse", _SLOW_FETCH, mbid=release_group_mbid
    ):
        releases, total = mb_lookup.browse_release_group_editions(release_group_mbid)
    activity_store.store_release(
        release_group_mbid, _group_key(), {"release-list": releases, "release-count": total}
    )
    return releases, total


async def fetch_release_group_editions_async(
    release_group_mbid: str, store: JobStore
) -> tuple[list[Release], int]:
    """Always browse live; keep the page for the same comparison-only readers."""
    with timing.warn_if_slow(
        "MusicBrainz release group browse", _SLOW_FETCH, mbid=release_group_mbid
    ):
        releases, total = await mb_lookup.browse_release_group_editions_async(release_group_mbid)
    await store.store_release(
        release_group_mbid, _group_key(), {"release-list": releases, "release-count": total}
    )
    return releases, total


def stored_release_group_editions(release_group_mbid: str) -> tuple[list[Release], int] | None:
    """The last stored browse of a release group; never fetches."""
    cached = _stored(release_group_mbid, _group_key())
    return _editions(cached)


async def stored_release_group_editions_async(
    release_group_mbid: str, store: JobStore
) -> tuple[list[Release], int] | None:
    """Await the stored browse without making a provider request."""
    return _editions(await store.cached_release(release_group_mbid, _group_key()))


def _editions(cached: activity_store.CachedRelease | None) -> tuple[list[Release], int] | None:
    if cached is None:
        return None
    releases = list(cached.payload.get("release-list") or [])
    return releases, int(cached.payload.get("release-count", len(releases)))


def fetch_artist(mbid: str) -> dict[str, Any]:
    """Read an artist from MusicBrainz, always live, and keep the answer (#1022).

    Never served from the store: every caller is asking now. Identify writes
    what it gets (#981), the artist page's ↻ exists to look again, and the read
    behind a page drawn from a stale answer asks only once `artist_due` says
    so. What is kept is what an artist page draws: its "MB checked", why an NFO
    has no biography, and the update each NFO is judged to have, which Apply
    writes (#1054). Failures propagate and store nothing.

    Kept under the ID the answer carries and the one asked about (`artist_keys`).
    MusicBrainz answers a merged artist's old ID with the artist it became, so
    the two differ, and both pages need it: the one keyed by the new ID once
    the file names it, and until then the one keyed by the ID the file still
    carries, where the merge is shown (#1054). A release is kept under its new ID
    only, because an album page draws a merge from the fetch that found it. An
    artist page draws from the answer stored under its file's ID, and without
    that row it would show no update and read the artist again on every visit.
    """
    artist = _live_artist(mbid)
    for key in artist_keys(mbid, artist):
        activity_store.store_artist(key, artist)
    return artist


async def fetch_artist_async(mbid: str, store: ArtistStore) -> ArtistRead:
    """The same always-live artist policy, with persistence owned by aiosqlite.

    HTTP waits are native async; a failure never becomes a cache row.
    """
    with timing.warn_if_slow("MusicBrainz artist lookup", _SLOW_FETCH, mbid=mbid):
        artist = await mb_lookup.fetch_artist_async(mbid)
    read = ArtistRead(
        artist, artist_keys(mbid, artist), datetime.now(UTC), activity_store.generation()
    )
    for key in read.keys:
        await store.store_artist(key, artist, fetched_at=read.fetched_at)
    return read


def artist_keys(asked: str, artist: Mapping[str, Any]) -> tuple[str, ...]:
    """The IDs an answer about the artist `asked` is kept under: the one it
    carries, and the one asked about where a merge makes them differ."""
    answered = str(artist.get("id") or asked)
    return (answered,) if answered == asked else (answered, asked)


def _live_artist(mbid: str) -> dict[str, Any]:
    with timing.warn_if_slow("MusicBrainz artist lookup", _SLOW_FETCH, mbid=mbid):
        return mb_lookup.fetch_artist(mbid)


def stored_artist(mbid: str) -> activity_store.CachedArtist | None:
    """The artist's last stored answer; never fetches. Raises
    `activity_store.StoreUnavailableError` when the store can't be read."""
    return activity_store.cached_artist(mbid)


async def artist_due_async(mbid: str, store: ArtistStore) -> bool:
    """The passive read's same freshness policy without borrowing a file worker."""
    cached = await store.cached_artist(mbid)
    return artist_answer_due(cached)


def artist_answer_due(cached: activity_store.CachedArtist | None) -> bool:
    """The same passive-refresh policy for an answer the caller already read."""
    return cached is None or not _fresh(cached, _ttl)


def fetched_at(mbid: str) -> datetime | None:
    """When the album's release payload was last read from MusicBrainz, or None
    if it never has been.

    The album page's "read N ago" (#106) — the affordance that makes a cached
    comparison honest, since a user looking at a diff needs to know whether an
    edit they just made upstream is in it.
    """
    cached = _stored(mbid, _key(mb_lookup.RELEASE_INCLUDES))
    return None if cached is None else cached.fetched_at


async def fetch_times_async(
    store: JobStore, *, mbids: set[str] | None = None
) -> dict[str, datetime]:
    """Release timestamps only, on the application owner's connection.

    Keyed by the release's canonical ID. The gardener's merged-ID cooldown
    handles files still carrying an old ID. Unavailable reads raise so status
    displays can distinguish failure from a genuinely empty history.
    """
    return await store.release_fetch_times(_key(mb_lookup.RELEASE_INCLUDES), mbids=mbids)
