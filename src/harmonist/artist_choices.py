"""The images an artist's page offers to choose from (#1400).

Filling an image in takes the one image that needs no choosing (`artist_fill`).
A person choosing is offered everything both services have: fanart.tv's artist
thumbnails, then the images Wikidata lists for the item MusicBrainz links the
artist to. Each service is asked when the page's Image section is opened, and
an image is fetched when it's shown.

What they listed and the images fetched are kept in memory only. Nothing else
in Harmonist reads either, and losing them costs asking again. A request names
an image by an ID made here from a listing, never by an address, so it can't
have Harmonist fetch anything the services didn't list.

All of it is used on the application's event loop only.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any, Final

import httpx

from . import artist_fill, artist_images, fanart_tv, wikimedia
from .async_shared import Shared
from .formats import EmbeddedArt
from .nfo_history import PictureCredit, picture_name

log = logging.getLogger(__name__)

FANART: Final = "fanart.tv"
COMMONS: Final = "Wikimedia Commons"
#: What says which Wikidata item is the artist's, and so has to be read first.
MUSICBRAINZ: Final = "MusicBrainz"

#: What the image of an artist without one is called.
NO_IMAGE_NAME: Final = "artist.jpg"

#: How long a listing is used before opening the section asks again: as long
#: as an artist without an image waits to be looked up again (#1303).
FRESH_FOR = artist_images.RECHECK_AFTER

#: How long asking one service, or fetching one image, may take in all.
SECONDS = 30.0

#: How many artists' listings are kept, and how many bytes of images: enough
#: for an evening of choosing, on a NAS with little memory to spare.
_LISTINGS = 200
_IMAGE_BYTES = 32 * 1024 * 1024

#: The page says a lookup failed, so the log's line stays out of Activity.
_LOG_ONLY = {"_activity": True}


@dataclass(frozen=True)
class Candidate:
    """One image a service lists, and what crediting it needs."""

    url: str
    credit: PictureCredit

    @property
    def id(self) -> str:
        """What a request names it by."""
        return hashlib.sha256(self.url.encode()).hexdigest()[:16]

    @property
    def address(self) -> str:
        """What the artist's NFO gives for it (`NewPicture.address`)."""
        return self.url if self.credit.source == FANART else ""


@dataclass(frozen=True)
class Fetched:
    """A candidate's image: the bytes that would be written, and what they are."""

    data: bytes
    art: EmbeddedArt


@dataclass(frozen=True)
class Listing:
    """What the services listed for one artist."""

    #: The artist and the Wikidata item they were asked about.
    about: tuple[str, str | None]
    candidates: tuple[Candidate, ...] = ()
    #: The services that couldn't be asked. What they listed last time, if
    #: anything, is still among the candidates.
    failed: tuple[str, ...] = ()
    #: When every service last answered, or None if they never all have.
    at: datetime | None = None

    def get(self, id_: str) -> Candidate | None:
        return next((c for c in self.candidates if c.id == id_), None)

    @property
    def fresh(self) -> bool:
        """Whether opening the section can show this without asking again."""
        return (
            not self.failed and self.at is not None and artist_images.utcnow() - self.at < FRESH_FOR
        )


@dataclass(frozen=True)
class Current:
    """The image the artist has now, as just read: what a chosen one replaces."""

    path: Path
    art: EmbeddedArt
    #: Where it came from, while it's the file Harmonist wrote.
    credit: PictureCredit | None = None


