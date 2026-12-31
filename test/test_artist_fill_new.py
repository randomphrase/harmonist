"""Filling in an NFO Harmonist created with no more than a name and an ID
(#1186): by the background check, ahead of its queue and whether or not the
check is on, from MusicBrainz's answer, with one Undo for the whole file."""

from __future__ import annotations

import asyncio
import copy
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from bs4 import BeautifulSoup

from harmonist import (
    activity,
    activity_store,
    artist_nfo,
    gardener,
    id_registry,
    mb_lookup,
    nfo_history,
    nfo_writer,
    progress,
    wikimedia,
)
from harmonist.activity_store import Level, Source
from harmonist.artist_store import ArtistStore
from harmonist.config import GardenerConfig
from harmonist.formats.owned import Significance
from harmonist.web import artist_work, main
from test.helpers import before_the_nfos_are_read_again, settle_startup
from test.test_artist_create_nfo import album, flash, undo
from test.test_artist_web import ALICE, artist_client
from test.test_artist_write_boundary import JPEG
from test.test_gardener import _stub_runner

__all__ = ["artist_client"]

CAROL = "77777777-7777-4777-8777-777777777777"
DAVE = "88888888-8888-4888-8888-888888888888"
ERIN = "99999999-9999-4999-8999-999999999999"
WIKIDATA = {
    "type": "wikidata",
    "target": "https://www.wikidata.org/wiki/Q123",
    "direction": "forward",
}


def answer(mbid, name, **more):
    return {
        "id": mbid,
        "name": name,
        "sort-name": f"{name}, The",
        "type": "Group",
        "life-span": {"begin": "1999"},
        **more,
    }


@pytest.fixture(autouse=True)
def _restarted():
    gardener.reset_pacing(keep_timer=False)
    progress.reset()
    yield
    gardener.reset_pacing(keep_timer=False)
    progress.reset()


class Library:
    """A library with an album in Carol's folder, and MusicBrainz answering
    from `answers`, where an exception is how it fails. Each artist or release
    it's asked about lands in `asked`."""

    def __init__(self, client, cfg) -> None:
        self.client = client
        self.cfg = cfg
        self.root: Path = cfg.paths.music_dir
        self.asked: list[str] = []
        self.answers: dict[str, object] = {
            CAROL: answer(CAROL, "Carol", **{"url-relation-list": [WIKIDATA]}),
            DAVE: answer(DAVE, "Dave"),
            ERIN: answer(ERIN, "Erin"),
            ALICE: {"id": ALICE, "name": "Alice"},
        }

    def fetch(self, mbid):
        self.asked.append(mbid)
        found = self.answers[mbid]
        if isinstance(found, BaseException):
            raise found
        return copy.deepcopy(found)

    def create(self, name="Carol", mbid=CAROL, folder=None, picture=None, **more) -> Path:
        """What the Inbox's Create will write: a name and an ID, recorded."""
        path = self.root / (folder or name) / "artist.nfo"
        path.parent.mkdir(exist_ok=True)
        with activity_store.action():
            written = nfo_history.create(
                path,
                root=self.root,
                key=mbid,
                wanted={"name": name, "musicbrainzartistid": mbid, **more},
                picture=picture,
            )
            activity.record("Created NFO", artist_id=written.key, artist_label=written.label)
        return path

    def app(self, level="off"):
        return main.create_app(
            self.cfg.model_copy(
                update={"gardener": GardenerConfig.model_validate({"level": level})}
            )
        )

    def run(self, ticks=1, *, level="off") -> None:
        """Start Harmonist, let its ten-minute timer fire, and stop it."""
        app = self.app(level)

        async def run() -> None:
            async with app.router.lifespan_context(app):
                for _ in range(ticks):
                    await tick(app)

        asyncio.run(run())

    def page(self, key=CAROL):
        return self.client.get(f"/artist/{key}")

    def writes(self, key=CAROL) -> dict[str, nfo_history.HistoryWrite]:
        """Each write the artist's History shows, by what its entry says."""
        page = self.page(key)
        found = page.context["history_writes"]
        return {e.message: found[e.id] for e in page.context["history"] if e.id in found}


def rename_folder(path: Path, name: str) -> Path:
    """Where the NFO at `path` is once its folder is renamed."""
    return path.parent.rename(path.parent.with_name(name)) / path.name


async def tick(app) -> None:
    """One tick, once startup has settled, through to the end of the pass it
    starts. The stand-ins are for the sync and the reconcile, which it would
    otherwise stand aside for."""
    await settle_startup(app)
    runner = app.state.scan_runner
    main._update_check_if_idle(app, _stub_runner(), _stub_runner(), runner)
    await asyncio.wait_for(runner.jobs.wait_idle(), 10)


