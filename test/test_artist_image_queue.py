"""Filling in artist images gradually in the background (#1303): which artists
wait for one, how many a pass looks up, and what the pages say meanwhile."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from bs4 import BeautifulSoup

from harmonist import (
    activity_store,
    artist_fill,
    artist_images,
    artist_nfo,
    fanart_tv,
    nfo_history,
    retry_after,
    wikimedia,
)
from harmonist.artist_store import ArtistStore
from test.helpers import settle_startup
from test.test_artist_create_nfo import undo
from test.test_artist_fill_new import (
    CAROL,
    DAVE,
    ERIN,
    WIKIDATA,
    _restarted,
    answer,
    artist_client,
    library,
    outcomes,
    tick,
)
from test.test_artist_web import ALICE
from test.test_artist_write_boundary import JPEG

__all__ = ["_restarted", "artist_client", "library"]

THUMB = fanart_tv.Thumb("https://assets.fanart.tv/a.jpg", "https://fanart.tv/artist/carol/")
ON_COMMONS = wikimedia.CommonsPicture(
    url="https://upload.wikimedia.org/carol.jpg",
    page="https://commons.wikimedia.org/wiki/File:Carol.jpg",
    author="Someone",
    licence="CC BY 4.0",
    licence_url="https://creativecommons.org/licenses/by/4.0",
)
NOTHING = "None on fanart.tv or Wikimedia Commons"
WAITING = "Queued for retrieval, usually within a day"


@pytest.fixture
def services(library, monkeypatch):
    """fanart.tv and Commons, with nothing until a test says otherwise."""
    thumb, commons = AsyncMock(return_value=None), AsyncMock(return_value=None)
    monkeypatch.setattr(fanart_tv, "artist_thumb", thumb)
    monkeypatch.setattr(wikimedia, "picture", commons)
    monkeypatch.setattr(artist_fill, "download_picture", AsyncMock(return_value=JPEG))
    return thumb, commons


@pytest.fixture
def clock(monkeypatch):
    """The queue's clock, moved by hand."""

    class Clock:
        now = datetime.now(UTC)

    monkeypatch.setattr(artist_images, "utcnow", lambda: Clock.now)
    return Clock


def looked_up(thumb: AsyncMock) -> list[str]:
    return [call.args[0] for call in thumb.await_args_list]


def images_in(path: Path) -> list[str]:
    return sorted(p.name for p in path.parent.iterdir() if p.is_file() and p != path)


def note(library, key=CAROL) -> str | None:
    found = BeautifulSoup(library.page(key).text, "html.parser").select_one("#artist-picture-note")
    return found.get_text(" ", strip=True) if found else None


def queued(library, **params) -> list[str]:
    """The artists whose place on the Artists page says an image is queued."""
    page = BeautifulSoup(library.client.get("/artists", params=params).text, "html.parser")
    return [
        card.select_one(".font-bold").get_text(strip=True)
        for card in page.select(".artist-card")
        if "Image queued" in card.get_text(" ", strip=True)
    ]


def filtered(library, artwork: str | None) -> tuple[list[str], int | None]:
    """Who the Artwork filter lists at `artwork`, and the count beside that
    option, or beside **Image queued** with no filter on."""
    params = {"artwork": artwork} if artwork else {}
    view = library.client.get("/artists", params=params).context["artists_view"]
    facet = next(f for f in view["facets"] if f["key"] == "artwork")
    counts = {choice["value"]: choice["count"] for choice in facet["choices"]}
    return [a.name for a in view["rows"]], counts[artwork or "queued"]


# --- What is looked up --------------------------------------------------------


def test_a_new_nfo_gets_its_image_from_fanart_tv_with_the_check_off(library, services):
    thumb, commons = services
    thumb.return_value = THUMB
    path = library.create()

    library.run()

    assert (path.parent / "artist.jpg").read_bytes() == JPEG
    commons.assert_not_called()
    assert outcomes()[-1] == ("Filled in — Carol/artist.nfo; added artist.jpg", CAROL)
    assert library.page().context["picture_credit"].source == "fanart.tv"
    # MusicBrainz answered for the fields; the image costs it nothing more.
    assert library.asked == [CAROL]


def test_commons_is_asked_only_once_fanart_tv_has_none(library, services):
    _thumb, commons = services
    commons.return_value = ON_COMMONS
    path = library.create()
    library.run()
    assert images_in(path) == ["artist.jpg"]
    assert library.page().context["picture_credit"].source == "Wikimedia Commons"


def test_once_there_is_an_image_nothing_is_asked_again(library, services, clock):
    thumb, _commons = services
    thumb.return_value = THUMB
    library.create()
    library.run()
    clock.now += timedelta(days=30)
    library.run(ticks=2, level="review")
    assert looked_up(thumb) == [CAROL]


def test_a_pass_looks_up_two_artists_and_the_next_carries_on(library, services):
    thumb, _commons = services
    for name, mbid in (("Carol", CAROL), ("Dave", DAVE), ("Erin", ERIN)):
        library.create(name, mbid)
    library.run()
    assert looked_up(thumb) == [CAROL, DAVE]
    library.run()
    assert looked_up(thumb) == [CAROL, DAVE, ERIN]


