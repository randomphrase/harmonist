"""What an artist NFO lacks that Harmonist can fill in, and why it couldn't.

Identifying an artist (#1018) and reading it from MusicBrainz again (#1022)
both fill in a biography where the file has none, from the Wikipedia article
MusicBrainz's Wikidata link leads to, and a picture where the folder has none
(#1020), from fanart.tv or else the image Wikidata gives the same item. What
each lookup found is kept beside the artist's stored answer, so the artist page
can say why there is none without asking anyone when it is drawn. The
background pass looks pictures up by themselves, a few artists at a time
(`picture`, #1303).

A biography found is kept whole, text and all (#1074). The artist read behind
a page and the background update check look one up too, and offer it as an
update rather than writing it, so Apply writes the text that was shown without
asking Wikipedia again. It's kept for the item it was found through, and says
nothing once MusicBrainz links another.

The lookups don't wait on each other where they needn't. fanart.tv needs only
the artist's ID, so it is asked while MusicBrainz is; the biography and the
Commons picture both follow MusicBrainz's answer, and are asked side by side.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any

import httpx

from . import (
    activity_store,
    artist_images,
    artist_nfo,
    fanart_tv,
    images,
    nfo_history,
    retry_after,
    wikimedia,
)
from .artist_store import ArtistRead, ArtistStore

log = logging.getLogger(__name__)

#: Keeps a failed lookup's detail out of the Activity feed: the action it was
#: part of reports the failure there itself.
_LOG_ONLY = {"_activity": True}

#: How long fetching a picture may take, as for the lookups that found it.
_TIMEOUT = httpx.Timeout(10.0)


class PictureFetchError(Exception):
    """A picture a service named couldn't be fetched, or is too large to
    write."""

    def __init__(self, message: str, wait: timedelta | None = None) -> None:
        super().__init__(message)
        #: How long the service asked to be left alone, if it said.
        self.wait = wait


@dataclass(frozen=True)
class Asking:
    """What the lookups are asked with, from the configuration."""

    languages: Sequence[str]
    user_agent: str
    #: The user's own fanart.tv key, which gets them newer pictures. Optional.
    fanart_key: str = ""


@dataclass(frozen=True)
class Filled:
    """What the lookups found to fill in: the biography, or none, and whether
    its lookup failed rather than found nothing; and the picture, or none, and
    which service failed if one did."""

    biography: wikimedia.Biography | None = None
    failed: bool = False
    picture: nfo_history.NewPicture | None = None
    picture_failed: str | None = None
    biography_lookup: Mapping[str, Any] | None = None
    picture_lookup: Mapping[str, Any] | None = None
    #: The Wikidata item the biography was found through, which its write
    #: records beside the article (#1074).
    item: str | None = None
    #: How long the service in `picture_failed` asked to be left alone, if it
    #: said, which the background pass keeps to (#1303).
    wait: timedelta | None = None

    async def keep(self, read: ArtistRead, store: ArtistStore) -> None:
        """Publish lookup observations through SQLite with the accepted completion,
        beside each copy of the answer they were made for (`mb_cache.artist_keys`).

        Gathering inputs has a deadline; recording their explanation must not
        make a completed optional result disappear when that deadline expires.
        """
        for mbid in read.keys:
            await store.keep_lookups(
                mbid, read=read, biography=self.biography_lookup, picture=self.picture_lookup
            )

    @property
    def wanted(self) -> dict[str, str]:
        """What to write into the file: the biography as HTML, the form the
        players read it in."""
        found = self.biography
        return {"biography": artist_nfo.biography_html(found.text)} if found else {}

    @property
    def credits(self) -> dict[str, nfo_history.Credit]:
        found = self.biography
        if found is None:
            return {}
        return {"biography": nfo_history.Credit(found.url, found.revision, self.item)}


@dataclass(frozen=True)
class Found:
    """A biography a lookup found and kept beside the artist's stored answer
    (#1074): what an update offers, and what Apply writes."""

    item: str
    text: str
    url: str
    revision: str

    @property
    def html(self) -> str:
        """As a write puts it in the file."""
        return artist_nfo.biography_html(self.text)

    @property
    def credit(self) -> nfo_history.Credit:
        return nfo_history.Credit(self.url, self.revision, self.item)


def found(stored: activity_store.CachedArtist | None) -> Found | None:
    """The biography the last lookup found, while it's for the item MusicBrainz
    links the artist to in the stored answer (#1074). None for a lookup about
    another item, one that found no article or failed, and one kept before the
    text was, which has none to offer."""
    if stored is None:
        return None
    item = wikimedia.wikidata_item(stored.payload)
    lookup = stored.biography or {}
    if item is None or lookup.get("item") != item or lookup.get("status") != "found":
        return None
    text, url, revision = (lookup.get(key) for key in ("text", "url", "revision"))
    if not (isinstance(text, str) and isinstance(url, str) and isinstance(revision, str)):
        return None
    return Found(item, text, url, revision) if text.strip() else None


def answered(lookup: Mapping[str, Any] | None, item: str, languages: Sequence[str]) -> bool:
    """Whether the lookup kept beside an answer already answers for `item` in
    `languages`, so a read behind a page or the update check needn't ask
    Wikipedia again (#1074): a biography found, or none. A failure doesn't,
    and is asked again, as is one found before its text was kept, which an
    update can't offer. Identify and ↻ always ask: they're the user asking."""
    if (
        lookup is None
        or lookup.get("item") != item
        or list(lookup.get("languages") or ()) != list(languages)
    ):
        return False
    status = lookup.get("status")
    return status == "missing" or (status == "found" and bool(lookup.get("text")))


@dataclass(frozen=True)
class _Found:
    """What one picture lookup found: a picture, none, or a failure."""

    picture: nfo_history.NewPicture | None = None
    failed: str | None = None
    lookup: Mapping[str, Any] | None = None
    wait: timedelta | None = None


async def fill(
    requested: str,
    read: Callable[[], Awaitable[Mapping[str, Any]]],
    *,
    lacks_biography: bool,
    lacks_picture: bool,
    asking: Asking,
    client: httpx.AsyncClient,
    deadline: float,
) -> tuple[Mapping[str, Any], Filled]:
    """MusicBrainz's answer for the artist `requested`, from `read`, and what
    to fill into its NFO from elsewhere: a biography where the file lacks one,
    and a picture where its folder does.

    fanart.tv is asked while MusicBrainz is. If MusicBrainz answers with
    another artist, the one `requested` was merged into, fanart.tv is asked
    about that one instead. Raises whatever `read` raises, and then nothing
    else is waited for.

    `read` keeps to `deadline` itself: ↻'s read looks a biography up after
    MusicBrainz answers (#1074), and a lookup cut short by the deadline is a
    failed lookup, which a timeout around the whole read would turn into a
    failed read.
    """
    error: BaseException | None = None
    async with asyncio.TaskGroup() as group:
        early = (
            group.create_task(_fanart(requested, asking, client, deadline))
            if lacks_picture and fanart_tv.available(asking.fanart_key)
            else None
        )
        try:
            answer = await read()
        except BaseException as exc:
            # Join speculative HTTP work before propagating the original
            # identity failure (including cancellation), not an ExceptionGroup.
            error = exc
            if early is not None:
                early.cancel()
        else:
            mbid = str(answer.get("id") or requested)
            if early is not None and mbid != requested:
                early.cancel()
                early = group.create_task(_fanart(mbid, asking, client, deadline))
            told = (
                group.create_task(
                    biography(
                        mbid,
                        answer,
                        languages=asking.languages,
                        user_agent=asking.user_agent,
                        client=client,
                        deadline=deadline,
                    )
                )
                if lacks_biography
                else None
            )
            pictured = (
                group.create_task(_picture(mbid, answer, early, asking, client, deadline))
                if lacks_picture
                else None
            )
    if error is not None:
        raise error
    found = pictured.result() if pictured is not None else _Found()
    said = told.result() if told is not None else Filled()
    return answer, Filled(
        said.biography,
        said.failed,
        found.picture,
        found.failed,
        said.biography_lookup,
        found.lookup,
        said.item,
        found.wait,
    )


async def picture(
    mbid: str,
    answer: Mapping[str, Any],
    *,
    asking: Asking,
    client: httpx.AsyncClient,
    deadline: float,
) -> Filled:
    """Only the picture `fill` would find, from MusicBrainz's stored `answer`:
    the background pass's lookup (#1303), which has nothing to ask MusicBrainz."""
    mbid = str(answer.get("id") or mbid)
    first = (
        _fanart(mbid, asking, client, deadline) if fanart_tv.available(asking.fanart_key) else None
    )
    found = await _picture(mbid, answer, first, asking, client, deadline)
    return Filled(
        picture=found.picture,
        picture_failed=found.failed,
        picture_lookup=found.lookup,
        wait=found.wait,
    )


async def _fanart(mbid: str, asking: Asking, client: httpx.AsyncClient, deadline: float) -> _Found:
    """fanart.tv's picture of the artist `mbid`, fetched."""
    try:
        async with asyncio.timeout_at(deadline):
            thumb = await fanart_tv.artist_thumb(
                mbid, personal_key=asking.fanart_key, user_agent=asking.user_agent, client=client
            )
            data = (
                await download_picture(thumb.url, user_agent=asking.user_agent, client=client)
                if thumb
                else None
            )
    except (fanart_tv.FanartError, PictureFetchError, TimeoutError) as exc:
        log.warning(
            "could not fetch a picture of %s from fanart.tv: %s", mbid, exc, extra=_LOG_ONLY
        )
        return _Found(failed="fanart.tv", wait=getattr(exc, "wait", None))
    if thumb is None or data is None:
        return _Found()
    return _Found(nfo_history.NewPicture(data, fanart_credit(thumb), thumb.url))


def fanart_credit(thumb: fanart_tv.Thumb) -> nfo_history.PictureCredit:
    return nfo_history.PictureCredit("fanart.tv", thumb.page, author=thumb.copyright)


def commons_credit(picture: wikimedia.CommonsPicture) -> nfo_history.PictureCredit:
    return nfo_history.PictureCredit(
        "Wikimedia Commons",
        picture.page,
        author=picture.author,
        licence=picture.licence,
        licence_url=picture.licence_url,
    )


async def _picture(
    mbid: str,
    answer: Mapping[str, Any],
    early: Awaitable[_Found] | None,
    asking: Asking,
    client: httpx.AsyncClient,
    deadline: float,
) -> _Found:
    """The picture to fill in: fanart.tv's, or failing that, the image
    Wikidata gives the item MusicBrainz links the artist to. A failure at
    fanart.tv is a failure, not a reason to take Commons' picture instead:
    filling in only where there is none means the second choice would stand
    for good. What it found is kept with the artist's stored answer."""
    if early is not None:
        found = await early
        if found.picture is not None or found.failed:
            return _picture_lookup(found, source="fanart.tv")
    item = wikimedia.wikidata_item(answer)
    if item is None:
        return _Found(lookup=_looked("missing", item=None))
    try:
        async with asyncio.timeout_at(deadline):
            found_on_commons = await wikimedia.picture(
                item, user_agent=asking.user_agent, client=client
            )
            data = (
                await download_picture(
                    found_on_commons.url, user_agent=asking.user_agent, client=client
                )
                if found_on_commons
                else None
            )
    except (wikimedia.WikimediaError, PictureFetchError, TimeoutError) as exc:
        log.warning("could not fetch a picture of %s from Commons: %s", item, exc, extra=_LOG_ONLY)
        found = _Found(failed="Wikimedia Commons", wait=getattr(exc, "wait", None))
        return _picture_lookup(found, source="Wikimedia Commons")
    if found_on_commons is None or data is None:
        return _Found(lookup=_looked("missing", item=item))
    found = _Found(nfo_history.NewPicture(data, commons_credit(found_on_commons)))
    return _picture_lookup(found, source="Wikimedia Commons")


def _picture_lookup(found: _Found, *, source: str) -> _Found:
    return replace(found, lookup=_looked("failed" if found.failed else "found", service=source))


def _looked(status: str, **about: str | None) -> dict[str, Any]:
    """What a picture lookup keeps: what it came to, and when it was made,
    which paces the next one (#1303)."""
    return {"status": status, **about, "at": artist_images.utcnow().isoformat()}


async def download_picture(url: str, *, user_agent: str, client: httpx.AsyncClient) -> bytes | None:
    """The picture at `url`, an address a service's answer gave and its module
    checked, or None when it isn't a JPEG or a PNG, the only pictures written.
    A redirect isn't followed, since it could lead anywhere. Raises
    `PictureFetchError` when it can't be fetched or is over the size Harmonist
    shows."""
    data = bytearray()
    try:
        async with client.stream(
            "GET",
            url,
            headers={"User-Agent": user_agent},
            follow_redirects=False,
            timeout=_TIMEOUT,
        ) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                data += chunk
                if len(data) > artist_nfo.IMAGE_LIMIT:
                    raise PictureFetchError(f"{url} is over {artist_nfo.IMAGE_LIMIT} bytes")
    except httpx.HTTPError as exc:
        raise PictureFetchError(f"{url}: {exc}", retry_after.of(exc)) from exc
    return bytes(data) if images.mime_of(bytes(data)) is not None else None


async def biography(
    mbid: str,
    answer: Mapping[str, Any],
    *,
    languages: Sequence[str],
    user_agent: str,
    client: httpx.AsyncClient,
    deadline: float,
) -> Filled:
    """The biography for the artist MusicBrainz answered with as `answer`: the
    introduction of the article its Wikidata item links to, in the first of
    `languages` that has one. Never found by name, so without a Wikidata link
    on MusicBrainz there is none, and Wikipedia isn't asked.

    What it found, the text included (#1074), is kept with the artist's stored
    answer, which the caller has stored already. Running out of time by
    `deadline` is a failed lookup, as Wikipedia failing is."""
    item = wikimedia.wikidata_item(answer)
    if item is None:
        return Filled()
    try:
        async with asyncio.timeout_at(deadline):
            found = await wikimedia.biography(
                item, languages=languages, user_agent=user_agent, client=client
            )
    except (wikimedia.WikimediaError, TimeoutError) as exc:
        log.warning("could not fetch a biography for %s: %s", item, exc, extra=_LOG_ONLY)
        return Filled(
            failed=True, biography_lookup=_biography_lookup(item, languages, "failed"), item=item
        )
    return Filled(
        biography=found,
        biography_lookup=_biography_lookup(item, languages, "found" if found else "missing", found),
        item=item,
    )


def note(stored: activity_store.CachedArtist | None) -> str | None:
    """Why a file with no biography has none, from the artist's stored answer:
    the last word on it, as of when MusicBrainz was read. None when nothing
    says why, such as an artist never read, or a lookup about an item
    MusicBrainz no longer links."""
    if stored is None:
        return None
    item = wikimedia.wikidata_item(stored.payload)
    if item is None:
        return "MusicBrainz links no Wikidata item"
    lookup = stored.biography or {}
    if lookup.get("item") != item:
        return None
    if lookup.get("status") == "missing":
        return f"No Wikipedia article in {' or '.join(lookup.get('languages') or ())}"
    if lookup.get("status") == "failed":
        return "Wikipedia couldn't be reached"
    return None


def unlinked(stored: activity_store.CachedArtist | None) -> bool:
    """Whether MusicBrainz, as last read, links the artist to no Wikidata item:
    the one reason for no biography the user can put right, on MusicBrainz
    (#1025). False for an artist never read, since nothing says so yet."""
    return stored is not None and wikimedia.wikidata_item(stored.payload) is None


def picture_note(stored: activity_store.CachedArtist | None) -> str | None:
    """Why an identified artist has no picture, from what the last read
    found (#1020). None when nothing says why: an artist not read since
    pictures were looked up, or one whose picture was found and has since
    been taken away."""
    lookup = (stored.picture if stored else None) or {}
    status = lookup.get("status")
    if status == "failed":
        return f"{lookup.get('service') or 'A service'} couldn't be reached"
    if status == "missing":
        if lookup.get("item"):
            return "None on fanart.tv or Wikimedia Commons"
        return "None on fanart.tv, and MusicBrainz links no Wikidata item"
    return None


def _biography_lookup(
    item: str, languages: Sequence[str], status: str, found: wikimedia.Biography | None = None
) -> dict[str, Any]:
    """What a lookup for `item` in `languages` keeps: its status, and for a
    biography `found`, its text and the article it's from (#1074)."""
    lookup: dict[str, Any] = {"item": item, "languages": list(languages), "status": status}
    if found is not None:
        lookup |= {"text": found.text, "url": found.url, "revision": found.revision}
    return lookup