@pytest.fixture
def library(artist_client, monkeypatch):
    client, cfg, _network = artist_client
    found = Library(client, cfg)
    album(found.root, "Carol/First", 1, ["Carol"], [CAROL])
    monkeypatch.setattr(mb_lookup, "fetch_artist", found.fetch)

    async def release(mbid):
        found.asked.append(mbid)
        raise mb_lookup.ReleaseGoneError("gone")

    monkeypatch.setattr(mb_lookup, "fetch_release_async", release)
    monkeypatch.setattr(
        wikimedia,
        "biography",
        AsyncMock(
            return_value=wikimedia.Biography(
                text="Carol are a band.",
                language="en",
                url="https://en.wikipedia.org/wiki/Carol_(band)",
                revision="42",
            )
        ),
    )
    # Drawing the Inbox would start one, over the fixture's unconfirmed album.
    monkeypatch.setattr(client.app.state.reconcile_runner, "start", Mock(return_value=False))
    return found


FILLED = "Filled in — Carol/artist.nfo"


def said() -> list[tuple[str, str | None]]:
    """What Activity says happened, oldest first: message, artist."""
    return [
        (e.message, e.artist_id) for e in reversed(activity_store.recent(source=Source.ACTIVITY))
    ]


def outcomes() -> list[tuple[str, str | None]]:
    """What it says happened to an artist: starting up says things of its own
    about the library's albums."""
    return [(message, artist) for message, artist in said() if artist is not None]


def ignore(client, *, on=True):
    return client.post(f"/artist/{CAROL}/ignore-update", data={"ignore": "true"} if on else {})


def route(client, review_from) -> None:
    state = client.app.state
    state.cfg = state.cfg.model_copy(update={"gardener": GardenerConfig(review_from=review_from)})


def listed_updates(client) -> tuple[list[str], list[str]]:
    """The artists with an update, by the Artists page's filter and the Inbox."""
    route(client, Significance.COSMETIC)
    view = client.get("/artists", params={"updates": "any"}).context["artists_view"]
    inbox = BeautifulSoup(client.get("/tasks").text, "html.parser")
    cards = inbox.select("#inbox-artist-updates .update-card a[href^='/artist/']")
    return [a.name for a in view["rows"]], [a.get_text(strip=True) for a in cards]


# --- Filling in ---------------------------------------------------------------


def test_a_new_nfo_is_filled_in_with_the_check_off_and_nothing_else_is_asked(library):
    """Alice's artist and the library's albums have never been read either."""
    path = library.create()

    library.run(ticks=2)

    profile = artist_nfo.read(path)
    assert (profile.name, profile.mbid, profile.sort_name) == ("Carol", CAROL, "Carol, The")
    assert ("Formed", "1999") in profile.facts
    assert artist_nfo.with_biography(profile, path.parent).biography == "Carol are a band."
    # One request, over two passes: the second finds nothing to do.
    assert library.asked == [CAROL]
    assert outcomes() == [("Created NFO", CAROL), (FILLED, CAROL)]
    # Its image is looked up once too (test_artist_image_queue.py): none here.
    assert [p.name for p in path.parent.iterdir() if p.is_file()] == ["artist.nfo"]


def test_a_new_nfo_is_filled_in_once_its_folder_is_renamed(library):
    """#1425: it's the artist's NFO wherever the folder is."""
    path = rename_folder(library.create(), "Carol, The")
    library.run(ticks=2)
    assert artist_nfo.read(path).sort_name == "Carol, The"
    assert library.asked == [CAROL]
    filled = library.writes()["Filled in — Carol, The/artist.nfo"]
    assert filled.undoable and filled.created


def test_both_writes_are_in_history_with_where_the_biography_came_from(library):
    library.create()
    library.run()
    writes = library.writes()
    assert list(writes) == [FILLED, "Created NFO"]
    assert [c.field for c in writes["Created NFO"].changes] == ["name", "musicbrainzartistid"]
    assert [c.field for c in writes[FILLED].changes] == [
        "sortname",
        "type",
        "formed",
        "biography",
    ]
    page = library.page()
    assert page.context["biography_credit"].url == "https://en.wikipedia.org/wiki/Carol_(band)"


def test_the_check_being_on_asks_about_new_nfos_first_and_keeps_its_own_rate(library):
    """The library's three albums and Alice have never been read: one tick's
    share of them is one, whether or not there are new NFOs to fill in."""
    library.create()
    library.create("Dave", DAVE)

    library.run(level="review")

    assert library.asked[:2] == [CAROL, DAVE]
    (routine,) = library.asked[2:]
    assert routine not in (CAROL, DAVE)


def test_an_answer_a_visit_brought_is_written_without_asking_again(library):
    path = library.create()
    assert library.page().status_code == 200
    library.client.get(f"/artist/{CAROL}?check=1")
    assert library.asked == [CAROL]
    before = path.read_bytes()

    library.run()

    assert library.asked == [CAROL]
    assert path.read_bytes() != before
    assert artist_nfo.read(path).sort_name == "Carol, The"