@dataclass(frozen=True)
class Section:
    """What an artist page's Image section shows."""

    #: What the services listed, or None before they've been asked.
    listing: Listing | None
    current: Current | None
    #: The NFO gives no address for the image (#1433), which one from fanart.tv
    #: has, so that applying the image the artist has already adds it.
    lacks_address: bool = False
    #: The image chosen, and its bytes' facts, until it's applied or dropped.
    chosen: Candidate | None = None
    incoming: EmbeddedArt | None = None
    #: The image the picker shows.
    shown: Candidate | None = None
    #: The images fetched so far, by candidate ID. Another's facts are asked
    #: for once it's shown.
    facts: Mapping[str, EmbeddedArt] = field(default_factory=dict)
    #: The services are to be asked, now that the section is on screen.
    due: bool = False

    @property
    def showing(self) -> str:
        """The digest of the image the artist has, which Apply sends back."""
        return self.current.art.digest if self.current else ""

    def unchanged(self, candidate: Candidate) -> bool:
        """Whether using it would change nothing: the artist has it, or it's
        the one chosen. Not known until it has been fetched."""
        art = self.facts.get(candidate.id)
        return candidate == self.chosen or (
            art is not None
            and has_already(candidate, art, self.showing, lacks_address=self.lacks_address)
        )

    @property
    def adds_address(self) -> bool:
        """Whether applying the chosen image adds its address and nothing else."""
        return self.incoming is not None and self.incoming.digest == self.showing

    @property
    def written_name(self) -> str:
        """What the chosen image is written as, where that isn't the name of
        the one it's shown beside, or "" where it is."""
        if self.incoming is None:
            return ""
        name = picture_name(self.incoming.mime)
        return name if name != self.name else ""

    @property
    def name(self) -> str:
        return self.current.path.name if self.current else NO_IMAGE_NAME


def has_already(
    candidate: Candidate, art: EmbeddedArt, showing: str, *, lacks_address: bool
) -> bool:
    """Whether the artist, whose image has the digest `showing`, has nothing to
    gain from this one, fetched as `art`: it's the same image, and there's no
    address of it to add to an NFO that `lacks_address` (#1433)."""
    return art.digest == showing and not (lacks_address and candidate.address)


