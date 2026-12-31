"""Filling in artist images gradually in the background (#1303): which artists
wait for one, how many a pass looks up, and what the pages say meanwhile."""

from __future__ import annotations

import asyncio
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import aiosqlite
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
    rename_folder,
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


def take_away(library, path: Path, how: str = "deleted") -> None:
    """The user removes the image Harmonist put beside Carol's NFO."""
    if how == "undone":
        write = next(w for m, w in library.writes().items() if "added artist.jpg" in m)
        undo(library.client, write.event_id)
    else:
        (path.parent / "artist.jpg").unlink()
    assert images_in(path) == []


@pytest.mark.parametrize("renamed", ["never", "before", "since"])
@pytest.mark.parametrize("how", ["undone", "deleted"])
def test_an_image_taken_away_isnt_brought_back(library, services, clock, how, renamed):
    """Nor when the artist's folder is renamed, before that or since (#1425)."""
    thumb, _commons = services
    thumb.return_value = THUMB
    path = library.create()
    library.run()
    if renamed == "before":
        path = rename_folder(path, "Carol, The")
    take_away(library, path, how)
    if renamed == "since":
        path = rename_folder(path, "Carol, The")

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


# --- Whose image was taken away (#1425) ---------------------------------------


def by_another_program(library, folder: str, name: str, mbid: str | None) -> Path:
    """An NFO Harmonist didn't create, for an artist it has already read."""
    path = library.root / folder / "artist.nfo"
    path.parent.mkdir()
    held = f"<musicbrainzartistid>{mbid}</musicbrainzartistid>" if mbid else ""
    path.write_text(f"<artist><name>{name}</name>{held}</artist>")
    return path


def identified(library, path: Path, mbid: str) -> None:
    """The file is given the artist's ID, or another in place of the one it had."""
    with activity_store.action():
        assert nfo_history.write(
            path,
            root=library.root,
            expected=path.read_bytes(),
            wanted={"musicbrainzartistid": mbid},
        )


@pytest.fixture
def without_image(library, services, clock):
    """Carol's NFO, whose image Harmonist added and the user removed. What is
    looked up from here on is all that `services` has been asked."""
    thumb, _commons = services
    thumb.return_value = THUMB
    for mbid, name in ((CAROL, "Carol"), (DAVE, "Dave"), (ERIN, "Erin")):
        activity_store.store_artist(mbid, answer(mbid, name))
    path = library.create()
    library.run()
    take_away(library, path)
    clock.now += timedelta(days=30)
    thumb.reset_mock()
    return path


@pytest.mark.parametrize("renamed", [False, True])
def test_an_image_taken_away_stays_away_under_the_artists_new_id(
    library, services, without_image, renamed
):
    """As after a merge on MusicBrainz, twice over here, or a wrong artist put
    right. The file is the same one."""
    thumb, _commons = services
    path = without_image
    identified(library, path, DAVE)
    if renamed:
        path = rename_folder(path, "Dave")
    identified(library, path, ERIN)
    library.run(ticks=2, level="review")
    assert looked_up(thumb) == []
    assert images_in(path) == []


def test_an_nfo_in_a_folder_named_as_anothers_was_has_its_own_history(
    library, services, without_image
):
    """Dave's has never had an image, and Carol's is no less removed for the
    folder it was removed from being Dave's now."""
    thumb, _commons = services
    carol = rename_folder(without_image, "Carol, The")
    dave = by_another_program(library, "Carol", "Dave", DAVE)
    library.run(ticks=2, level="review")
    assert looked_up(thumb) == [DAVE]
    assert (images_in(dave), images_in(carol)) == (["artist.jpg"], [])


@pytest.mark.parametrize("renamed", [False, True])
def test_a_file_mistaken_for_the_artists_takes_none_of_their_history(
    library, services, without_image, renamed
):
    """Dave's NFO was identified as Carol's, and then put right."""
    thumb, _commons = services
    carol = rename_folder(without_image, "Carol, The") if renamed else without_image
    dave = by_another_program(library, "Dave", "Dave", None)
    identified(library, dave, CAROL)
    identified(library, dave, DAVE)
    library.run(ticks=2, level="review")
    assert looked_up(thumb) == [DAVE]
    assert (images_in(dave), images_in(carol)) == (["artist.jpg"], [])


def updated(library, path: Path) -> None:
    """Harmonist writes something else into the file."""
    with activity_store.action():
        assert nfo_history.write(
            path, root=library.root, expected=path.read_bytes(), wanted={"sortname": "Someone"}
        )


@pytest.mark.parametrize("before", [None, updated], ids=["never written to", "updated"])
@pytest.mark.parametrize("renamed", [False, True])
def test_neither_gets_an_image_where_either_could_be_the_one_it_was_removed_from(
    library, services, without_image, renamed, before
):
    """Another program gave Dave's NFO Carol's ID, and Harmonist only saw it put
    right. Had Carol's folder been renamed instead, and then identified as
    Dave's, History would say the same."""
    thumb, _commons = services
    dave = by_another_program(library, "Dave", "Dave", CAROL)
    if before:
        before(library, dave)
    identified(library, dave, DAVE)
    carol = rename_folder(without_image, "Carol, The") if renamed else without_image
    library.run(ticks=2, level="review")
    assert looked_up(thumb) == []
    assert images_in(dave) == images_in(carol) == []


@pytest.mark.parametrize("folder", ["Carol", "Carol again"])
def test_an_nfo_created_once_the_artists_has_gone_gets_its_own_image(
    library, services, without_image, folder
):
    thumb, _commons = services
    shutil.rmtree(without_image.parent)
    created = library.create(folder=folder)
    library.run(ticks=2, level="review")
    assert looked_up(thumb) == [CAROL]
    assert images_in(created) == ["artist.jpg"]