def test_an_answer_from_before_the_file_was_created_is_read_again(library):
    activity_store.store_artist(CAROL, answer(CAROL, "Carol", **{"sort-name": "Stale"}))
    path = library.create()
    library.run()
    assert library.asked == [CAROL]
    assert artist_nfo.read(path).sort_name == "Carol, The"


def test_an_artist_musicbrainz_has_little_on_is_asked_about_once(library):
    """It still holds only a name and an ID, so nothing in the file says it
    has been looked at: the stored answer does, through a restart."""
    library.answers[CAROL] = {"id": CAROL, "name": "Carol"}
    path = library.create()
    before = path.read_bytes()
    library.run(ticks=2)
    library.run()
    assert library.asked == [CAROL]
    assert path.read_bytes() == before
    assert outcomes() == [("Created NFO", CAROL)]


def test_an_artist_musicbrainz_has_no_record_of_is_asked_about_once(library):
    """Nothing is stored for an absence, so this is this session's memory."""
    library.answers[CAROL] = mb_lookup.ArtistNotFoundError("gone")
    path = library.create()
    before = path.read_bytes()
    library.run(ticks=3)
    assert library.asked == [CAROL]
    assert path.read_bytes() == before


def test_a_failed_biography_lookup_leaves_the_rest_filled_in(library):
    """What a later read finds is an ordinary update."""
    path = library.create()
    found = wikimedia.biography.return_value
    wikimedia.biography.side_effect = wikimedia.WikimediaError("down")
    library.run()
    profile = artist_nfo.read(path)
    assert (profile.sort_name, profile.biography_digest) == ("Carol, The", None)
    filled = path.read_bytes()

    wikimedia.biography.side_effect = None
    wikimedia.biography.return_value = found
    activity_store._ensure().execute(
        "UPDATE mb_artist_cache SET fetched_at = ?",
        ((datetime.now(UTC) - timedelta(days=2)).isoformat(),),
    )
    library.client.get(f"/artist/{CAROL}?check=1")
    library.run()
    assert path.read_bytes() == filled
    assert listed_updates(library.client) == (["Carol"], ["Carol"])


# --- Only what Harmonist just made --------------------------------------------


def edited(path: Path) -> None:
    path.write_text(path.read_text().replace("</artist>", "<mood>Wistful</mood></artist>"))


def spaced(path: Path) -> None:
    path.write_text(path.read_text() + "\n")


@pytest.mark.parametrize("change", [edited, spaced], ids=["a field", "a newline"])
def test_a_file_anything_has_touched_is_an_ordinary_update(library, change):
    path = library.create()
    change(path)
    library.client.get(f"/artist/{CAROL}?check=1")
    before = path.read_bytes()
    library.run(ticks=2)
    assert library.asked == [CAROL]
    assert path.read_bytes() == before
    assert listed_updates(library.client) == (["Carol"], ["Carol"])


def test_a_file_created_whole_is_an_ordinary_update(library):
    """As the artist page creates one, still byte for byte as it was made."""
    path = library.create(sortname="Carol, A")
    before = path.read_bytes()
    library.run()
    assert library.asked == []
    activity_store.store_artist(CAROL, library.answers[CAROL])
    library.run()
    assert path.read_bytes() == before
    assert listed_updates(library.client) == (["Carol"], ["Carol"])


def test_a_file_created_with_a_picture_is_an_ordinary_update(library):
    """The artist page's Create had no more to write, but it did ask."""
    path = library.create(
        picture=nfo_history.NewPicture(
            JPEG, nfo_history.PictureCredit("fanart.tv", "https://fanart.tv/artist/1")
        )
    )
    before = path.read_bytes()
    library.run()
    assert (library.asked, path.read_bytes()) == ([], before)


@pytest.mark.parametrize("little", [False, True], ids=["whole", "name only"])
def test_a_file_already_filled_in_is_an_ordinary_update(library, little):
    """Even where filling it in left no more than a name and an ID."""
    path = library.create(name="carol", folder="Carol")
    if little:
        library.answers[CAROL] = {"id": CAROL, "name": "Carol"}
    library.run()
    filled = path.read_bytes()
    assert artist_nfo.read(path).name == "Carol"

    activity_store.store_artist(CAROL, answer(CAROL, "Caroline"))
    library.run(ticks=2)

    assert library.asked == [CAROL]
    assert path.read_bytes() == filled
    assert listed_updates(library.client) == (["Carol"], ["Carol"])


def test_one_just_filled_in_has_no_update_before_it_is_read_again(library, monkeypatch):
    """History has the filling in a moment before the list of NFOs does, which
    still has the file as it was created (#1389)."""
    path = library.create()
    before_the_nfos_are_read_again(library.client, monkeypatch, library.run)
    assert artist_nfo.read(path).sort_name == "Carol, The"
    assert listed_updates(library.client) == ([], [])


