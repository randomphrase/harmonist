"""Creating artists' NFOs from the Inbox, several at once (#1186): the group,
off until Settings asks for it, Create, which writes a name and an ID and
leaves the rest to the background check, and Leave it."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from bs4 import BeautifulSoup

from harmonist import (
    activity_store,
    album_writes,
    artist_nfo,
    artists,
    auto_apply,
    config,
    fanart_tv,
    gardener,
    mb_lookup,
    nfo_history,
    progress,
)
from harmonist.activity_store import Source
from harmonist.config import ArtistsConfig
from harmonist.web import artist_work, main
from test.test_artist_create_nfo import album
from test.test_artist_web import BOB, artist_client

__all__ = ["artist_client"]

CAROL = "77777777-7777-4777-8777-777777777777"
DAVE = "88888888-8888-4888-8888-888888888888"


def answer(mbid, name):
    return {
        "id": mbid,
        "name": name,
        "sort-name": f"{name}, The",
        "type": "Group",
        "life-span": {"begin": "1999"},
    }


@pytest.fixture(autouse=True)
def _restarted():
    """What a restart forgets about MusicBrainz, and the status bar."""

    def forget() -> None:
        gardener._asked.clear()
        gardener._unanswered.clear()
        gardener._consecutive_failures = 0
        progress.reset()

    forget()
    yield
    forget()


class Library:
    """Carol's album in a folder of her name, Dave's in one of his, and Bob's
    loose in the library, with MusicBrainz answering for each and every
    question it's asked landing in `asked`."""

    def __init__(self, client, cfg) -> None:
        self.client = client
        self.root: Path = cfg.paths.music_dir
        self.asked: list[str] = []
        self.answers = {CAROL: answer(CAROL, "Carol"), DAVE: answer(DAVE, "Dave")}

    def fetch(self, mbid):
        self.asked.append(mbid)
        return dict(self.answers[mbid])

    def offering(self, on: bool = True) -> None:
        """Settings, asking for the group or not."""
        state = self.client.app.state
        state.cfg = state.cfg.model_copy(
            update={"artists": state.cfg.artists.model_copy(update={"inbox_without_nfo": on})}
        )

    def inbox(self, **params: str) -> BeautifulSoup:
        return BeautifulSoup(self.client.get("/tasks", params=params).text, "html.parser")

    def cards(self, **params: str) -> dict[str, str]:
        """Each card the group shows: its checkbox's value, by artist name."""
        found: dict[str, str] = {}
        for card in self.inbox(**params).select("#inbox-artist-nfos .nfo-card"):
            name, pick = card.select_one("a"), card.select_one(".update-pick")
            assert name is not None and pick is not None
            found[name.get_text(strip=True)] = str(pick["value"])
        return found

    def badge(self) -> int:
        return self.client.get("/status").json()["counts"]["inbox"]

    def create(self, *picks: str) -> httpx.Response:
        """Post a selection of cards, and wait for the pass it starts and the
        filling in that follows, with the artist runtime on this test's loop,
        as the app's lifespan would own it."""
        client = self.client
        client.app.state.scan_runner.refresh_now()

        async def run() -> httpx.Response:
            work = artist_work.ArtistWork()
            client.app.state.artist_work = work
            client.app.state.scan_runner.jobs.attach_loop()
            try:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=client.app),
                    base_url="http://127.0.0.1",
                    headers={"HX-Request": "true"},
                ) as browser:
                    response = await browser.post("/artist-nfos/create", data={"artist": picks})
                await client.app.state.scan_runner.jobs.wait_idle()
                return response
            finally:
                del client.app.state.artist_work
                await work.close()

        return asyncio.run(run())

    def leave(self, key=CAROL, *, on: bool = True) -> httpx.Response:
        return self.client.post(f"/artist/{key}/leave-nfo", data={"leave": "true"} if on else {})

    def nfo(self, name="Carol") -> Path:
        return self.root / name / "artist.nfo"


@pytest.fixture
def library(artist_client, monkeypatch):
    client, cfg, _network = artist_client
    found = Library(client, cfg)
    album(found.root, "Carol/First", 1, ["Carol"], [CAROL])
    album(found.root, "Dave/Second", 2, ["Dave"], [DAVE])
    monkeypatch.setattr(mb_lookup, "fetch_artist", found.fetch)
    # Drawing the Inbox would start one, over the fixture's unconfirmed album.
    monkeypatch.setattr(client.app.state.reconcile_runner, "start", Mock(return_value=False))
    return found