class Choices:
    """The listings and images held for the artists being looked at."""

    def __init__(self) -> None:
        self._listings: OrderedDict[str, Listing] = OrderedDict()
        self._images: OrderedDict[str, Fetched] = OrderedDict()
        self._asking = Shared[tuple[str, str | None], Listing]("Artist image listing")
        self._fetching = Shared[str, Fetched]("Artist image")

    def known(self, mbid: str, answer: Mapping[str, Any] | None) -> Listing | None:
        """What is held about the artist, however old, without asking anyone:
        None where nothing is, or where it was about another Wikidata item."""
        held = self._listings.get(mbid)
        return held if held is not None and held.about == _about(mbid, answer) else None

    async def listing(
        self,
        mbid: str,
        answer: Mapping[str, Any] | None,
        *,
        asking: artist_fill.Asking,
        client: httpx.AsyncClient,
        check: bool = False,
        again: bool = False,
    ) -> Listing:
        """What there is to choose from for the artist `mbid`, of whom
        MusicBrainz said `answer`: None where it couldn't be read, so whether
        it links a Wikidata item isn't known.

        Asks the services where nothing is held about them, with `check` also
        where what's held isn't fresh, and always with `again`. Nothing else
        in the section asks, so a service that's down is waited for once and
        not at every press."""
        about = _about(mbid, answer)
        held = self.known(mbid, answer)
        if held is not None and not again and (held.fresh or not check):
            self._listings.move_to_end(mbid)
            return held
        found = await self._asking.run(about, partial(self._ask, about, held, asking, client))
        if answer is None:
            found = replace(found, failed=(*found.failed, MUSICBRAINZ), at=None)
        self._listings[mbid] = found
        self._listings.move_to_end(mbid)
        while len(self._listings) > _LISTINGS:
            self._listings.popitem(last=False)
        return found

    async def _ask(
        self,
        about: tuple[str, str | None],
        held: Listing | None,
        asking: artist_fill.Asking,
        client: httpx.AsyncClient,
    ) -> Listing:
        artist, item = about
        services: dict[str, Callable[[], Awaitable[list[Candidate]]]] = {}
        if fanart_tv.available(asking.fanart_key):
            services[FANART] = partial(_on_fanart, artist, asking, client)
        if item is not None:
            services[COMMONS] = partial(_on_commons, item, asking, client)
        answers = await asyncio.gather(
            *(_answered(name, artist, ask) for name, ask in services.items())
        )
        candidates: list[Candidate] = []
        failed: list[str] = []
        for name, answered in zip(services, answers, strict=True):
            if answered is None:
                failed.append(name)
                candidates += (
                    [c for c in held.candidates if c.credit.source == name] if held else []
                )
            else:
                candidates += answered
        return Listing(
            about,
            tuple({c.id: c for c in candidates}.values()),
            tuple(failed),
            (held.at if held else None) if failed else artist_images.utcnow(),
        )

    def held(self, candidate: Candidate) -> Fetched | None:
        """The image, if it has been fetched and is still here."""
        image = self._images.get(candidate.id)
        if image is not None:
            self._images.move_to_end(candidate.id)
        return image

    async def image(
        self, candidate: Candidate, *, asking: artist_fill.Asking, client: httpx.AsyncClient
    ) -> Fetched:
        """The image itself, a JPEG or a PNG, fetched unless it's here. Raises
        `artist_fill.PictureFetchError`."""
        image = self.held(candidate)
        if image is not None:
            return image
        return await self._fetching.run(
            candidate.id,
            partial(self._fetch, candidate, asking, client),
            quiet=(artist_fill.PictureFetchError,),
        )

    async def _fetch(
        self, candidate: Candidate, asking: artist_fill.Asking, client: httpx.AsyncClient
    ) -> Fetched:
        try:
            async with asyncio.timeout(SECONDS):
                data = await artist_fill.download_picture(
                    candidate.url, user_agent=asking.user_agent, client=client
                )
        except TimeoutError as exc:
            raise artist_fill.PictureFetchError(
                f"{candidate.url} took over {SECONDS:.0f} seconds"
            ) from exc
        if data is None:
            raise artist_fill.PictureFetchError(f"{candidate.url} isn't a JPEG or a PNG")
        # Hashed and measured once, off the loop: an image can be 20 MiB.
        image = Fetched(data, await asyncio.to_thread(EmbeddedArt.of, data, "image/jpeg"))
        self._images[candidate.id] = image
        while sum(i.art.length for i in self._images.values()) > _IMAGE_BYTES:
            if len(self._images) == 1:
                break
            self._images.popitem(last=False)
        return image

    def stop(self) -> None:
        self._asking.stop()
        self._fetching.stop()

    async def close(self) -> None:
        await self._asking.close()
        await self._fetching.close()


def _about(mbid: str, answer: Mapping[str, Any] | None) -> tuple[str, str | None]:
    """Whom the services are asked about: the artist MusicBrainz now serves
    for `mbid`, and the Wikidata item it links them to."""
    if answer is None:
        return mbid, None
    return str(answer.get("id") or mbid), wikimedia.wikidata_item(answer)


async def _answered(
    service: str, artist: str, ask: Callable[[], Awaitable[list[Candidate]]]
) -> list[Candidate] | None:
    """What a service lists, or None where it couldn't be asked, which isn't
    the same as having nothing."""
    try:
        async with asyncio.timeout(SECONDS):
            return await ask()
    except (fanart_tv.FanartError, wikimedia.WikimediaError, TimeoutError) as exc:
        log.warning(
            "could not list the images of %s on %s: %s",
            artist,
            service,
            exc or type(exc).__name__,
            extra=_LOG_ONLY,
        )
        return None


async def _on_fanart(
    artist: str, asking: artist_fill.Asking, client: httpx.AsyncClient
) -> list[Candidate]:
    thumbs = await fanart_tv.artist_thumbs(
        artist, personal_key=asking.fanart_key, user_agent=asking.user_agent, client=client
    )
    return [Candidate(t.url, artist_fill.fanart_credit(t)) for t in thumbs]


async def _on_commons(
    item: str, asking: artist_fill.Asking, client: httpx.AsyncClient
) -> list[Candidate]:
    pictures = await wikimedia.pictures(item, user_agent=asking.user_agent, client=client)
    return [Candidate(p.url, artist_fill.commons_credit(p)) for p in pictures]