def test_an_image_taken_away_stays_away_though_another_nfo_was_created(
    library, services, without_image
):
    """The artist's NFO was only out of sight, as when its disk isn't mounted."""
    thumb, _commons = services
    away = without_image.parent.rename(library.root.parent / "unmounted")
    created = library.create(folder="Carol again")
    shutil.rmtree(created.parent)
    away.rename(without_image.parent)
    library.run(ticks=2, level="review")
    assert looked_up(thumb) == []
    assert images_in(without_image) == []


def test_an_image_taken_away_stays_away_when_anothers_mistaken_id_is_undone(
    library, services, without_image
):
    """In a renamed folder, and with the artist's own NFO out of sight, so that
    the write undone could have been to either."""
    thumb, _commons = services
    dave = by_another_program(library, "Dave", "Dave", None)
    identified(library, dave, CAROL)
    mistake = max(w.event_id for w in library.writes().values())
    away = without_image.parent.rename(library.root.parent / "unmounted")
    dave = rename_folder(dave, "Dave, The")
    undo(library.client, mistake)
    assert artist_nfo.read(dave).mbid is None

    away.rename(without_image.parent)
    library.run(ticks=2, level="review")
    assert looked_up(thumb) == []
    assert images_in(without_image) == []


def test_a_file_that_was_the_artists_for_a_while_leaves_them_no_history(
    library, services, without_image
):
    """Dave's has never had an image. Carol's did, was mistaken for his, and
    has gone since."""
    thumb, _commons = services
    dave = by_another_program(library, "Dave", "Dave", None)
    identified(library, dave, DAVE)
    identified(library, without_image, DAVE)
    without_image.unlink()
    library.run(ticks=2, level="review")
    assert looked_up(thumb) == [DAVE]
    assert images_in(dave) == ["artist.jpg"]


def test_an_artist_whose_nfo_became_anothers_starts_afresh(library, services, without_image):
    """What was removed was beside a file that is Dave's now."""
    thumb, _commons = services
    identified(library, without_image, DAVE)
    carol = by_another_program(library, "Carol herself", "Carol", CAROL)
    library.run(ticks=2, level="review")
    assert looked_up(thumb) == [CAROL]
    assert (images_in(carol), images_in(without_image)) == (["artist.jpg"], [])


def test_undoing_the_identification_in_a_renamed_folder_forgets_its_image(library, services):
    """Though Harmonist has written to it there, and so under both names."""
    thumb, _commons = services
    thumb.return_value = THUMB
    activity_store.store_artist(CAROL, answer(CAROL, "Carol"))
    path = by_another_program(library, "Someone", "Someone", None)
    identified(library, path, CAROL)
    [identification] = [w.event_id for w in library.writes().values()]
    library.run(level="review")
    assert images_in(path) == ["artist.jpg"]

    path = rename_folder(path, "Someone else")
    updated(library, path)
    undo(library.client, identification)
    assert artist_nfo.read(path).mbid is None
    carol = by_another_program(library, "Carol herself", "Carol", CAROL)
    library.run(ticks=2, level="review")
    assert images_in(carol) == ["artist.jpg"]


def test_an_image_undone_once_the_file_is_identified_again_isnt_brought_back(
    library, services, clock
):
    """It was added before that, which is no longer the file's history, so only
    its Undo says there was one."""
    thumb, _commons = services
    thumb.return_value = THUMB
    activity_store.store_artist(CAROL, answer(CAROL, "Carol"))
    path = by_another_program(library, "Someone", "Someone", None)
    identified(library, path, CAROL)
    [identification] = [w.event_id for w in library.writes().values()]
    library.run(level="review")
    undo(library.client, identification)
    identified(library, path, CAROL)
    take_away(library, path, "undone")

    clock.now += timedelta(days=30)
    library.run(ticks=2, level="review")
    assert looked_up(thumb) == [CAROL]
    assert images_in(path) == []


@pytest.mark.parametrize("again", ["Harmonist", "another program"])
def test_undoing_the_creation_in_a_renamed_folder_forgets_its_image(library, services, again):
    thumb, _commons = services
    path = library.create(
        picture=nfo_history.NewPicture(JPEG, nfo_history.PictureCredit("fanart.tv", THUMB.page))
    )
    created = library.writes()["Created NFO"].event_id
    path = rename_folder(path, "Carol, The")
    undo(library.client, created)
    assert not path.exists()
    activity_store.store_artist(CAROL, answer(CAROL, "Carol"))
    thumb.return_value = THUMB
    if again == "Harmonist":
        path = library.create()
    else:
        path = by_another_program(library, "Carol", "Carol", CAROL)
    library.run(level="review")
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


def test_the_page_asks_history_once_however_many_artists_there_are(library, services, monkeypatch):
    asked = []
    execute = aiosqlite.Connection.execute

    def counted(conn, sql, *args):
        if "nfo_changes" in sql:
            asked.append(sql)
        return execute(conn, sql, *args)

    monkeypatch.setattr(aiosqlite.Connection, "execute", counted)
    costs = []
    # Whole, so that they wait only for an image, and not to be filled in too.
    for name, mbid in (("Carol", CAROL), ("Dave", DAVE), ("Erin", ERIN)):
        library.create(name, mbid, sortname=name)
        activity_store.store_artist(mbid, answer(mbid, name))
        asked.clear()
        queued(library)
        costs.append(len(asked))
    assert queued(library) == ["Carol", "Dave", "Erin"]
    assert costs == [1, 1, 1]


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