def status(response) -> dict:
    return json.loads(response.headers["HX-Trigger"])["harmonist-status"]


def said(prefix: str) -> list[tuple[str | None, str]]:
    """What Activity says, oldest first, of what starts with `prefix`: the
    artist, and the message."""
    return [
        (e.artist_id, e.message)
        for e in reversed(activity_store.recent(source=Source.ACTIVITY))
        if e.message.startswith(prefix)
    ]


# --- The group -----------------------------------------------------------------


def test_the_group_is_off_until_settings_asks_for_it(library):
    """The filter lists the artists either way."""
    before = library.badge()
    assert library.cards() == {}
    library.offering()
    assert set(library.cards()) == {"Carol", "Dave"}
    assert library.badge() == before + 2
    creatable = library.client.get("/artists", params={"nfo": "creatable"})
    assert [a.name for a in creatable.context["artists_view"]["rows"]] == ["Carol", "Dave"]


def test_a_card_names_the_artist_and_their_albums_and_where_the_file_would_go(library):
    """As the Artists page lists them, with where the file would go as the
    tooltip. Only artists with such a folder: nothing in the Inbox could clear
    Bob's card, whose album is loose in the library, nor Alice's, who has an
    NFO."""
    library.offering()
    card = library.inbox().select_one(f"#artist-nfo-{CAROL}")
    assert card.select_one("a")["href"] == f"/artist/{CAROL}"
    assert card["title"] == "Carol/artist.nfo"
    assert card.get_text(" ", strip=True) == "Carol 1 album"
    # No album's cover: it would say nothing about the artist (#1186).
    assert card.select("img") == []
    assert library.inbox().select_one(f"#artist-nfo-{BOB}") is None
    # Drawing it asks nothing of MusicBrainz.
    assert library.asked == []


def test_the_card_names_its_folder_by_a_token_not_a_path(library):
    library.offering()
    key, token = library.cards()["Carol"].split(":")
    assert key == CAROL
    assert token == artists.place_token(library.root / "Carol")
    assert "/" not in token


def test_the_group_draws_sixty_artists_at_a_time(library):
    """The page the Inbox's refresh names, a line each, while the heading's
    pager counts them all: a library can have hundreds (#1186)."""
    for i in range(61):
        name = f"Artist {i:02d}"
        album(library.root, f"{name}/Album", 10 + i, [name], [f"{i:08d}-0000-4000-8000-{i:012d}"])
    library.offering()
    first = list(library.cards())
    assert first == [f"Artist {i:02d}" for i in range(60)]
    inbox = library.inbox()
    head = inbox.select_one("#inbox-artist-nfos-head")
    assert head.select_one(".inbox-pager__range").get_text(strip=True) == "1–60 of 63"
    # The pager says how many, so the count beside the title is for the
    # folded heading only.
    assert "inbox-fold__folded" in head.select_one("h2 span")["class"]
    # The first page is what the group shows unless told otherwise, so the
    # Inbox's refresh is told only of another.
    assert inbox.select_one('input[name="first.nfo"]') is None
    assert head.select_one('[hx-vals*="first.nfo"]')["hx-vals"] == '{"first.nfo": "61"}'
    second = library.inbox(**{"first.nfo": "61"})
    assert second.select_one('input[name="first.nfo"]')["value"] == "61"
    rest = list(library.cards(**{"first.nfo": "61"}))
    assert rest == ["Artist 60", "Carol", "Dave"]
    # There is no size to choose, as there is for tag updates: one asked for
    # anyway changes nothing.
    assert inbox.select_one('[name="show.nfo"]') is None
    assert list(library.cards(**{"first.nfo": "61", "show.nfo": "20"})) == rest


def test_a_group_on_one_page_counts_its_artists_beside_the_title(library):
    """With no pager to say how many there are, the count beside the title
    stays while the group is open, as it doesn't on a group of pages."""
    library.offering()
    head = library.inbox().select_one("#inbox-artist-nfos-head")
    assert head.select_one(".inbox-pager") is None
    count = head.select_one("h2 span")
    assert count.get_text(strip=True) == "· 2"
    assert "inbox-fold__folded" not in count["class"]


# --- Create --------------------------------------------------------------------


