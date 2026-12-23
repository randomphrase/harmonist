"""Cover Art Archive fetcher, and the candidate cache its images are kept in.

Asks the release endpoint first and falls back to the release group, where the
archive very often keeps an album's artwork. What comes back is a CANDIDATE,
held in a cache outside the music library: whether it is written into the
album, and where, is the artwork plan's decision (`artwork.plan`, #469), made
after this module has answered. Nothing here writes into an album directory.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

import httpx

from . import activity_store, images, upstream
from .storage_usage import file_bytes

CAA_BASE = "https://coverartarchive.org"
DEFAULT_TIMEOUT = 30.0
log = logging.getLogger(__name__)


class CoverArtError(Exception):
    @property
    def exc_info(self) -> CoverArtError | None:
        """Keep tracebacks for local faults, including failure to retire cached bytes."""
        return None if isinstance(self, ArchiveRequestError) else self


class ArchiveRequestError(CoverArtError):
    """An upstream failure with a log-safe reason. Local cache failures stay distinct."""


#: The folder-cover names, in the order `cached_cover` prefers them.
COVER_NAMES = ("cover.jpg", "cover.png")


def cached_cover(album_dir: Path) -> Path | None:
    """Return path to a pre-existing cover.{jpg,png} in album_dir, or None."""
    for name in COVER_NAMES:
        p = album_dir / name
        if p.exists():
            return p
    return None


def covers_beside(cover: Path) -> frozenset[str]:
    """The other folder-cover names that exist beside `cover`: a `cover.png`
    that `cached_cover` never shows while a `cover.jpg` is there, and that
    renaming the `cover.jpg` would overwrite (#905)."""
    return frozenset(n for n in COVER_NAMES if n != cover.name and (cover.parent / n).exists())


@dataclass(frozen=True)
class Front:
    """The archive's front cover for one release, with its bytes in hand.

    Bytes rather than a path because the candidate cache can be switched off:
    a tagging that needs the archive's image must still be able to use the one
    it just fetched, whether or not there was anywhere to keep it.
    """

    data: bytes
    mime: str


def cached_front(release_mbid: str, *, release_only: bool = False) -> Front | None:
    """The archive's image for this release from the local cache only, or None.

    No network, so it is safe on every path — the gardener's included. An
    unreadable cache file is logged and treated as absent: the copy is
    disposable, and the archive still has the original.

    `release_only` requires a positive release observation. Group candidates
    and bytes left behind after an absent answer cannot represent this edition.
    """
    if release_only:
        # Import at the boundary: caa_cache itself uses the file helpers here.
        from . import caa_cache

        known = caa_cache.stored(release_mbid)
        if known is None or not known.has_art or known.from_release_group:
            return None
    return _cached_front(release_mbid)


def _mark_used(path: Path) -> None:
    """Tell the cap this image is wanted (#439), by touching it: eviction goes
    least recently used first, and serving it is the use.

    A failure costs only the ordering — the image may go sooner than it should,
    and the archive still has it — so it is logged and kept out of the feed:
    this runs on every album page view, and a banner per view about the order a
    cache empties in is nothing a user could act on.
    """
    try:
        os.utime(path)
    except FileNotFoundError:
        pass  # evicted since it was read; there is nothing left to mark
    except OSError:
        log.warning(
            "could not mark %s as recently used", path, exc_info=True, extra={"_activity": True}
        )


def front_image(
    release_mbid: str,
    release_group_mbid: str | None = None,
    *,
    client: httpx.Client | None = None,
) -> Front | None:
    """The archive's front cover for this release: from the cache, or fetched
    into it.

    Asked by a tagging for an album with no folder cover, which is the one case
    where the archive's image may be written without anyone having looked at the
    album page first — the same single request a tagging has always spent there.
    Always the ORIGINAL: the largest image available is the one Harmonist wants
    (#469), and it is what the page's own check measures, so the tagging and the
    preview compare the same picture.

    Returns None when the archive has no front cover for the release or its
    group. Raises `CoverArtError` when it could not be ASKED (#458): "I could not
    ask" and "there is nothing there" are different answers, and collapsing them
    would let a caller record an outage as a fact about the release.

    Writes nothing into the album. The image goes to the candidate cache, and
    whether it lands anywhere in the library is the artwork plan's decision.
    """
    if (cached := cached_front(release_mbid)) is not None:
        return cached
    targets = [("release", release_mbid)]
    if release_group_mbid:
        targets.append(("release-group", release_group_mbid))

    owns_client = client is None
    http = client or httpx.Client(follow_redirects=True, timeout=DEFAULT_TIMEOUT)

    # The first rung that failed for a reason that is NOT an answer. A 404 says
    # "this release has no front cover" and the loop moves on having learned
    # something; anything else says only that the archive could not be reached,
    # which is not grounds for abandoning the rungs below it (#458). Kept so the
    # caller can still tell the two apart once every rung is exhausted.
    failure: CoverArtError | None = None

    try:
        for kind, mbid in targets:
            url = f"{CAA_BASE}/{kind}/{mbid}/front"
            try:
                resp = http.get(url)
            except httpx.HTTPError as e:
                # WARNING, not ERROR: another rung may still serve this album,
                # and the caller raises if none does. `exc_info` here rather than
                # on the eventual raise — this is where the traceback is.
                log.warning("CAA: %s/%s unreachable (%s)", kind, mbid, e, exc_info=True)
                failure = failure or CoverArtError(f"CAA request failed for {url}: {e}")
                continue

            if resp.status_code == 404:
                log.debug("CAA: no cover for %s/%s (404)", kind, mbid)
                continue
            if resp.is_success:
                ct = resp.headers.get("content-type", "").lower()
                front = Front(data=resp.content, mime="image/png" if "png" in ct else "image/jpeg")
                # Kept under the RELEASE's id even when the group answered, as
                # `check_front` keeps it: the cache holds this release's front
                # cover, wherever the archive filed it.
                cache_image(release_mbid, front.data, front.mime)
                log.debug("CAA: fetched %s/%s (%d bytes)", kind, mbid, len(resp.content))
                return front
            log.warning("CAA: %s/%s returned status %d", kind, mbid, resp.status_code)
            failure = failure or CoverArtError(f"CAA returned status {resp.status_code} for {url}")
        if failure is not None:
            raise failure
        return None
    finally:
        if owns_client:
            http.close()


#: How much of an image to read to find its size. The dimensions live in the
#: JPEG frame header, which sits behind however much EXIF and colour profile the
#: encoder wrote: on a release measured from the dogfood library the header was
#: past 16 KB and inside 64 KB, on a 100 KB file. Generous, and still a fraction
#: of the 200 KB–5 MB the whole image would cost.
MEASURE_BYTES = 65536


def check_front(
    release_mbid: str,
    *,
    release_group_mbid: str | None = None,
    known: activity_store.CachedCoverArt | None = None,
    keep_if_wider_than: int | None = None,
    client: httpx.Client | None = None,
) -> activity_store.CachedCoverArt:
    """Ask the archive what front cover it has, and measure it.

    Asks the RELEASE first and falls back to its RELEASE GROUP, which is where
    the archive very often keeps the artwork — exactly as a tagging's fetch
    (`front_image`) does. Asking only the release made the album page report "no
    front cover" for albums a tagging would happily have fetched one for (#434).

    Returns the answer whatever it is — including "nothing", which is a real
    answer and the commonest one for a private Bandcamp release. The caller
    stores it; re-asking is what the user presses the refresh control for.

    **Conditional, per listing.** `If-None-Match` is sent only against the
    listing the stored etag actually came from (`known.source`): a 304 from the
    other listing would be an answer about a resource nobody asked after, and
    would keep a stale measurement. A release-group answer therefore costs the
    release's 404 again on each re-check, which is a cheap way to notice a
    release that has since gained a cover of its own.

    The second request, when it happens, is a RANGE: the listing carries no
    dimensions, so the only way to answer "is theirs bigger than mine" is to look
    at the image, and `MEASURE_BYTES` of it is enough to reach the frame header.

    The thumbnails are no use for this. `front-1200` returns 200 for a release
    whose original is 350×350 — the archive caps a thumbnail at the original
    rather than upscaling — so their presence says nothing about the size.

    `keep_if_wider_than` is the caller's download threshold. When the archive's
    image beats it, the whole image is fetched and cached for review. Negative
    means any image (missing artwork or a recorded stand-in); None means only
    measure. Both the background worker and the album page use this rule.

    Never raises for an ordinary "no": a 404 is an answer. A transport failure
    does propagate as `CoverArtError`, because "I could not ask" and "there is
    nothing there" must not be recorded as the same thing.
    """
    owns_client = client is None
    http = client or httpx.Client(follow_redirects=True, timeout=DEFAULT_TIMEOUT)
    now = datetime.now(UTC)
    targets = [("release", release_mbid)]
    if release_group_mbid:
        targets.append(("release-group", release_group_mbid))
    try:
        for kind, mbid in targets:
            # The etag belongs to ONE listing. Sending it at the other would ask
            # a question about the wrong resource.
            headers = (
                {"If-None-Match": known.etag}
                if known and known.etag and (known.source or "release") == kind
                else {}
            )
            try:
                listing = http.get(f"{CAA_BASE}/{kind}/{mbid}", headers=headers)
            except httpx.HTTPError as e:
                raise ArchiveRequestError(f"CAA listing {upstream.http_failure(e)}") from e

            if listing.status_code == 304 and known is not None:
                # Unchanged since we last looked. The measurement still stands;
                # retry a missing picture (a previous download may have failed,
                # or the cap evicted it).
                if url := unfetched_winner(release_mbid, known, keep_if_wider_than):
                    fetched = _fetch_and_cache(http, release_mbid, url, known.mime)
                    return replace(known, fetched_at=now, digest=fetched or known.digest)
                return replace(known, fetched_at=now)
            if listing.status_code == 404:
                continue  # this listing has nothing; the next one may
            if not listing.is_success:
                raise ArchiveRequestError(f"CAA listing returned HTTP {listing.status_code}")

            url = _front_url(listing)
            if url is None:
                # Images but no front — a back cover, a booklet. Not a cover to
                # offer, and the group may still have one.
                continue

            # Only a 304 validates the old bytes. Even the same URL may now
            # serve a different image. Retire the old candidate before measuring
            # or fetching: failures and smaller replacements must not leave it
            # available for a plan under the new listing's description.
            _discard_image(release_mbid)
            try:
                head = http.get(url, headers={"Range": f"bytes=0-{MEASURE_BYTES - 1}"})
            except httpx.HTTPError as e:
                raise ArchiveRequestError(f"CAA image {upstream.http_failure(e)}") from e
            if not head.is_success:
                raise ArchiveRequestError(f"CAA image returned HTTP {head.status_code}")
            size = images.dimensions(head.content)
            digest = None
            if keep_if_wider_than is not None and (
                keep_if_wider_than < 0 or (size is not None and size.width > keep_if_wider_than)
            ):
                digest = _fetch_and_cache(http, release_mbid, url, head.headers.get("content-type"))
            return activity_store.CachedCoverArt(
                fetched_at=now,
                etag=listing.headers.get("etag"),
                image_url=url,
                width=size.width if size else None,
                height=size.height if size else None,
                # The WHOLE image's length, off the range response, not what was
                # read: `content-range` states it, and a server that ignored the
                # range states it in `content-length` instead.
                length=_total_length(head),
                mime=head.headers.get("content-type"),
                source=kind,
                digest=digest,
            )
        # Neither listing has a front cover. Recorded so the next check does not
        # ask again — the timestamp says when that was established.
        _discard_image(release_mbid)
        return activity_store.CachedCoverArt(fetched_at=now)
    finally:
        if owns_client:
            http.close()


def unfetched_winner(
    release_mbid: str,
    known: activity_store.CachedCoverArt,
    keep_if_wider_than: int | None,
) -> str | None:
    """The URL of the archive's image when it beats the album's and the cache
    does not hold it, or None.

    The one case a check downloads the whole image for, asked of an answer
    already in hand: a download that failed, or an image the cap has since
    evicted (#439). Either way the measurement still stands and only the picture
    is missing — which the Artwork section needs in order to show the winner and
    offer to write it.

    None when the cache is switched off. There is then nowhere to keep the
    picture, and "missing" would be true forever: every page open would
    download megabytes to throw them away.
    """
    if (
        _caa_root is not None
        and known.image_url
        and keep_if_wider_than is not None
        and (
            keep_if_wider_than < 0 or (known.width is not None and known.width > keep_if_wider_than)
        )
        and cached_image(release_mbid) is None
    ):
        return known.image_url
    return None


def fetch_image(release_mbid: str, url: str, *, client: httpx.Client | None = None) -> Path | None:
    """Fetch the archive's image for this release and keep it. Where it went, or
    None if the cache is switched off.

    For the image that LOST (#448). A losing candidate is deliberately never
    downloaded — bigger is the only thing Harmonist can measure, and spending
    megabytes on a picture nobody will use is the rule #276 set — but bigger is
    not the same as better, and this is a user asking to see the other one.

    Takes the URL rather than looking it up, because the caller has the stored
    answer in hand and re-reading it here would be a second SQLite hit to learn
    something already known.

    Raises `CoverArtError` where `_fetch_and_cache` swallows and logs. The
    difference is who asked: that one runs inside a check whose real answer is
    the measurement, so losing the picture is a footnote. This one IS the
    request, and somebody is waiting to look at the result.
    """
    owns_client = client is None
    http = client or httpx.Client(follow_redirects=True, timeout=DEFAULT_TIMEOUT)
    try:
        try:
            resp = http.get(url)
        except httpx.HTTPError as e:
            raise ArchiveRequestError(f"CAA image {upstream.http_failure(e)}") from e
        if not resp.is_success:
            raise ArchiveRequestError(f"CAA image returned HTTP {resp.status_code}")
        return cache_image(release_mbid, resp.content, resp.headers.get("content-type"))
    finally:
        if owns_client:
            http.close()


def _fetch_and_cache(
    http: httpx.Client, release_mbid: str, url: str, mime: str | None
) -> str | None:
    """Pull the whole image and keep it, returning its digest (#886), or None
    if it could not be fetched. Best-effort: a failure here loses the picture,
    not the measurement that was the point of the check."""
    try:
        full = http.get(url)
    except httpx.HTTPError as error:
        log.warning(
            "could not fetch the archive image for %s: %s",
            release_mbid,
            upstream.http_failure(error),
        )
        return None
    if not full.is_success:
        log.warning("archive image for %s returned %s", release_mbid, full.status_code)
        return None
    cache_image(release_mbid, full.content, mime or full.headers.get("content-type"))
    return images.digest(full.content)


def _front_url(listing: httpx.Response) -> str | None:
    """The URL of the release's front cover, or None if it has no front image."""
    try:
        payload = listing.json()
    except ValueError:
        return None
    images_ = payload.get("images") if isinstance(payload, dict) else None
    if not isinstance(images_, list):
        return None
    for image in images_:
        if isinstance(image, dict) and image.get("front") and isinstance(image.get("image"), str):
            # https, because the listing states http and the browser this ends
            # up in will be on a page served over TLS.
            return str(image["image"]).replace("http://", "https://", 1)
    return None


#: Image types never offered as a candidate, whatever the picker is asked for:
#: the three Picard always leaves out (#659). Stricter than Picard on one
#: point, deliberately — an image carrying any of them is dropped even if it is
#: also marked Front, since a watermarked front is not a cover to embed.
EXCLUDED_TYPES = frozenset({"matrix/runout", "raw/unedited", "watermark"})

#: Which of the archive's thumbnails a candidate is shown from, best first. The
#: archive names them by size and, on older entries, by "small" and "large".
_THUMBNAIL_PREFERENCE = ("500", "large", "250", "small", "1200")


@dataclass(frozen=True)
class Candidate:
    """One image the archive lists, offered to the picker (#659).

    Described, not downloaded: `thumbnail_url` is what it is shown from, and
    `image_url` — the original — is fetched only once it is chosen. Both URLs
    come from the archive's own listing and from nowhere else, so a server-side
    fetch of either can never be pointed somewhere by a request.
    """

    image_id: str
    image_url: str
    thumbnail_url: str
    types: tuple[str, ...]
    front: bool
    #: What the editor who uploaded it wrote about it, or None: how two images
    #: of one type are told apart — which track a Track image is for (#973).
    comment: str | None = None


def fetch_listing(kind: str, mbid: str, *, client: httpx.Client | None = None) -> list[Candidate]:
    """Every image the archive lists for a release or a release group (#659).

    `kind` is "release" or "release-group", as the archive spells its paths.
    An empty list for a 404: the archive has nothing for it, which is an
    answer. Raises `CoverArtError` when it could not be asked (#458).

    One request, and no image is fetched: the listing says where each one and
    its thumbnails are.
    """
    owns_client = client is None
    http = client or httpx.Client(follow_redirects=True, timeout=DEFAULT_TIMEOUT)
    try:
        try:
            resp = http.get(f"{CAA_BASE}/{kind}/{mbid}")
        except httpx.HTTPError as e:
            raise ArchiveRequestError(f"CAA listing {upstream.http_failure(e)}") from e
        return _listing_answer(resp, kind, mbid)
    finally:
        if owns_client:
            http.close()


def _listing_answer(resp: httpx.Response, kind: str, mbid: str) -> list[Candidate]:
    """Interpret the same archive response for sync and async consumers."""
    if resp.status_code == 404:
        return []
    if not resp.is_success:
        raise ArchiveRequestError(f"CAA listing returned HTTP {resp.status_code}")
    try:
        payload = resp.json()
    except ValueError as e:
        raise CoverArtError(f"CAA listing for {kind}/{mbid} was not JSON: {e}") from e
    return parse_listing(payload)


def parse_listing(payload: object) -> list[Candidate]:
    """The candidates in an archive listing, in the archive's order, without
    the types never offered. Entries that are not shaped like an image are
    skipped rather than guessed at."""
    images_ = payload.get("images") if isinstance(payload, dict) else None
    if not isinstance(images_, list):
        return []
    found = []
    for entry in images_:
        if not isinstance(entry, dict) or not isinstance(entry.get("image"), str):
            continue
        types = tuple(str(t).lower() for t in entry.get("types") or () if isinstance(t, str))
        if EXCLUDED_TYPES.intersection(types):
            continue
        image_url = _https(entry["image"])
        listed = entry.get("thumbnails")
        thumbs: dict[str, object] = listed if isinstance(listed, dict) else {}
        thumbnail = next(
            (t for k in _THUMBNAIL_PREFERENCE if isinstance(t := thumbs.get(k), str)), None
        )
        # The archive sends an empty comment for an image nobody wrote one for.
        comment = entry.get("comment")
        found.append(
            Candidate(
                image_id=str(entry.get("id")),
                image_url=image_url,
                thumbnail_url=_https(thumbnail) if thumbnail else image_url,
                types=types,
                front=bool(entry.get("front")),
                comment=(comment.strip() or None) if isinstance(comment, str) else None,
            )
        )
    return found


def candidate_thumbnail(candidate: Candidate, *, client: httpx.Client | None = None) -> Front:
    """A candidate's thumbnail: from the cache, or fetched into it (#659).

    What the picker shows. Served to the browser by Harmonist rather than
    linked to, so opening an album cannot tell the Internet Archive which
    records this user owns — the reason the archive's cover has always been
    served this way (#276). Raises `CoverArtError` when it could not be fetched.
    """
    return _candidate_bytes(f"thumb-{candidate.image_id}", candidate.thumbnail_url, client)


def candidate_image(candidate: Candidate, *, client: httpx.Client | None = None) -> Front:
    """A candidate's original: from the cache, or fetched into it (#659).

    Fetched when the candidate is chosen, because a choice is previewed as the
    plan it makes and a plan is made of the image's exact bytes. Kept apart
    from the thumbnail, which is only what it was shown from. Raises
    `CoverArtError` when it could not be fetched.
    """
    return _candidate_bytes(f"image-{candidate.image_id}", candidate.image_url, client)


def cached_candidate_image(image_id: str) -> Front | None:
    """A candidate's original from the cache only, or None — no network, so
    safe on every render."""
    return _cached_front(f"image-{image_id}")


def _candidate_bytes(key: str, url: str, client: httpx.Client | None) -> Front:
    if (cached := _cached_front(key)) is not None:
        return cached
    data, mime = fetch_bytes(url, client=client)
    cache_image(key, data, mime)
    return Front(data=data, mime=mime)


def _cached_front(key: str) -> Front | None:
    """An image the candidate cache holds under `key`, or None."""
    path = cached_image(key)
    if path is None:
        return None
    try:
        front = Front(data=path.read_bytes(), mime=_mime_of(path))
    except FileNotFoundError:
        # Evicted between the look and the read (#439): the cache's ordinary
        # answer for an image it no longer has, and nothing went wrong.
        return None
    except OSError:
        log.exception("could not read the cached archive image %s", key)
        return None
    _mark_used(path)
    return front


def fetch_bytes(url: str, *, client: httpx.Client | None = None) -> tuple[bytes, str]:
    """One image from the archive, and its type. Raises `CoverArtError` when it
    could not be fetched.

    Every image the picker shows or writes comes through here, by a URL taken
    from an archive listing — which is also what demo mode replaces, so the
    demo library never reaches the real archive.
    """
    owns_client = client is None
    http = client or httpx.Client(follow_redirects=True, timeout=DEFAULT_TIMEOUT)
    try:
        try:
            resp = http.get(url)
        except httpx.HTTPError as e:
            raise CoverArtError(f"CAA image request failed for {url}: {e}") from e
        if not resp.is_success:
            raise CoverArtError(f"CAA returned {resp.status_code} for {url}")
        mime = (
            "image/png" if "png" in resp.headers.get("content-type", "").lower() else "image/jpeg"
        )
        return resp.content, mime
    finally:
        if owns_client:
            http.close()


@dataclass(frozen=True)
class Measure:
    """What an archive image is, without downloading it (#659): its size off
    the header, its whole length and its type. Each part None when the archive
    didn't say."""

    width: int | None
    height: int | None
    length: int | None
    mime: str | None


def measure_candidate(candidate: Candidate, *, client: httpx.Client | None = None) -> Measure:
    """Measure a listed image's original from its first `MEASURE_BYTES` — what
    the archive check does for the one front it weighs, done for an image the
    picker is showing. Raises `CoverArtError` when it could not be fetched."""
    head, length, mime = fetch_head(candidate.image_url, client=client)
    size = images.dimensions(head)
    return Measure(
        width=size.width if size else None,
        height=size.height if size else None,
        length=length,
        mime=mime,
    )


def fetch_head(
    url: str, *, client: httpx.Client | None = None
) -> tuple[bytes, int | None, str | None]:
    """The start of one image from the archive, the whole image's length, and
    its type. Raises `CoverArtError` when it could not be fetched.

    Every measurement the picker makes comes through here, by a URL taken from
    an archive listing — which is also what demo mode replaces, as it replaces
    `fetch_bytes`.
    """
    owns_client = client is None
    http = client or httpx.Client(follow_redirects=True, timeout=DEFAULT_TIMEOUT)
    try:
        try:
            resp = http.get(url, headers={"Range": f"bytes=0-{MEASURE_BYTES - 1}"})
        except httpx.HTTPError as e:
            raise CoverArtError(f"CAA image request failed for {url}: {e}") from e
        if not resp.is_success:
            raise CoverArtError(f"CAA returned {resp.status_code} for {url}")
        return resp.content, _total_length(resp), resp.headers.get("content-type")
    finally:
        if owns_client:
            http.close()


def _https(url: str) -> str:
    """The archive's listing states http; the page these end up behind is
    served over TLS."""
    return url.replace("http://", "https://", 1)


def _total_length(resp: httpx.Response) -> int | None:
    """The full image's byte length, however the server answered the range."""
    content_range = resp.headers.get("content-range", "")
    if "/" in content_range:
        total = content_range.rsplit("/", 1)[-1].strip()
        if total.isdigit():
            return int(total)
    length = resp.headers.get("content-length")
    return int(length) if length and length.isdigit() and resp.status_code == 200 else None


# ---------------------------------------------------------------------------
# The candidate cache (#276)
# ---------------------------------------------------------------------------
#
# The archive's image, kept so it can be SHOWN beside the album's own and
# written if it wins. One file per release, named for the release — not
# content-addressed like `artwork_store`, because there is nothing to
# deduplicate: two releases sharing a cover is not a thing that happens, and a
# release has exactly one current front cover.
#
# The deeper difference from `artwork_store` is what eviction costs. That store
# holds the ONLY copy of something the user had, so dropping a file breaks a
# promise (#408). These are copies of something the archive still has, so
# dropping one costs a re-fetch and nothing else — which is why this needs no
# per-album retention, no protected set, and no undo semantics. Deleting the
# whole directory is safe at any moment.
#
# Which is also why it is bounded by a byte cap alone (#439). The album page's
# own check fills it now (#436) — one image per album opened whose archive
# cover beats what the album carries — so browsing an adopted library of legacy
# rips is enough to grow it, and "how much disk is this costing me" is the
# question a user actually asks. Least recently used goes first, and eviction
# here is housekeeping, not a broken promise.

#: Default cap. Around a thousand archive originals — the albums somebody has
#: looked at lately, which are the ones whose pictures are worth having to hand.
#: A hundred was too few: browsing a large library would keep evicting and
#: re-downloading the same images. Separate from `artwork_store`'s budget for
#: the only copies of replaced artwork.
DEFAULT_CACHE_MAX_BYTES = 1024 * 1024 * 1024

_caa_root: Path | None = None
_caa_max_bytes: int = DEFAULT_CACHE_MAX_BYTES


def configure_cache(root: Path | None, *, max_bytes: int = DEFAULT_CACHE_MAX_BYTES) -> None:
    """Point the candidate cache at `root` (created on demand), capped at
    `max_bytes`. None — or a zero cap — disables it: every call becomes a
    no-op, and the archive's image simply is not shown."""
    global _caa_root, _caa_max_bytes
    _caa_root = root if max_bytes > 0 else None
    _caa_max_bytes = max_bytes


def cache_usage(root: Path) -> tuple[int | None, int]:
    """Settings measures the configured directory even when caching is disabled."""
    return file_bytes(root), _caa_max_bytes


def cache_image(release_mbid: str, data: bytes, mime: str | None) -> Path | None:
    """Keep the archive's image for this release. Returns where, or None.

    Best-effort by design: a cache that cannot be
    written must not fail the check the user asked for. They lose a thumbnail,
    not an answer.
    """
    root = _caa_root
    if root is None or not _is_mbid(release_mbid):
        return None
    path = root / f"{release_mbid}{'.png' if mime and 'png' in mime.lower() else '.jpg'}"
    try:
        root.mkdir(parents=True, exist_ok=True)
        # Temp file then rename, so a crash cannot leave a half-image behind a
        # name that claims to be complete — as everywhere else Harmonist writes.
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_bytes(data)
        # One current candidate, including when the archive changes format.
        # Remove the alternate before publishing, so an old JPEG cannot shadow
        # the new PNG in cached_image.
        path.with_suffix(".jpg" if path.suffix == ".png" else ".png").unlink(missing_ok=True)
        os.replace(tmp, path)
    except OSError:
        log.exception("could not cache the Cover Art Archive image for %s", release_mbid)
        return None
    _evict_over_cap(root, keep=path)
    return path


def _evict_over_cap(root: Path, *, keep: Path) -> None:
    """Drop the least recently used images until the cache is under its cap
    (#439).

    Least recently USED rather than written: `cached_front` touches an image
    each time it serves one, so an album somebody keeps opening keeps its
    picture and one looked at months ago gives it up.

    Never `keep`, the image just written. It is here because a page is about to
    show it or a tagging to write it, and evicting it would spend the download on
    nothing. An image larger than the whole cap is therefore held on its own,
    and the cap is exceeded by at most that one image until the next write.

    Not audited, and deliberately — the same call `_discard_image` makes. These
    are copies of something the archive still has, never anything of the user's,
    and a record per eviction would bury the audit log in housekeeping.

    Temporary files are left alone: one may be another write in flight, and
    removing it would fail that write rather than tidy anything.
    """
    entries: list[tuple[Path, os.stat_result]] = []
    try:
        for path in root.iterdir():
            if path.suffix not in (".jpg", ".png"):
                continue
            try:
                entries.append((path, path.stat()))
            except FileNotFoundError:
                continue  # retired or evicted by another request since the listing
    except OSError:
        log.warning("could not read the archive image cache to enforce its cap", exc_info=True)
        return
    total = sum(st.st_size for _, st in entries)
    failed = 0
    for path, st in sorted(entries, key=lambda e: e[1].st_mtime):
        if total <= _caa_max_bytes:
            break
        if path == keep:
            continue
        try:
            path.unlink(missing_ok=True)
        except OSError:
            # Loud once, then counted: a cache that cannot shrink grows past its
            # cap, which is worth knowing and not worth a traceback per file.
            if not failed:
                log.warning("could not evict %s from the archive image cache", path, exc_info=True)
            failed += 1
            continue
        total -= st.st_size
        log.debug("evicted %s from the archive image cache", path.name)
    if failed > 1:
        log.warning("%d archive images could not be evicted; the cache is over its cap", failed)


def _discard_image(release_mbid: str) -> None:
    """Retire disposable candidate bytes, never artwork in the music library.

    A failed invalidation must fail the check: publishing new measurements
    while the old candidate remains would make the refresh misleading.
    """
    root = _caa_root
    if root is None or not _is_mbid(release_mbid):
        return
    try:
        for suffix in (".jpg", ".png"):
            (root / f"{release_mbid}{suffix}").unlink(missing_ok=True)
    except OSError as e:
        raise CoverArtError(
            f"could not retire the cached archive image for {release_mbid}: {e}"
        ) from e


def held_digest(release_mbid: str) -> str | None:
    """The digest of this release's cached image, or None if none is held.

    For a stored answer that predates recording one (#886). An unreadable
    file is logged and treated as absent, as everywhere this cache is read:
    the caller then falls back to the front's length and dimensions.
    """
    path = cached_image(release_mbid)
    if path is None:
        return None
    try:
        return images.digest(path.read_bytes())
    except FileNotFoundError:
        return None  # evicted since it was found
    except OSError:
        log.warning("could not read the cached archive image %s", path, exc_info=True)
        return None


def cached_image(release_mbid: str) -> Path | None:
    """Where this release's archive image is held locally, or None."""
    root = _caa_root
    if root is None or not _is_mbid(release_mbid):
        return None
    for suffix in (".jpg", ".png"):
        path = root / f"{release_mbid}{suffix}"
        if path.exists():
            return path
    return None


def _is_mbid(value: str) -> bool:
    """Guard the path join: the id reaches here from a sidecar, and a value
    carrying a separator must never become a filename.

    A CHARACTER guard, not a format one. Real release ids are UUIDs, but
    Harmonist's own fixtures and demo library use short readable ids, and a
    regex demanding 36 hex characters would silently disable the cache for every
    one of them — a check that appears to work and quietly stores nothing. What
    matters here is only that the value cannot escape the directory.
    """
    return bool(_SAFE_ID.fullmatch(value))


#: An id safe to use as a filename: no separators, no traversal, bounded.
_SAFE_ID = re.compile(r"(?!\.)[A-Za-z0-9._-]{1,64}")


def _mime_of(path: Path) -> str:
    return "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