@pytest.mark.parametrize("renamed", [False, True])
def test_one_put_back_as_it_was_created_is_an_ordinary_update(library, monkeypatch, renamed):
    """By hand, so History's last write isn't what the file holds, and the
    list is right about it."""
    path = library.create()
    created = path.read_bytes()
    library.run()
    path.write_bytes(created)
    if renamed:
        path = rename_folder(path, "Carol, The")
    before_the_nfos_are_read_again(library.client, monkeypatch, lambda: None)
    assert listed_updates(library.client) == (["Carol"], ["Carol"])
    library.run()
    assert path.read_bytes() == created


def test_undoing_an_apply_is_not_filled_in_again(library):
    """The bytes are as Harmonist created them, but the user has said no, so
    the update is ignored rather than listed (#1382)."""
    path = library.create()
    before = path.read_bytes()
    activity_store.store_artist(CAROL, library.answers[CAROL])
    file_key = id_registry.get_or_mint(path)
    token = library.page().context["nfo_updates"][file_key].token
    library.client.post(f"/artist/{CAROL}/update", data={"file": file_key, "token": token})
    applied = next(m for m in library.writes() if m.startswith("Updated"))
    undo(library.client, library.writes()[applied].event_id)
    assert path.read_bytes() == before

    library.run(ticks=2)

    assert library.asked == []
    assert path.read_bytes() == before
    assert listed_updates(library.client) == ([], [])


def test_an_update_ignored_since_is_left_alone(library):
    path = library.create()
    before = path.read_bytes()
    library.client.get(f"/artist/{CAROL}?check=1")
    ignore(library.client)
    library.run(ticks=2)
    assert path.read_bytes() == before
    ignore(library.client, on=False)
    library.run()
    assert path.read_bytes() != before
    assert library.asked == [CAROL]


def test_an_ignored_update_is_the_users_even_once_musicbrainz_changes(library):
    """The ignore lapses, as any does, and the update it held back is offered
    rather than written."""
    path = library.create()
    before = path.read_bytes()
    library.client.get(f"/artist/{CAROL}?check=1")
    ignore(library.client)
    activity_store.store_artist(CAROL, answer(CAROL, "Carol", **{"sort-name": "Newer"}))
    library.run(ticks=2)
    assert path.read_bytes() == before
    assert library.asked == [CAROL]
    assert listed_updates(library.client) == (["Carol"], ["Carol"])


def test_an_ignore_from_before_the_file_was_created_doesnt_hold(library):
    """Creating it is the newer decision."""
    activity_store.store_artist(CAROL, library.answers[CAROL])
    version = main.artist_updates.answer_version(activity_store.cached_artist(CAROL))
    activity_store.ignore_artist_update(CAROL, answer_version=version)
    path = library.create()
    library.run()
    assert artist_nfo.read(path).sort_name == "Carol, The"
    assert activity_store.ignored_artist_updates() == {}


def test_two_files_of_one_artist_are_a_conflict_to_settle_first(library):
    path = library.create()
    before = path.read_bytes()
    other = library.root / "Zines" / "Carol" / "artist.nfo"
    other.parent.mkdir(parents=True)
    other.write_bytes(before)
    library.run()
    assert library.asked == []
    assert (path.read_bytes(), other.read_bytes()) == (before, before)


def test_while_it_waits_its_update_isnt_listed_or_announced(library):
    """MusicBrainz had nothing to add when the file was created, and has now,
    which is news about any other file."""
    activity_store.store_artist(CAROL, {"id": CAROL, "name": "Carol"})
    library.create()
    activity_store._ensure().execute(
        "UPDATE mb_artist_cache SET fetched_at = ?",
        ((datetime.now(UTC) - timedelta(days=2)).isoformat(),),
    )
    library.client.get(f"/artist/{CAROL}?check=1")
    assert library.asked == [CAROL]
    assert listed_updates(library.client) == ([], [])
    assert outcomes() == [("Created NFO", CAROL)]
    # Its own page still says what MusicBrainz has that the file doesn't.
    assert len(library.page().context["nfo_updates"]) == 1


def test_a_file_that_cant_be_written_is_said_once_and_waits_as_an_update(library, monkeypatch):
    path = library.create()
    before = path.read_bytes()
    monkeypatch.setattr(nfo_writer, "_replace", Mock(side_effect=PermissionError(13, "Read-only")))
    app = library.app()
    route(library.client, Significance.COSMETIC)

    async def run():
        async with app.router.lifespan_context(app):
            await tick(app)
            await tick(app)
            app.state.cfg = library.client.app.state.cfg
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
            ) as browser:
                return (await browser.get("/tasks")).text

    inbox = BeautifulSoup(asyncio.run(run()), "html.parser")
    assert library.asked == [CAROL]
    assert path.read_bytes() == before
    refused = [m for m, _artist in outcomes() if m.startswith("Not filled in")]
    assert refused == ["Not filled in — couldn't write the file or read its folder: Read-only"]
    assert len(inbox.select("#inbox-artist-updates .update-card")) == 1