def test_create_writes_the_name_and_id_and_asks_nothing(library, monkeypatch):
    """The background check then fills them in, started at once."""
    start = Mock(return_value=None)
    monkeypatch.setattr(main, "_start_filling_in", start)
    library.offering()
    response = library.create(library.cards()["Carol"])
    assert status(response)["verb"] == "Creating NFOs"
    profile = artist_nfo.read(library.nfo())
    assert (profile.name, profile.mbid) == ("Carol", CAROL)
    assert nfo_history.bare(profile)
    assert library.asked == []
    assert not library.nfo("Dave").exists()
    assert start.call_args.kwargs == {"check": False}
    assert said("Created NFO") == [(CAROL, "Created NFO — Carol/artist.nfo")]
    assert "Carol" not in library.cards()


def test_what_create_writes_is_filled_in_by_the_check_and_one_undo_removes_it(library):
    library.offering()
    library.create(library.cards()["Carol"], library.cards()["Dave"])
    assert sorted(library.asked) == [CAROL, DAVE]
    profile = artist_nfo.read(library.nfo())
    assert profile.sort_name == "Carol, The"
    page = library.client.get(f"/artist/{CAROL}")
    writes = page.context["history_writes"]
    entries = [(e.message, writes[e.id]) for e in page.context["history"] if e.id in writes]
    assert [m for m, _w in entries] == [
        "Filled in — Carol/artist.nfo",
        "Created NFO — Carol/artist.nfo",
    ]
    ((message, write),) = [(m, w) for m, w in entries if w.undoable]
    assert message.startswith("Filled in")
    undone = library.client.post(f"/artist/{CAROL}/undo", data={"event_id": write.event_id})
    assert status(undone)["verb"] == "Removed NFO"
    assert not library.nfo().exists()


def test_the_pass_create_starts_leaves_images_to_the_timer(library, monkeypatch):
    """Or creating a few at a time would outrun the images' pacing (#1303)."""
    thumb = AsyncMock(return_value=None)
    monkeypatch.setattr(fanart_tv, "artist_thumb", thumb)
    library.offering()
    library.create(library.cards()["Carol"])
    assert artist_nfo.read(library.nfo()).sort_name == "Carol, The"  # the pass ran
    thumb.assert_not_called()
    listed = BeautifulSoup(library.client.get("/artists").text, "html.parser")
    (queued,) = [c for c in listed.select(".artist-card") if "Image queued" in c.get_text()]
    assert "Carol" in queued.get_text()


def test_only_the_selection_is_created(library, monkeypatch):
    monkeypatch.setattr(main, "_start_filling_in", Mock(return_value=None))
    library.offering()
    library.create(library.cards()["Dave"])
    assert library.nfo("Dave").exists()
    assert not library.nfo().exists()
    assert list(library.cards()) == ["Carol"]


def test_a_folder_that_has_changed_since_the_card_gets_nothing(library, monkeypatch):
    monkeypatch.setattr(main, "_start_filling_in", Mock(return_value=None))
    library.offering()
    pick = library.cards()["Carol"]
    (library.root / "Carol").rename(library.root / "Old")
    (library.root / "Elsewhere" / "Carol").mkdir(parents=True)
    (library.root / "Old" / "First").rename(library.root / "Elsewhere" / "Carol" / "First")
    library.create(pick)
    assert not (library.root / "Elsewhere" / "Carol" / "artist.nfo").exists()
    assert said("NFO not created") == [
        (
            CAROL,
            "NFO not created — its folder is now Elsewhere/Carol, not the one its card showed",
        )
    ]


def test_an_nfo_that_appeared_since_the_card_is_left_alone(library, monkeypatch):
    monkeypatch.setattr(main, "_start_filling_in", Mock(return_value=None))
    library.offering()
    pick = library.cards()["Carol"]
    library.nfo().write_text("<artist><name>Someone's</name></artist>")
    library.create(pick)
    assert library.nfo().read_text() == "<artist><name>Someone's</name></artist>"
    assert said("NFO not created") == [
        (
            CAROL,
            "NFO not created — The folder “Carol” has an NFO that isn't identified as this artist",
        )
    ]


def test_creating_twice_writes_once(library, monkeypatch):
    monkeypatch.setattr(main, "_start_filling_in", Mock(return_value=None))
    library.offering()
    pick = library.cards()["Carol"]
    library.create(pick)
    written = library.nfo().read_bytes()
    library.create(pick)
    assert library.nfo().read_bytes() == written
    assert [m for _a, m in said("Created NFO")] == ["Created NFO — Carol/artist.nfo"]
    assert said("NFO not created") == [(CAROL, "NFO not created — this artist has an NFO already")]


def test_nothing_selected_creates_nothing(library):
    response = library.client.post("/artist-nfos/create", data={})
    assert status(response)["verb"] == "Nothing created"