def test_a_folder_with_any_players_image_is_passed_over(library, services):
    """It takes none of the pass's two places either."""
    thumb, _commons = services
    for name, mbid in (("Carol", CAROL), ("Dave", DAVE), ("Erin", ERIN)):
        path = library.create(name, mbid)
        if name == "Carol":
            (path.parent / "cover.jpg").write_bytes(JPEG)
    library.run()
    assert looked_up(thumb) == [DAVE, ERIN]
    assert "Carol" not in queued(library)


def test_an_image_put_there_since_the_scan_is_passed_over_too(library, services):
    thumb, _commons = services
    activity_store.store_artist(ALICE, answer(ALICE, "Alice"))
    app = library.app("review")

    async def run():
        async with app.router.lifespan_context(app):
            await settle_startup(app)
            nfo = app.state.scan_runner.nfo_inventory().for_artist(ALICE).profile.path
            (nfo.parent / "cover.jpg").write_bytes(JPEG)
            await tick(app)

    asyncio.run(run())
    assert looked_up(thumb) == []


def test_an_nfo_harmonist_didnt_create_waits_for_the_check_to_be_on(library, services):
    thumb, _commons = services
    activity_store.store_artist(ALICE, answer(ALICE, "Alice"))
    library.run()
    assert looked_up(thumb) == []
    library.run(level="review")
    assert looked_up(thumb) == [ALICE]


def test_an_nfo_filled_in_before_there_was_a_queue_joins_it(library, services):
    """Those already on disk: filled in, with no lookup ever kept."""
    thumb, _commons = services
    path = library.create()
    record = activity_store.cached_artist
    library.run()
    thumb.reset_mock()
    with activity_store._LOCK:
        activity_store._ensure().execute("UPDATE mb_artist_cache SET picture = NULL")
        activity_store._ensure().commit()
    assert record(CAROL).picture is None
    thumb.return_value = THUMB
    library.run()
    assert images_in(path) == ["artist.jpg"]


# --- Misses, failures and second thoughts -------------------------------------


def test_a_miss_is_looked_up_again_after_a_week_with_the_check_on(library, services, clock):
    thumb, _commons = services
    path = library.create()
    library.run()
    assert looked_up(thumb) == [CAROL]

    clock.now += timedelta(days=6)
    library.run(level="review")
    assert looked_up(thumb).count(CAROL) == 1

    clock.now += timedelta(days=2)
    library.run()  # The check is off, so nothing is looked up again.
    assert looked_up(thumb).count(CAROL) == 1

    thumb.return_value = THUMB
    library.run(level="review")
    assert looked_up(thumb).count(CAROL) == 2
    assert images_in(path) == ["artist.jpg"]


def test_a_failure_stays_queued_and_never_falls_back_to_commons(library, services):
    thumb, commons = services
    commons.return_value = ON_COMMONS
    thumb.side_effect = fanart_tv.FanartError("down")
    path = library.create()
    library.run()
    assert images_in(path) == []
    commons.assert_not_called()
    assert note(library) == "fanart.tv couldn't be reached. Queued to try again"
    assert queued(library) == ["Carol"]

    thumb.side_effect, thumb.return_value = None, THUMB
    library.run()
    assert images_in(path) == ["artist.jpg"]


def test_a_failure_ends_the_run_and_goes_behind_the_rest(library, services):
    thumb, _commons = services
    thumb.side_effect = [fanart_tv.FanartError("down"), None, None]
    library.create()
    library.create("Dave", DAVE)
    library.run()
    assert looked_up(thumb) == [CAROL]
    library.run()
    assert looked_up(thumb) == [CAROL, DAVE, CAROL]


def test_a_service_that_says_when_to_come_back_is_left_until_then(library, services, clock):
    thumb, _commons = services
    thumb.side_effect = fanart_tv.FanartError("busy", timedelta(hours=1))
    library.create()
    app = library.app("off")
    asked = []

    async def run():
        # One run of Harmonist, since the wait is only kept in memory.
        async with app.router.lifespan_context(app):
            for passed in (0, 59, 2):
                clock.now += timedelta(minutes=passed)
                await tick(app)
                asked.append(looked_up(thumb))

    asyncio.run(run())
    assert asked == [[CAROL], [CAROL], [CAROL, CAROL]]


@pytest.mark.parametrize("how", ["undone", "deleted"])
def test_an_image_taken_away_isnt_brought_back(library, services, clock, how):
    thumb, _commons = services
    thumb.return_value = THUMB
    path = library.create()
    library.run()
    if how == "undone":
        write = next(w for m, w in library.writes().items() if "added artist.jpg" in m)
        undo(library.client, write.event_id)
    else:
        (path.parent / "artist.jpg").unlink()
    assert images_in(path) == []

    clock.now += timedelta(days=30)
    library.run(ticks=2, level="review")

    assert looked_up(thumb).count(CAROL) == 1
    assert images_in(path) == []
    assert queued(library) == []