# --- What drawing a page costs ------------------------------------------------


@pytest.fixture
def lookups(monkeypatch) -> list[list[str]]:
    """The files each request asked History about."""
    asked: list[list[str]] = []
    read = ArtistStore.newest_nfo_writes

    async def counted(store, files):
        asked.append(sorted(files.values()))
        return await read(store, files)

    monkeypatch.setattr(ArtistStore, "newest_nfo_writes", counted)
    return asked


LISTINGS = ["/artists", "/tasks", "/status"]


def test_listing_a_library_with_no_new_nfo_asks_history_nothing(library, lookups):
    path = library.create(sortname="Carol, The")
    edited(path)
    activity_store.store_artist(CAROL, library.answers[CAROL])
    for url in LISTINGS:
        assert library.client.get(url).status_code == 200
    assert lookups == []
    # Only about the file that could be one, beside Alice's and this.
    library.create("Dave", DAVE)
    for url in LISTINGS:
        library.client.get(url)
    assert lookups == [["Dave/artist.nfo"]] * 3


def test_history_that_cant_be_read_lists_no_verdict_and_writes_nothing(library, monkeypatch):
    path = library.create()
    before = path.read_bytes()
    activity_store.store_artist(CAROL, library.answers[CAROL])

    async def unreadable(_store, _files):
        raise activity_store.StoreUnavailableError("could not read the NFO writes")

    monkeypatch.setattr(ArtistStore, "newest_nfo_writes", unreadable)
    library.run(level="review")
    (routine,) = library.asked  # the check goes on without them
    assert routine != CAROL
    assert path.read_bytes() == before
    assert outcomes() == [("Created NFO", CAROL)]
    route(library.client, Significance.COSMETIC)
    inbox = library.client.get("/tasks")
    assert inbox.context["artist_updates_unavailable"]
    view = library.client.get("/artists").context["artists_view"]
    (updates,) = [facet for facet in view["facets"] if facet["key"] == "updates"]
    assert {choice["count"] for choice in updates["choices"]} == {None}


def test_a_merge_is_written_with_the_rest_and_one_undo_removes_the_file(library):
    """The file leaves the page it was created from, as its tags still say."""
    library.answers[CAROL] = answer(DAVE, "Dave")
    path = library.create()
    library.run()
    assert artist_nfo.read(path).mbid == DAVE
    (message,) = library.writes(DAVE)
    write = library.writes(DAVE)[message]
    assert message == f"{FILLED}; merged on MusicBrainz into Dave"
    assert write.undoable and write.created
    response = undo(library.client, write.event_id, DAVE)
    assert flash(response)["verb"] == "Removed NFO"
    assert response.headers["HX-Redirect"] == f"/artist/{CAROL}"
    assert not path.exists()


# --- MusicBrainz failing ------------------------------------------------------


def test_a_failed_read_is_tried_again_at_the_next_tick(library):
    library.answers[CAROL] = mb_lookup.MBError("down")
    path = library.create()
    app = library.app()

    async def run():
        async with app.router.lifespan_context(app):
            await tick(app)
            library.answers[CAROL] = answer(CAROL, "Carol")
            await tick(app)

    asyncio.run(run())
    assert library.asked == [CAROL, CAROL]
    assert artist_nfo.read(path).sort_name == "Carol, The"


def some(library, count) -> list[str]:
    """`count` new NFOs, oldest first, by their artists' IDs."""
    ids = [f"aaaaaaaa-0000-4000-8000-{n:012d}" for n in range(count)]
    for n, mbid in enumerate(ids):
        library.create(f"Artist {n}", mbid)
        library.answers[mbid] = answer(mbid, f"Artist {n}")
    return ids


def test_five_failures_in_a_row_end_the_filling_in(library):
    """The rest wait for the next tick, and it's said once."""
    ids = some(library, 7)
    for mbid in ids:
        library.answers[mbid] = mb_lookup.MBError("down")
    app = library.app()

    async def run():
        async with app.router.lifespan_context(app):
            await tick(app)
            assert library.asked == ids[:5]
            library.asked.clear()
            await tick(app)

    asyncio.run(run())
    assert library.asked == ids[5:6]  # still backing off, so one
    (gave_up,) = [m for m, _artist in said() if "giving up" in m]
    assert "filling in artist NFOs: giving up after 5 MusicBrainz failures" in gave_up