def test_while_a_selection_is_created_its_lines_and_heading_say_so(library):
    """Its heading says so in Create's place, since the selection is the
    group's own (#1219), with the word its lines use (#1221), and nothing can
    be ticked meanwhile."""
    library.offering()
    with album_writes.using(library.client.app.state.scan_runner.jobs.writes):
        assert auto_apply.claim_artists([auto_apply.nfo_queue_key(CAROL)])
        try:
            page = library.inbox()
        finally:
            auto_apply.release_artist_claim()
    carol = page.select_one(f"#artist-nfo-{CAROL}")
    assert carol.select_one(".update-card__place").get_text(strip=True) == "Queued"
    boxes = page.select("#artist-nfo-group .update-pick")
    assert len(boxes) == 2 and all(box.has_attr("disabled") for box in boxes)
    tools = page.select_one("#artist-nfo-group .inbox-fold__tools")
    assert tools.select_one('[role="status"]').get_text(strip=True) == "Creating…"
    assert tools.select_one(".update-group__apply") is None


def test_a_pass_already_running_refuses_the_selection(library, monkeypatch):
    monkeypatch.setattr(main.auto_apply, "claim_artists", Mock(return_value=False))
    library.offering()
    response = library.create(library.cards()["Carol"])
    assert status(response)["verb"] == "Not created"
    assert not library.nfo().exists()


# --- Leave it ------------------------------------------------------------------


def checkbox(library, key=CAROL):
    page = BeautifulSoup(library.client.get(f"/artist/{key}").text, "html.parser")
    return page.select_one('input[name="leave"]')


def test_leave_it_takes_the_card_away_and_the_page_takes_it_back(library):
    library.offering()
    before = library.badge()
    response = library.leave()
    assert status(response)["verb"] == "Left without an NFO"
    assert "Carol" not in library.cards()
    assert library.badge() == before - 1
    assert checkbox(library).has_attr("checked")
    # The filter says where one can be created, not which are waiting.
    creatable = library.client.get("/artists", params={"nfo": "creatable"})
    assert "Carol" in [a.name for a in creatable.context["artists_view"]["rows"]]
    # And it never lapses, with the group off and on again.
    library.offering(False)
    library.offering()
    assert "Carol" not in library.cards()
    taken = library.leave(on=False)
    assert status(taken)["verb"] == "Taken back"
    assert "Carol" in library.cards()
    assert not checkbox(library).has_attr("checked")


def test_leaving_twice_keeps_one_and_taking_back_twice_says_so(library):
    library.offering()
    assert status(library.leave())["level"] == "info"
    second = library.leave()
    assert status(second)["level"] == "warning"
    assert said("Left without an NFO") == [
        (CAROL, "Left without an NFO"),
        (CAROL, "Left without an NFO — this artist already was"),
    ]
    library.leave(on=False)
    assert status(library.leave(on=False))["verb"] == "Not left"


def test_the_page_offers_leave_it_only_where_the_inbox_would_list_them(library):
    """Or where they've been left, since that's where it's taken back."""
    assert checkbox(library) is None
    library.offering()
    assert checkbox(library) is not None
    assert checkbox(library, BOB) is None
    library.leave()
    library.offering(False)
    assert checkbox(library).has_attr("checked")


def test_creating_from_the_inbox_takes_back_leave_it(library, monkeypatch):
    """Through the page that takes it back, with the box ticked."""
    monkeypatch.setattr(main, "_start_filling_in", Mock(return_value=None))
    library.offering()
    pick = library.cards()["Carol"]
    library.leave()
    library.create(pick)
    assert library.nfo().exists()
    assert asyncio.run(library.client.app.state.scan_runner.jobs.store.artists_left()) == {}


def test_page_create_takes_back_leave_it(library, monkeypatch):
    """So an Undo of it puts the card back, as for any artist without one."""
    library.offering()
    library.leave()
    library.client.post(f"/artist/{CAROL}/create-nfo")
    assert library.nfo().exists()
    assert asyncio.run(library.client.app.state.scan_runner.jobs.store.artists_left()) == {}


def test_leave_it_for_an_artist_not_in_the_library_is_not_found(library):
    assert library.leave("99999999-9999-4999-8999-999999999999").status_code == 404


# --- When which have been left can't be read -------------------------------------