def test_creating_the_nfo_again_asks_for_its_image_again(library, services):
    """The image removed went with a file that's no longer there."""
    thumb, _commons = services
    path = library.create(
        picture=nfo_history.NewPicture(JPEG, nfo_history.PictureCredit("fanart.tv", THUMB.page))
    )
    undo(library.client, library.writes()["Created NFO"].event_id)
    assert not path.exists()
    thumb.return_value = THUMB
    library.create()
    library.run()
    assert images_in(path) == ["artist.jpg"]


def test_an_image_that_cant_be_written_is_said_once(library, services, monkeypatch):
    thumb, _commons = services
    thumb.return_value = THUMB
    path = library.create()
    monkeypatch.setattr(nfo_history, "_place", Mock(side_effect=PermissionError(13, "denied")))
    library.run(ticks=3)
    assert looked_up(thumb) == [CAROL]
    assert images_in(path) == []
    assert [m for m, _artist in outcomes() if m.startswith("Not filled in")] == [
        "Not filled in — couldn't write artist.jpg: denied"
    ]


# --- What the pages say -------------------------------------------------------


def test_a_new_nfo_is_queued_until_it_has_an_image(library, services):
    thumb, _commons = services
    library.create()
    assert note(library) == WAITING
    assert queued(library) == queued(library, view="cards") == ["Carol"]
    thumb.return_value = THUMB
    library.run()
    assert note(library) is None
    assert queued(library) == []


def test_a_miss_says_when_it_will_be_looked_for_again(library, services, clock):
    library.create()
    library.run()
    assert note(library) == NOTHING  # The check is off: it won't be.
    assert queued(library) == []

    state = library.client.app.state
    state.cfg = library.app("review").state.cfg
    due = (clock.now + timedelta(days=7)).astimezone()
    assert note(library) == f"{NOTHING}. Next check around {due.day} {due:%B}"
    # Alice, whose NFO has never been looked up, now is.
    assert queued(library) == ["Alice"]


def test_an_nfo_harmonist_didnt_create_isnt_queued_with_the_check_off(library, services):
    activity_store.store_artist(ALICE, answer(ALICE, "Alice", **{"url-relation-list": [WIKIDATA]}))
    assert note(library, ALICE) == "None"
    assert queued(library) == []


# --- Filtering by the queue (#1316) -------------------------------------------


def test_the_filter_lists_the_artists_whose_tiles_say_an_image_is_queued(library, services):
    for name, mbid in (("Carol", CAROL), ("Dave", DAVE), ("Erin", ERIN)):
        path = library.create(name, mbid)
    (path.parent / "cover.jpg").write_bytes(JPEG)

    assert filtered(library, "queued") == (["Carol", "Dave"], 2)
    assert queued(library) == queued(library, artwork="queued") == ["Carol", "Dave"]
    # They're missing artwork too, along with those nothing is on its way for.
    missing, count = filtered(library, "missing")
    assert {"Alice", "Bob", "Carol", "Dave", "Erin"} == set(missing)
    assert count == 5

    library.run()
    assert filtered(library, "queued") == ([], 0)


@pytest.mark.parametrize("unread", ["cached_artists", "recorded_images"])
def test_a_queue_that_cant_be_read_is_unavailable_rather_than_empty(library, monkeypatch, unread):
    library.create()
    everyone = filtered(library, None)[0]
    monkeypatch.setattr(
        ArtistStore, unread, AsyncMock(side_effect=activity_store.StoreUnavailableError("down"))
    )
    # Nor does a bookmarked filter list nobody.
    assert filtered(library, "queued") == (everyone, None)
    assert queued(library) == []


def test_drawing_the_page_leaves_the_folders_to_the_scan(library, monkeypatch):
    library.create()
    runner = library.client.app.state.scan_runner
    runner.refresh_now()
    monkeypatch.setattr(runner, "is_engaged", lambda: True)
    looked = Mock(side_effect=AssertionError("a page lists no artist's folder"))
    monkeypatch.setattr(artist_nfo, "picture_in", looked)
    assert filtered(library, "queued") == (["Carol"], 1)
    assert queued(library) == ["Carol"]


# --- Retry-After --------------------------------------------------------------


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("120", timedelta(seconds=120)),
        ("Tue, 22 Dec 2026 12:01:00 GMT", timedelta(minutes=1)),
        ("Tue, 22 Dec 2026 11:00:00 GMT", timedelta(0)),
        ("soon", None),
        ("", None),
    ],
)
def test_retry_after_reads_seconds_and_dates(header, expected):
    request = httpx.Request("GET", "https://example.test")
    response = httpx.Response(429, headers={"Retry-After": header}, request=request)
    error = httpx.HTTPStatusError("busy", request=request, response=response)
    assert retry_after.of(error, now=datetime(2026, 12, 22, 12, tzinfo=UTC)) == expected


def test_retry_after_is_none_where_nothing_answered():
    assert retry_after.of(httpx.ConnectError("down")) is None
