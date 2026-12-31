"""The images an artist's page offers to choose from: which services are asked,
when, and what is held between (#1400)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from harmonist import artist_choices, artist_fill, artist_images, demo, fanart_tv, wikimedia
from harmonist.formats import EmbeddedArt

MBID = "77777777-7777-4777-8777-777777777777"
UNLINKED = {"id": MBID, "name": "Carol"}
LINKED = {
    **UNLINKED,
    "url-relation-list": [{"type": "wikidata", "target": "https://www.wikidata.org/wiki/Q123"}],
}
RELINKED = {
    **UNLINKED,
    "url-relation-list": [{"type": "wikidata", "target": "https://www.wikidata.org/wiki/Q456"}],
}
ASKING = artist_fill.Asking(languages=["en"], user_agent="Harmonist/test")
JPEG = (demo.ASSETS_DIR / "cover-1.jpg").read_bytes()
FANART, COMMONS = artist_choices.FANART, artist_choices.COMMONS


def thumb(name: str) -> fanart_tv.Thumb:
    return fanart_tv.Thumb(
        url=f"https://assets.fanart.tv/{name}.jpg", page=fanart_tv.page_for(MBID), copyright="Jo"
    )


def on_commons(name: str) -> wikimedia.CommonsPicture:
    return wikimedia.CommonsPicture(
        url=f"https://upload.wikimedia.org/{name}.jpg",
        page=f"https://commons.wikimedia.org/wiki/File:{name}.jpg",
        author="Sam",
        licence="CC BY 4.0",
        licence_url="https://creativecommons.org/licenses/by/4.0",
    )


class Services:
    """fanart.tv and Commons, each with what a test gives them."""

    def __init__(self) -> None:
        self.thumbs = [thumb("first"), thumb("second")]
        self.pictures = [on_commons("stage")]
        self.down: set[str] = set()
        #: What was asked of whom, in order.
        self.asked: list[tuple[str, str]] = []
        self.now = datetime(2026, 12, 29, tzinfo=UTC)

    async def artist_thumbs(self, mbid, **_kwargs):
        self.asked.append((FANART, mbid))
        if FANART in self.down:
            raise fanart_tv.FanartError("503")
        return self.thumbs

    async def commons(self, item, **_kwargs):
        self.asked.append((COMMONS, item))
        if COMMONS in self.down:
            raise wikimedia.WikimediaError("503")
        return self.pictures


@pytest.fixture
def services(monkeypatch):
    found = Services()
    monkeypatch.setattr(fanart_tv, "artist_thumbs", found.artist_thumbs)
    monkeypatch.setattr(wikimedia, "pictures", found.commons)
    monkeypatch.setattr(artist_images, "utcnow", lambda: found.now)
    return found


class Looking:
    """Someone looking at Carol's page."""

    def __init__(self, choices: artist_choices.Choices, client: httpx.AsyncClient) -> None:
        self.choices, self.client = choices, client

    async def listing(self, answer=LINKED, **asked):
        return await self.choices.listing(MBID, answer, asking=ASKING, client=self.client, **asked)

    async def image(self, candidate):
        return await self.choices.image(candidate, asking=ASKING, client=self.client)


def look(use):
    async def run():
        choices = artist_choices.Choices()
        try:
            async with httpx.AsyncClient() as client:
                return await use(Looking(choices, client))
        finally:
            await choices.close()

    return asyncio.run(run())


def names(listing):
    return [c.url.rpartition("/")[2] for c in listing.candidates]


def test_every_image_is_listed_fanart_tvs_first_each_with_its_credit(services):
    listing = look(lambda page: page.listing())
    assert names(listing) == ["first.jpg", "second.jpg", "stage.jpg"]
    assert [(c.credit.source, c.credit.author) for c in listing.candidates] == [
        (FANART, "Jo"),
        (FANART, "Jo"),
        (COMMONS, "Sam"),
    ]
    assert listing.failed == () and listing.at == services.now
    # Commons through the item MusicBrainz links, never by name.
    assert services.asked == [(FANART, MBID), (COMMONS, "Q123")]
    # Each is named by an ID of its own, for a request to say which.
    assert [listing.get(c.id) for c in listing.candidates] == list(listing.candidates)


def test_an_image_listed_twice_is_offered_once(services):
    services.thumbs = [thumb("first"), thumb("first")]
    services.pictures = []
    assert names(look(lambda page: page.listing())) == ["first.jpg"]


def test_an_artist_musicbrainz_links_to_no_item_is_asked_of_fanart_tv_alone(services):
    listing = look(lambda page: page.listing(UNLINKED))
    assert services.asked == [(FANART, MBID)]
    assert listing.failed == ()


def test_a_listing_is_held_for_a_week_and_then_asked_for_when_the_section_opens(services):
    async def use(page):
        await page.listing(check=True)
        services.asked.clear()
        services.now += timedelta(days=6)
        assert (await page.listing(check=True)).fresh
        assert services.asked == []

        services.now += timedelta(days=2)
        # A press in the section draws what's held, however old.
        assert not (await page.listing()).fresh
        assert services.asked == []
        assert (await page.listing(check=True)).at == services.now
        assert len(services.asked) == 2

    look(use)


def test_asking_again_asks_whatever_is_held(services):
    async def use(page):
        await page.listing()
        services.thumbs = [thumb("new")]
        assert names(await page.listing(again=True)) == ["new.jpg", "stage.jpg"]
        assert names(await page.listing()) == ["new.jpg", "stage.jpg"]

    look(use)