def test_an_artist_musicbrainz_always_fails_on_holds_nothing_else_up(library):
    """It's the oldest, and the pass is backing off from a run of failures, so
    one more ends the filling in. Neither the other new NFOs nor the library's
    own check may wait behind it."""
    stuck, *rest = some(library, 3)
    library.answers[stuck] = mb_lookup.MBError("a 500 for this artist alone")
    app = library.app("review")

    async def run():
        async with app.router.lifespan_context(app):
            await tick(app)
            assert library.asked[:3] == [stuck, *rest]
            assert len(library.asked) == 4  # and one of the library's own

            # An outage since, over now, with another new NFO.
            gardener._consecutive_failures = gardener._GIVE_UP_AFTER
            library.asked.clear()
            path = await asyncio.to_thread(library.create)
            await asyncio.to_thread(app.state.scan_runner.refresh_nfo, path)
            await tick(app)
            assert library.asked[:2] == [CAROL, stuck]
            assert len(library.asked) == 3
            assert (await asyncio.to_thread(artist_nfo.read, path)).sort_name == "Carol, The"

            # Alone, its failure is what ends the filling in. The check still runs.
            gardener._consecutive_failures = gardener._GIVE_UP_AFTER
            library.asked.clear()
            await tick(app)

    asyncio.run(run())
    assert library.asked[:1] == [stuck]
    assert len(library.asked) == 2


def test_one_still_to_be_read_isnt_in_the_checks_own_queue_as_well(library, monkeypatch):
    """The check's share is a fraction of its queue, so several hundred would
    multiply it. Once answered about, each joins the queue as any artist does."""
    library.create()
    library.create("Dave", DAVE)
    library.answers[DAVE] = mb_lookup.MBError("down")
    queued = []

    async def sweep(_albums, *, jobs, artists):
        queued.append(artists.ids)

    monkeypatch.setattr(gardener, "sweep", sweep)
    library.run(level="review")
    assert queued == [{ALICE, CAROL}]


def new(number=0, *, created=None, read=None, ready=False) -> gardener.NewNfo:
    return gardener.NewNfo(
        path=Path(f"/music/{number}/artist.nfo"),
        mbid=f"aaaaaaaa-0000-4000-8000-{number:012d}",
        label=f"Artist {number}",
        created_at=created or datetime(2026, 12, 1, tzinfo=UTC) + timedelta(seconds=number),
        read_at=read,
        ready=ready,
    )


def test_a_pass_takes_what_fits_in_it_oldest_first():
    """Those already read cost no request, so they're besides."""
    waiting = [new(n) for n in reversed(range(305))]
    ready = new(400, read=datetime(2026, 12, 2, tzinfo=UTC), ready=True)
    due = gardener.new_nfos_due([*waiting, ready])
    assert [n.label for n in due] == [f"Artist {n}" for n in (400, *range(300))]


def test_one_already_read_with_nothing_to_add_is_left_out():
    """So the status bar has nothing to show for it, pass after pass."""
    assert gardener.new_nfos_due([new(read=datetime(2026, 12, 2, tzinfo=UTC))]) == []


# --- Stopping -----------------------------------------------------------------


def stop(app) -> None:
    """What the lifespan does first on the way out."""
    app.state.scan_runner.jobs.stop()
    app.state.scan_runner.stop()
    app.state.artist_work.stop()


def test_stopping_during_the_read_leaves_it_for_the_next_start(library, monkeypatch):
    path = library.create()
    before = path.read_bytes()
    app = library.app()
    answering = mb_lookup.fetch_artist_async

    async def run():
        entered = asyncio.Event()

        async def held(mbid):
            entered.set()
            await asyncio.Future()  # until the runtime cancels it

        monkeypatch.setattr(mb_lookup, "fetch_artist_async", held)
        async with app.router.lifespan_context(app):
            ticking = asyncio.create_task(tick(app))
            await asyncio.wait_for(entered.wait(), 10)
            stop(app)
            await asyncio.wait_for(ticking, 10)

    asyncio.run(run())
    assert path.read_bytes() == before
    assert (gardener._consecutive_failures, gardener._unanswered) == (0, {})
    assert outcomes() == [("Created NFO", CAROL)]

    monkeypatch.setattr(mb_lookup, "fetch_artist_async", answering)
    library.run()
    assert library.asked == [CAROL]
    assert artist_nfo.read(path).sort_name == "Carol, The"


def test_stopping_between_the_read_and_the_write_costs_no_second_request(library, monkeypatch):
    """Nor does the check follow a pass that Harmonist is stopping."""
    path = library.create()
    before = path.read_bytes()
    app = library.app("review")
    admit = artist_work.ArtistWork.write_async

    async def stopping(work, target, fn):
        stop(app)
        return await admit(work, target, fn)

    monkeypatch.setattr(artist_work.ArtistWork, "write_async", stopping)
    check = AsyncMock()
    monkeypatch.setattr(gardener, "sweep", check)

    async def run():
        async with app.router.lifespan_context(app):
            await tick(app)

    asyncio.run(run())
    check.assert_not_called()
    assert library.asked == [CAROL]
    assert path.read_bytes() == before

    monkeypatch.setattr(artist_work.ArtistWork, "write_async", admit)
    library.run()
    assert library.asked == [CAROL]
    assert artist_nfo.read(path).sort_name == "Carol, The"