def test_an_unreadable_leave_it_lists_none_and_says_so(library, monkeypatch):
    library.offering()
    before = library.badge()

    async def broken():
        raise activity_store.StoreUnavailableError("could not read")

    store = library.client.app.state.scan_runner.jobs.store
    monkeypatch.setattr(store, "artists_left", broken)
    inbox = library.inbox()
    assert inbox.select("#inbox-artist-nfos .nfo-card") == []
    notice = inbox.select_one("#inbox-artist-nfos-unavailable")
    # Under the section's own heading, which folds it as any section's does
    # (#1221), with no count to give.
    fold = notice.find_parent("details")
    assert fold["id"] == "group-ARTIST-NFOS" and fold.has_attr("open")
    assert fold.summary.h2.get_text(strip=True) == "Artists without an NFO"
    assert library.badge() == before - 2
    # And the page offers neither, rather than guess.
    assert checkbox(library) is None


def test_a_leave_it_that_cannot_be_saved_says_so(library, monkeypatch):
    library.offering()

    async def broken(_mbid):
        raise activity_store.StoreUnavailableError("could not change Leave without an NFO")

    monkeypatch.setattr(library.client.app.state.scan_runner.jobs.store, "leave_artist", broken)
    response = library.leave()
    assert response.status_code == 503
    assert status(response)["verb"] == "Leave without an NFO not changed"
    assert "Carol" in library.cards()


# --- Settings ------------------------------------------------------------------


def settings_form(**more):
    return {
        "download_format": "flac",
        "max_downloads_per_sync": "5",
        "user_agent": "Harmonist/1.x ( harmonist@girtby.net )",
        "gardener_level": "off",
        "folder_cover": "never",
        "standardize_artist_names": "variations",
        "log_level": "info",
        **more,
    }


def test_settings_turns_the_group_on_and_off(library):
    client = library.client
    cfg_dir = client.app.state.cfg.paths.config_dir
    client.post("/settings", data=settings_form(artists_inbox="1", inbox_without_nfo="true"))
    assert client.app.state.cfg.artists.inbox_without_nfo
    assert "inbox_without_nfo = true" in (cfg_dir / "harmonist.toml").read_text()
    page = BeautifulSoup(client.get("/settings").text, "html.parser")
    assert page.select_one('input[name="inbox_without_nfo"]').has_attr("checked")
    # A form without the section keeps it.
    client.post("/settings", data=settings_form())
    assert client.app.state.cfg.artists.inbox_without_nfo
    client.post("/settings", data=settings_form(artists_inbox="1"))
    assert not client.app.state.cfg.artists.inbox_without_nfo


@pytest.mark.parametrize(("value", "on"), [("true", True), ("1", True), ("false", False)])
def test_the_environment_sets_it(monkeypatch, value, on):
    monkeypatch.setenv("HARMONIST_ARTISTS_INBOX_WITHOUT_NFO", value)
    data = config._apply_env_overrides({})
    assert ArtistsConfig.model_validate(data["artists"]).inbox_without_nfo is on


def test_the_environment_refuses_a_typo(monkeypatch):
    """Rather than read as off, as a mistyped `true` would."""
    monkeypatch.setenv("HARMONIST_ARTISTS_INBOX_WITHOUT_NFO", "yes please")
    data = config._apply_env_overrides({})
    with pytest.raises(ValueError):
        ArtistsConfig.model_validate(data["artists"])


# --- The table -----------------------------------------------------------------


def test_migrates_a_v18_database_in_place(tmp_path):
    """The 18 -> 19 upgrade: everything already there stays, and nobody has
    been left without an NFO yet."""
    db = tmp_path / "v18.db"
    conn = sqlite3.connect(db, isolation_level=None)
    for statements in activity_store._MIGRATIONS[:18]:
        for sql in statements:
            conn.execute(sql)
    conn.execute(
        "INSERT INTO artist_ignores (mbid, answer_version, ignored_at) "
        "VALUES (?, 'v1', '2026-12-01T00:00:00+00:00')",
        (CAROL,),
    )
    conn.execute("PRAGMA user_version = 18")
    conn.close()
    try:
        activity_store.init(db)
        assert set(activity_store.ignored_artist_updates()) == {CAROL}
        with sqlite3.connect(db) as conn:
            assert conn.execute("SELECT COUNT(*) FROM artists_left").fetchone() == (0,)
            applied = conn.execute("SELECT applied FROM schema_version").fetchone()
            # Still usable by the releases before it: it only adds a table.
            usable = conn.execute("PRAGMA user_version").fetchone()
        assert applied == (activity_store.SCHEMA_VERSION,)
        assert usable == (activity_store.OLDEST_USABLE,)
        assert activity_store.take_back_left(CAROL) is False
    finally:
        activity_store.init_memory()