def test_a_service_that_cant_be_read_keeps_what_it_listed_last(services):
    """And says so, since what it has isn't known any more."""

    async def use(page):
        before = await page.listing()
        services.now += timedelta(hours=1)
        services.down = {FANART}
        services.pictures = [on_commons("new")]
        after = await page.listing(again=True)
        assert names(after) == ["first.jpg", "second.jpg", "new.jpg"]
        assert after.failed == (FANART,)
        # They haven't all answered since the time before.
        assert after.at == before.at
        # Opening the section tries again, though it's within the week.
        services.down, services.now = set(), services.now + timedelta(minutes=1)
        recovered = await page.listing(check=True)
        assert recovered.failed == () and recovered.at == services.now

    look(use)


def test_services_that_cant_be_read_the_first_time_are_not_an_artist_without_images(services):
    services.down = {FANART, COMMONS}
    listing = look(lambda page: page.listing())
    assert listing.candidates == ()
    assert listing.failed == (FANART, COMMONS)
    assert listing.at is None and not listing.fresh


def test_a_service_taking_too_long_counts_as_one_that_cant_be_read(services, monkeypatch):
    async def forever(_mbid, **_kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(fanart_tv, "artist_thumbs", forever)
    monkeypatch.setattr(artist_choices, "SECONDS", 0.01)
    listing = look(lambda page: page.listing())
    assert names(listing) == ["stage.jpg"] and listing.failed == (FANART,)


def test_musicbrainz_unread_leaves_commons_unknown_rather_than_empty(services):
    async def use(page):
        unread = await page.listing(None)
        assert names(unread) == ["first.jpg", "second.jpg"]
        assert unread.failed == (artist_choices.MUSICBRAINZ,) and unread.at is None
        # Once it can be read, what it links is asked about.
        assert page.choices.known(MBID, LINKED) is None
        assert names(await page.listing(check=True)) == ["first.jpg", "second.jpg", "stage.jpg"]

    look(use)


def test_another_item_linked_on_musicbrainz_is_asked_about(services):
    """The images of the item it linked before may be somebody else's."""

    async def use(page):
        await page.listing()
        services.asked.clear()
        await page.listing(RELINKED)
        assert (COMMONS, "Q456") in services.asked

    look(use)


def test_only_so_many_artists_are_held_the_ones_looked_at_last(services, monkeypatch):
    monkeypatch.setattr(artist_choices, "_LISTINGS", 2)

    async def use(page):
        async def visit(mbid):
            answer = {"id": mbid}
            return await page.choices.listing(mbid, answer, asking=ASKING, client=page.client)

        for mbid in ("a", "b", "a", "c"):
            await visit(mbid)
        assert services.asked == [(FANART, "a"), (FANART, "b"), (FANART, "c")]
        held = [m for m in ("a", "b", "c") if page.choices.known(m, {"id": m}) is not None]
        assert held == ["a", "c"]

    look(use)


def test_an_image_is_fetched_once_and_measured(services, monkeypatch):
    fetched = []

    async def download(url, **_kwargs):
        fetched.append(url)
        return JPEG

    monkeypatch.setattr(artist_fill, "download_picture", download)

    async def use(page):
        first, *_ = (await page.listing()).candidates
        assert page.choices.held(first) is None
        # Two parts of the page ask at once: the picture and its facts.
        one, two = await asyncio.gather(page.image(first), page.image(first))
        assert one == two == page.choices.held(first)
        assert one.data == JPEG and one.art.mime == "image/jpeg" and one.art.size is not None
        assert fetched == [first.url]

    look(use)


def test_the_images_held_are_bounded_by_their_size_the_last_shown_kept(services, monkeypatch):
    async def download(_url, **_kwargs):
        return JPEG

    monkeypatch.setattr(artist_fill, "download_picture", download)
    monkeypatch.setattr(artist_choices, "_IMAGE_BYTES", 2 * len(JPEG))

    async def use(page):
        one, two, three = (await page.listing()).candidates
        for candidate in (one, two, one, three):
            await page.image(candidate)
        assert [page.choices.held(c) is not None for c in (one, two, three)] == [True, False, True]

    look(use)


@pytest.mark.parametrize("lacks_address", [True, False])
def test_the_image_an_artist_has_can_be_used_for_the_address_their_nfo_lacks(
    services, lacks_address
):
    """fanart.tv's address is written beside its image and Commons' isn't (#1433)."""
    listing = look(lambda page: page.listing())
    on_fanart, _second, commons = listing.candidates
    art = EmbeddedArt.of(JPEG, "image/jpeg")
    section = artist_choices.Section(
        listing=listing,
        current=artist_choices.Current(Path("artist.jpg"), art),
        lacks_address=lacks_address,
        facts={on_fanart.id: art, commons.id: art},
    )
    assert section.unchanged(on_fanart) is not lacks_address
    assert section.unchanged(commons)


def test_something_that_isnt_a_picture_is_a_failure_and_isnt_held(services, monkeypatch):
    async def download(_url, **_kwargs):
        return None  # As `download_picture` answers for anything but a JPEG or a PNG.

    monkeypatch.setattr(artist_fill, "download_picture", download)

    async def use(page):
        first, *_ = (await page.listing()).candidates
        with pytest.raises(artist_fill.PictureFetchError, match="isn't a JPEG or a PNG"):
            await page.image(first)
        assert page.choices.held(first) is None

    look(use)