def test_stopping_during_the_write_finishes_and_records_it(library, monkeypatch):
    path = library.create()
    app = library.app()
    entered, release = threading.Event(), threading.Event()
    write = nfo_writer.write

    def held(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return write(*args, **kwargs)

    monkeypatch.setattr(nfo_writer, "write", held)

    async def run():
        lifespan = app.router.lifespan_context(app)
        await lifespan.__aenter__()
        try:
            ticking = asyncio.create_task(tick(app))
            assert await asyncio.to_thread(entered.wait, 10)
        finally:
            closing = asyncio.create_task(lifespan.__aexit__(None, None, None))
        while not app.state.artist_work.stopping:
            await asyncio.sleep(0)
        assert not closing.done()
        release.set()
        await asyncio.wait_for(closing, 10)
        await asyncio.wait_for(ticking, 10)

    asyncio.run(run())
    assert artist_nfo.read(path).sort_name == "Carol, The"
    assert outcomes() == [("Created NFO", CAROL), (FILLED, CAROL)]
    assert FILLED in library.writes()


def answer_again(library, _path):
    activity_store.store_artist(CAROL, answer(CAROL, "Carol", **{"sort-name": "Newer"}))


def ignored_meanwhile(library, _path):
    version = main.artist_updates.answer_version(activity_store.cached_artist(CAROL))
    activity_store.ignore_artist_update(CAROL, answer_version=version)


def removed(_library, path):
    path.unlink()


@pytest.mark.parametrize(
    ("change", "sort_name"),
    [
        (lambda _library, path: edited(path), ""),
        (answer_again, "Newer"),
        (ignored_meanwhile, ""),
        (removed, None),
    ],
    ids=["the file", "the answer", "ignored", "removed"],
)
def test_what_changes_before_the_write_is_judged_again_under_its_lock(
    library, monkeypatch, change, sort_name
):
    """The write waits for others to the same file, and the pass for the rest
    of its artists."""
    path = library.create()
    admit = artist_work.ArtistWork.write_async

    async def waited(work, target, fn):
        await asyncio.to_thread(change, library, path)
        return await admit(work, target, fn)

    monkeypatch.setattr(artist_work.ArtistWork, "write_async", waited)
    library.run()
    assert not [m for m, _artist in outcomes() if m.startswith("Not filled in")]
    if sort_name is None:
        assert not path.exists()
    else:
        assert artist_nfo.read(path).sort_name == sort_name


def test_a_file_changed_at_the_last_moment_is_left_alone_and_nothing_is_said(library, monkeypatch):
    """Nothing failed: it's an ordinary file now, and its update is listed."""
    path = library.create()
    judge = main._judged_now

    async def judged(*args, **kwargs):
        update = await judge(*args, **kwargs)
        await asyncio.to_thread(edited, path)
        return update

    monkeypatch.setattr(main, "_judged_now", judged)
    library.run()
    assert "<mood>Wistful</mood>" in path.read_text()
    assert artist_nfo.read(path).sort_name == ""
    assert outcomes() == [("Created NFO", CAROL)]
    assert listed_updates(library.client) == (["Carol"], ["Carol"])


def test_an_artist_a_page_reads_during_the_pass_isnt_asked_about_again(library, monkeypatch):
    """The last of several hundred is reached minutes after the pass began."""
    library.create()
    path = library.create("Dave", DAVE)
    fetch = library.fetch

    def meanwhile(mbid):
        activity_store.store_artist(DAVE, library.answers[DAVE])
        return fetch(mbid)

    monkeypatch.setattr(mb_lookup, "fetch_artist", meanwhile)
    library.run()
    assert library.asked == [CAROL]
    assert artist_nfo.read(path).sort_name == "Dave, The"


def test_a_file_touched_during_its_read_has_its_update_announced(library, monkeypatch):
    """It's an ordinary file by the time the answer comes, and the read that
    brought an update is the only one that can say so."""
    activity_store.store_artist(CAROL, {"id": CAROL, "name": "Carol"})
    path = library.create()
    app = library.app()
    fetch = library.fetch

    def touched(mbid):
        edited(path)
        app.state.scan_runner.refresh_nfo(path)
        return fetch(mbid)

    monkeypatch.setattr(mb_lookup, "fetch_artist", touched)

    async def run():
        async with app.router.lifespan_context(app):
            await tick(app)

    asyncio.run(run())
    assert artist_nfo.read(path).sort_name == ""
    assert outcomes()[1:] == [("Update available from MusicBrainz (identity)", CAROL)]


def test_a_failure_nobody_expected_ends_one_pass_and_not_the_next(library, monkeypatch):
    """Tried again every ten minutes, it would keep the check from ever running."""
    path = library.create()
    before = path.read_bytes()
    monkeypatch.setattr(nfo_writer, "write", Mock(side_effect=RuntimeError("a bug")))
    library.run(ticks=2, level="review")
    assert library.asked[0] == CAROL
    assert len(library.asked) == 2  # the second pass got as far as the check
    assert path.read_bytes() == before
    assert nfo_writer.write.call_count == 1


def test_the_tick_stands_aside_for_a_sync(library):
    path = library.create()
    before = path.read_bytes()
    app = library.app()

    async def run():
        async with app.router.lifespan_context(app):
            await settle_startup(app)
            runner = app.state.scan_runner
            reason = main._update_check_if_idle(
                app, _stub_runner(running=True), _stub_runner(), runner
            )
            await asyncio.wait_for(runner.jobs.wait_idle(), 10)
            return reason

    assert asyncio.run(run()) == "a sync or reconcile is using the MusicBrainz budget"
    assert (library.asked, path.read_bytes()) == ([], before)


# --- The status bar -----------------------------------------------------------


def test_the_status_bar_shows_the_filling_in_and_not_the_routine_check(library, monkeypatch):
    library.create()
    library.create("Dave", DAVE)
    seen: dict[str, list] = {}
    fetch = library.fetch

    def watched(mbid):
        seen[mbid] = progress.status()["jobs"]
        return fetch(mbid)

    async def release(mbid):
        watched(ALICE)
        raise mb_lookup.ReleaseGoneError("gone")

    monkeypatch.setattr(mb_lookup, "fetch_artist", watched)
    monkeypatch.setattr(mb_lookup, "fetch_release_async", release)
    library.run(level="review")

    job = {"label": "Filling in artist NFOs", "total": 2, "batching": True}
    assert seen == {
        CAROL: [{**job, "done": 0, "item": "Carol"}],
        DAVE: [{**job, "done": 1, "item": "Dave"}],
        ALICE: [],
    }
    assert progress.status()["finished"]["message"] == "2 artist NFOs filled in"


# --- Undo ---------------------------------------------------------------------


@pytest.mark.parametrize("ticks", [0, 1], ids=["before", "after"])
def test_one_undo_removes_the_file_before_or_after_its_filled_in(library, ticks):
    path = library.create()
    if ticks:
        library.run(ticks)
    ((message, write),) = [(m, w) for m, w in library.writes().items() if w.undoable]
    assert message == (FILLED if ticks else "Created NFO")
    page = BeautifulSoup(library.page().text, "html.parser")
    (button,) = page.select("button[hx-post$=undo]")
    assert button["hx-confirm"] == "Remove Carol/artist.nfo?"
    assert button["title"] == "Remove the NFO Harmonist created"

    response = undo(library.client, write.event_id)

    assert flash(response)["verb"] == "Removed NFO"
    assert not path.exists()
    removal = next(w for m, w in library.writes().items() if m.startswith("Removed NFO"))
    assert {c.field for c in removal.changes} == (
        {"name", "musicbrainzartistid"}
        | ({"sortname", "type", "formed", "biography"} if ticks else set())
    )
    assert all(c.after is None for c in removal.changes)
    assert not any(w.undoable for w in library.writes().values())

    asked = list(library.asked)
    library.run(ticks=2)
    assert not path.exists()
    assert library.asked == asked


def test_a_page_drawn_before_the_filling_in_is_told_so(library):
    """Its Undo is the creation's, for a file that has been written since."""
    path = library.create()
    event_id = library.writes()["Created NFO"].event_id
    library.run()
    before = path.read_bytes()
    response = flash(undo(library.client, event_id))
    assert (response["verb"], response["details"], response["level"]) == (
        "Couldn't undo",
        "Carol/artist.nfo has changed since it was created",
        Level.ERROR,
    )
    assert path.read_bytes() == before


def test_a_file_changed_since_it_was_filled_in_is_left_alone(library):
    path = library.create()
    library.run()
    event_id = library.writes()[FILLED].event_id
    edited(path)
    before = path.read_bytes()
    assert not any(w.undoable for w in library.writes().values())
    response = undo(library.client, event_id)
    assert flash(response)["level"] == Level.ERROR
    assert path.read_bytes() == before


def test_creating_it_again_starts_again(library):
    """Filled in from a read of its own: the last one answered for a file that
    has gone since."""
    library.create()
    library.run()
    undo(library.client, library.writes()[FILLED].event_id)
    path = library.create()
    library.run()
    assert library.asked == [CAROL, CAROL]
    assert artist_nfo.read(path).sort_name == "Carol, The"
    newest = max(library.page().context["history_writes"].values(), key=lambda w: w.event_id)
    assert flash(undo(library.client, newest.event_id))["verb"] == "Removed NFO"
    assert not path.exists()
