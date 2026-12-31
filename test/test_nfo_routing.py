"""Artists without an NFO through Apply, Inbox and Log (#1381): the Settings
grid, creating NFOs without asking and the artists that's held back from, and
announcing the ones a scan is the first to find."""

from __future__ import annotations

import shutil
import tomllib
from unittest.mock import AsyncMock, Mock

import pytest
from bs4 import BeautifulSoup

from harmonist import (
    activity_store,
    artist_nfo,
    artists,
    auto_apply,
    gardener,
    nfo_history,
    nfo_writer,
    sidecar,
)
from harmonist.activity_store import Level, Source
from harmonist.models import Sidecar
from harmonist.web import main
from test.helpers import before_the_nfos_are_read_again, refresh_changed
from test.test_artist_create_nfo import album, release
from test.test_artist_inbox_create import (
    CAROL,
    DAVE,
    Library,
    _restarted,
    checkbox,
    library,
    said,
    settings_form,
)
from test.test_artist_web import BOB, artist_client

__all__ = ["_restarted", "artist_client", "library"]

ERIN = "99999999-9999-4999-8999-999999999999"
REMOVED = "Not created automatically: the one Harmonist created was removed"


@pytest.fixture(autouse=True)
def _history(monkeypatch):
    """The tests' History is in memory, which is also what Harmonist falls back
    on when it can't open its own, and creates nothing by."""
    monkeypatch.setattr(activity_store, "persistent", lambda: True)


@pytest.fixture
def creating(library) -> Library:
    """Settings saying to create NFOs without asking, and nothing else."""
    library.settings(create_nfos=True)
    return library


def tick(library: Library) -> str | None:
    """The timer's pass, and the filling in that follows it."""
    state = library.client.app.state

    async def run(_browser):
        return main._auto_apply_if_idle(
            library.client.app, state.sync_runner, state.reconcile_runner, state.scan_runner
        )

    return library.running(run)


def held(library: Library) -> dict[str, str]:
    """Each card in the group that says why it's there, by artist name."""
    return {
        card.select_one("a").get_text(strip=True): line.get_text(" ", strip=True)
        for card in library.inbox().select("#inbox-artist-nfos .nfo-card")
        if (line := card.select_one(".nfo-card__held"))
    }


def undo(library: Library, key: str = CAROL) -> None:
    page = library.client.get(f"/artist/{key}")
    (write,) = [w for w in page.context["history_writes"].values() if w.undoable]
    response = library.client.post(f"/artist/{key}/undo", data={"event_id": write.event_id})
    assert response.status_code == 200
    assert not library.nfo().exists()


# --- Settings ------------------------------------------------------------------


def row(library: Library):
    page = BeautifulSoup(library.client.get("/settings").text, "html.parser")
    (found,) = page.select("[data-nfo]")
    return found


def ticked(library: Library) -> list[str]:
    return [box["name"] for box in row(library).select("input[checked]")]


def save(library: Library, *columns: str):
    data = settings_form(
        artist_nfo_routing="1", **{f"artist_nfo_{column}": "new" for column in columns}
    )
    response = library.running(lambda browser: browser.post("/settings", data=data))
    assert response.status_code == 200 and "Couldn't save" not in response.text
    return response


def test_the_grid_starts_with_nothing_ticked_and_counts_the_artists(library):
    """Those the Inbox would list: neither Bob, with no folder, nor Alice, who
    has an NFO, nor anyone left without one."""
    found = row(library)
    assert found["data-count"] == "2"
    assert found.select_one(".update-routing__count").get_text(strip=True) == "2 artists"
    assert ticked(library) == []
    library.leave()
    assert row(library).select_one(".update-routing__count").get_text(strip=True) == "1 artist"


def test_the_count_is_blank_where_who_was_left_cannot_be_read(library, monkeypatch):
    broken = AsyncMock(side_effect=activity_store.StoreUnavailableError("could not read"))
    monkeypatch.setattr(library.client.app.state.scan_runner.jobs.store, "artists_left", broken)
    assert row(library).select_one(".update-routing__count").get_text(strip=True) == ""


def test_the_checkbox_saved_before_the_grid_is_its_inbox_tick(library):
    library.offering()
    assert ticked(library) == ["artist_nfo_review"]


@pytest.mark.parametrize(
    ("columns", "saved"),
    [
        (["review"], {"inbox_without_nfo"}),
        (["apply", "log"], {"create_nfos", "log_without_nfo"}),
        ([], set()),
    ],
)
def test_each_column_saves(library, monkeypatch, columns, saved):
    monkeypatch.setattr(main, "_auto_apply_if_idle", Mock(return_value=None))
    library.settings(inbox_without_nfo=True, log_without_nfo=True)
    save(library, *columns)
    chosen = library.client.app.state.cfg
    written = tomllib.loads((chosen.paths.config_dir / "harmonist.toml").read_text())["artists"]
    routes = ("inbox_without_nfo", "create_nfos", "log_without_nfo")
    assert {name for name in routes if getattr(chosen.artists, name)} == saved
    assert {name: written[name] for name in routes} == {name: name in saved for name in routes}
    assert ticked(library) == [f"artist_nfo_{column}" for column in columns]


def test_a_form_without_the_grid_keeps_what_was_saved(library):
    library.offering()
    library.client.post("/settings", data=settings_form())
    assert library.client.app.state.cfg.artists.inbox_without_nfo


@pytest.mark.parametrize("value", [["new", "new"], ["enrichment"]])
def test_an_unknown_option_refuses_the_save(library, value):
    form = settings_form(artist_nfo_routing="1", artist_nfo_apply=value)
    assert "Couldn't save" in library.client.post("/settings", data=form).text
    assert not library.client.app.state.cfg.artists.create_nfos


# --- Apply ---------------------------------------------------------------------


def test_saving_apply_creates_each_nfo_and_fills_it_in(library):
    """With background checks off, as the form has them: those spend a budget
    on looking for updates, and the setting has asked for these."""
    save(library, "apply")
    assert library.client.app.state.cfg.gardener.level == "off"
    assert said("Created NFO") == [
        (CAROL, "Created NFO — Carol/artist.nfo"),
        (DAVE, "Created NFO — Dave/artist.nfo"),
    ]
    assert sorted(library.asked) == [CAROL, DAVE]
    assert artist_nfo.read(library.nfo()).sort_name == "Carol, The"
    # Bob's album is loose in the library, so there's nowhere for his.
    assert len(list(library.root.rglob("artist.nfo"))) == 3


def test_the_timer_creates_one_for_an_artist_who_arrives_later(creating, monkeypatch):
    monkeypatch.setattr(main, "_start_filling_in", Mock(return_value=None))
    tick(creating)
    album(creating.root, "Erin/Third", 3, ["Erin"], [ERIN])
    assert tick(creating) is None
    assert [artist for artist, _ in said("Created NFO")] == [CAROL, DAVE, ERIN]
    # Name and ID only, for the background check to fill in.
    assert nfo_history.bare(artist_nfo.read(creating.nfo("Erin")))


def test_without_apply_the_timer_creates_none(library):
    library.offering()
    tick(library)
    assert said("Created NFO") == []
    library.settings(create_nfos=True)  # and with it, does
    tick(library)
    assert len(said("Created NFO")) == 2


def test_what_is_about_to_be_created_does_not_wait_in_the_inbox(creating):
    creating.offering()
    assert creating.cards() == {}
    creating.settings(create_nfos=False)
    assert set(creating.cards()) == {"Carol", "Dave"}


def test_an_artist_left_without_one_stays_without(creating):
    # The box is on their page while Apply is on, Inbox or not.
    assert checkbox(creating) is not None
    creating.leave()
    tick(creating)
    assert not creating.nfo().exists()
    assert creating.nfo("Dave").exists()
    creating.leave(on=False)
    tick(creating)
    assert creating.nfo().exists()


@pytest.mark.parametrize("change", ["leave", "undo", "setting"])
def test_a_change_of_mind_during_the_pass_is_kept_to(creating, monkeypatch, change):
    """Hundreds can be waiting, so there's time for one."""
    create = main._create_chosen_nfo
    store = creating.client.app.state.scan_runner.jobs.store

    async def then_change(work, app, chosen, **kwargs):
        done = await create(work, app, chosen, **kwargs)
        if change == "leave":
            await store.leave_artist(DAVE)
        elif change == "undo":
            # Created from the artist's page meanwhile, and thought better of.
            token = artists.NfoToCreate(Mock(), creating.nfo("Dave").parent, ()).token
            assert await create(work, app, auto_apply.ChosenNfo(DAVE, "Dave", token)) is True
            creating.nfo("Dave").unlink()
        else:
            creating.settings(create_nfos=False)
        return done

    monkeypatch.setattr(main, "_create_chosen_nfo", then_change)
    tick(creating)
    assert creating.nfo().exists()
    assert not creating.nfo("Dave").exists()
    # A choice, not a failure.
    assert said("NFO not created") == []


# --- What it's held back from ---------------------------------------------------


@pytest.mark.parametrize("how", ["undone", "deleted"])
def test_one_removed_is_not_created_again_but_waits_in_the_inbox(creating, how):
    tick(creating)
    before = creating.badge()
    if how == "undone":
        undo(creating)
    else:
        creating.nfo().unlink()
    tick(creating)
    assert not creating.nfo().exists()
    assert held(creating) == {"Carol": REMOVED}
    assert creating.badge() == before + 1
    creating.create(creating.cards()["Carol"])
    assert creating.nfo().exists()
    assert creating.cards() == {}


def test_one_just_created_is_not_called_removed_before_it_is_listed(creating, monkeypatch):
    """History has it a moment before the list of NFOs does (#1389)."""
    monkeypatch.setattr(main, "_start_filling_in", Mock(return_value=None))
    before = creating.badge()
    before_the_nfos_are_read_again(creating.client, monkeypatch, lambda: tick(creating))
    assert creating.nfo().exists()
    assert creating.cards() == {}
    assert creating.badge() == before
    # The same list, and now it's true.
    creating.nfo().unlink()
    assert held(creating) == {"Carol": REMOVED}
    assert creating.badge() == before + 1


def test_one_harmonist_only_updated_is_created_once_gone(creating):
    """The file was the user's own, so this would be Harmonist's first."""
    creating.nfo().write_text(
        f"<artist><name>Carol</name><musicbrainzartistid>{CAROL}</musicbrainzartistid></artist>"
    )
    nfo_history.write(
        creating.nfo(),
        root=creating.root,
        expected=creating.nfo().read_bytes(),
        wanted={"type": "Person"},
    )
    creating.nfo().unlink()
    tick(creating)
    assert creating.nfo().exists()


def test_leaving_one_that_was_removed_clears_its_card(creating):
    tick(creating)
    undo(creating)
    assert held(creating) == {"Carol": REMOVED}
    creating.leave()
    assert creating.cards() == {}


def test_one_that_cannot_be_written_waits_in_the_inbox_and_is_tried_once(creating, monkeypatch):
    create = nfo_writer.create
    tried = []

    def refuse(path, wanted):
        if path.parent.name == "Carol":
            tried.append(path)
            raise nfo_writer.NfoWriteError(f"Could not create {path}: Permission denied")
        return create(path, wanted)

    monkeypatch.setattr(nfo_writer, "create", refuse)
    tick(creating)
    tick(creating)
    assert len(tried) == 1
    assert creating.nfo("Dave").exists()
    reason = f"Could not create {creating.nfo()}: Permission denied"
    assert said("NFO not created") == [(CAROL, f"NFO not created — {reason}")]
    assert held(creating) == {"Carol": f"Not created automatically: {reason}"}
    # Until where it would go has changed, or Harmonist restarts.
    (creating.root / "New").mkdir()
    shutil.move(creating.root / "Carol", creating.root / "New" / "Carol")
    assert creating.cards() == {}
    tick(creating)
    assert len(tried) == 2
    auto_apply.reset()
    tick(creating)
    assert len(tried) == 3


@pytest.mark.parametrize("read", ["artists_left", "nfos_created"])
def test_nothing_is_created_while_a_decision_cannot_be_read(creating, monkeypatch, read):
    broken = AsyncMock(side_effect=activity_store.StoreUnavailableError("could not read"))
    store = creating.client.app.state.scan_runner.jobs.store
    with monkeypatch.context() as patched:
        patched.setattr(store, read, broken)
        tick(creating)
        assert creating.inbox().select_one("#inbox-artist-nfos-unavailable") is not None
    assert not creating.nfo().exists()
    ((_, message),) = said("Artist NFOs not created")
    assert message.endswith("could not read which artists to leave without one")
    assert activity_store.recent(source=Source.ACTIVITY)[0].level == Level.ERROR
    tick(creating)
    assert creating.nfo().exists()


def test_unreadable_album_ignores_hold_back_only_the_albums(creating, monkeypatch):
    state = creating.client.app.state
    trusted = state.cfg.gardener.model_copy(update={"apply_up_to": "cosmetic"})
    state.cfg = state.cfg.model_copy(update={"gardener": trusted})
    broken = AsyncMock(side_effect=activity_store.StoreUnavailableError("could not read"))
    monkeypatch.setattr(state.scan_runner.jobs.store, "ignored_updates", broken)
    tick(creating)
    assert len(said("Updates not applied")) == 1
    assert creating.nfo().exists()


def test_nothing_is_created_by_a_history_that_starts_empty(creating, monkeypatch):
    with monkeypatch.context() as patched:
        patched.setattr(activity_store, "persistent", lambda: False)
        tick(creating)
    assert not creating.nfo().exists()
    tick(creating)
    assert creating.nfo().exists()


def test_an_nfo_that_appears_meanwhile_is_left_alone_without_a_word(creating, monkeypatch):
    """Nobody chose this artist from a card, so there's nobody to tell."""
    create = main._create_chosen_nfo

    async def beaten(work, app, chosen, **kwargs):
        if chosen.key == CAROL:
            creating.nfo().write_text("<artist><name>Someone's</name></artist>")
        return await create(work, app, chosen, **kwargs)

    monkeypatch.setattr(main, "_create_chosen_nfo", beaten)
    tick(creating)
    assert creating.nfo().read_text() == "<artist><name>Someone's</name></artist>"
    assert creating.nfo("Dave").exists()
    assert said("NFO not created") == []


# --- Create NFO on their page --------------------------------------------------


def nfo_row(library: Library, key: str = CAROL):
    page = BeautifulSoup(library.client.get(f"/artist/{key}").text, "html.parser")
    return page.select_one("#artist-identity").find("dt", string="NFO").find_next_sibling("dd")


def assert_queued(library: Library):
    row = nfo_row(library)
    status = row.select_one('[role="status"]')
    assert status and status.get_text(strip=True) == "Queued for creation"
    assert not row.select("button, #artist-creating-nfo")


def assert_manual_create(library: Library):
    row = nfo_row(library)
    button = row.select_one("#artist-create-nfo")
    assert button["hx-post"] == f"/artist/{CAROL}/create-nfo" and not button.has_attr("disabled")
    assert "Queued for creation" not in row.get_text()


def test_only_automatic_creation_shows_as_queued(creating):
    assert_queued(creating)
    button = nfo_row(creating, BOB).select_one("#artist-create-nfo")
    assert button.has_attr("disabled") and not button.has_attr("hx-post")
    assert button["title"] == "None of this artist's albums is in a folder named “Bob”"
    tick(creating)
    assert creating.nfo().exists()
    page = BeautifulSoup(creating.client.get(f"/artist/{CAROL}").text, "html.parser")
    panel = page.select_one("#artist-identity")
    assert "Carol/artist.nfo" in panel.text and "Queued for creation" not in panel.text


@pytest.mark.parametrize(
    "why",
    ["setting", "left", "undone", "deleted", "unwritable", "artists_left", "nfos_created", "empty"],
)
def test_create_can_be_pressed_where_harmonist_would_not_do_it(creating, monkeypatch, why):
    """Nothing else is coming, so it's the way to have one. Every case is one
    the timer's pass then does leave alone, so the two can't come apart."""
    store = creating.client.app.state.scan_runner.jobs.store
    if why == "setting":
        creating.settings(create_nfos=False)
    elif why == "left":
        creating.leave()
    elif why == "undone":
        tick(creating)
        undo(creating)
    elif why == "deleted":
        tick(creating)
        creating.nfo().unlink()
        creating.client.app.state.scan_runner.refresh_now()
    elif why == "unwritable":
        refused = Mock(side_effect=nfo_writer.NfoWriteError("Permission denied"))
        monkeypatch.setattr(nfo_writer, "create", refused)
        tick(creating)
    elif why == "empty":  # a History that couldn't be opened
        monkeypatch.setattr(activity_store, "persistent", lambda: False)
    else:
        broken = AsyncMock(side_effect=activity_store.StoreUnavailableError("could not read"))
        monkeypatch.setattr(store, why, broken)
    assert_manual_create(creating)
    tick(creating)
    assert not creating.nfo().exists()


def test_turning_an_artist_s_creation_off_gives_create_back(creating):
    creating.leave()
    assert_manual_create(creating)
    creating.leave(on=False)
    assert_queued(creating)


def test_create_still_waits_while_a_new_one_is_not_listed_yet(creating, monkeypatch):
    """History has it a moment before the list of NFOs does (#1389), which
    isn't one that was removed."""
    monkeypatch.setattr(main, "_start_filling_in", Mock(return_value=None))
    before_the_nfos_are_read_again(creating.client, monkeypatch, lambda: tick(creating))
    assert creating.nfo().exists()
    assert_queued(creating)


@pytest.mark.parametrize(
    ("routing", "says"),
    [
        ("inbox", "Don't offer in the Inbox"),
        ("apply", "Don't create automatically"),
        # Harmonist won't create another, so being listed is all there is to stop.
        ("removed", "Don't offer in the Inbox"),
    ],
)
def test_the_box_says_what_ticking_it_stops(library, routing, says):
    library.settings(**{"inbox_without_nfo" if routing == "inbox" else "create_nfos": True})
    if routing == "removed":
        tick(library)
        undo(library)
    for ticked_now in (False, True):
        library.leave(on=ticked_now)
        box = checkbox(library)
        assert box.has_attr("checked") == ticked_now
        assert box.find_parent("label").get_text(strip=True) == says


# --- Log -----------------------------------------------------------------------


@pytest.fixture
def logging(library) -> Library:
    """Settings saying to log artists found without an NFO, once the library
    has been scanned."""
    library.settings(log_without_nfo=True)
    library.client.app.state.scan_runner.refresh_now()
    return library


def scan(library: Library) -> None:
    library.client.app.state.scan_runner.refresh_now()


def test_an_artist_is_announced_when_first_found(logging):
    """Not those the first scan found, which are the baseline."""
    assert said("Found without") == []
    album(logging.root, "Erin/Third", 3, ["Erin"], [ERIN])
    scan(logging)
    scan(logging)
    assert said("Found without") == [(ERIN, "Found without an NFO")]
    # Another album of theirs is no news about their NFO.
    album(logging.root, "Erin/Fourth", 4, ["Erin"], [ERIN])
    scan(logging)
    assert len(said("Found without")) == 1


def test_an_artist_is_announced_when_their_album_joins_the_library(logging):
    """Confirming its match changes the album alone, and is published alone."""
    folder = album(logging.root, "Erin/Third", 3, ["Erin"], [ERIN], confirmed=False)
    scan(logging)
    assert said("Found without") == []
    sidecar.write(folder, Sidecar(mb_release_id=release(3)))
    logging.client.app.state.scan_runner.refresh_album([folder])
    assert said("Found without") == [(ERIN, "Found without an NFO")]


@pytest.mark.parametrize("noticed_by", ["scan", "watcher"])
def test_an_nfo_deleted_by_hand_is_announced_and_an_undone_one_is_not(
    logging, monkeypatch, noticed_by
):
    """The user has just undone that one, and Activity says so already."""
    logging.offering()
    logging.create(*logging.cards().values())
    # As the running app has it, where the scan follows Harmonist's own writes.
    runner = logging.client.app.state.scan_runner
    monkeypatch.setattr(runner, "is_engaged", lambda: True)
    scan(logging)

    def notice(path):
        if noticed_by == "watcher":
            assert refresh_changed(runner, {path})
        scan(logging)

    undo(logging)
    notice(logging.nfo())
    logging.nfo("Dave").unlink()
    notice(logging.nfo("Dave"))
    assert said("Found without") == [(DAVE, "Found without an NFO")]


@pytest.mark.parametrize("why", ["left", "created", "off"])
def test_one_is_not_announced(logging, why):
    if why == "left":
        # Left, then away from the library and back.
        logging.leave()
        shutil.move(logging.root / "Carol", logging.root.parent / "Carol")
        scan(logging)
        shutil.move(logging.root.parent / "Carol", logging.root / "Carol")
    else:
        logging.settings(
            **{"create_nfos": True} if why == "created" else {"log_without_nfo": False}
        )
        album(logging.root, "Erin/Third", 3, ["Erin"], [ERIN])
    scan(logging)
    assert said("Found without") == []


def test_an_nfo_nobody_could_read_does_not_announce_everyone(logging):
    """It may be anyone's, so while it can't be read there's no telling who has
    none. Once it can be, everybody is as they were."""
    unreadable = logging.root / "Elsewhere" / "artist.nfo"
    unreadable.parent.mkdir()
    unreadable.write_text("<artist><name>")
    scan(logging)
    unreadable.write_text("<artist><name>Someone</name></artist>")
    scan(logging)
    assert said("Found without") == []
    album(logging.root, "Erin/Third", 3, ["Erin"], [ERIN])
    scan(logging)
    assert said("Found without") == [(ERIN, "Found without an NFO")]


def test_many_at_once_are_one_entry(logging):
    for i in range(gardener.NAMED_UPDATES_MAX + 1):
        album(
            logging.root,
            f"Artist {i}/Album",
            10 + i,
            [f"Artist {i}"],
            [f"{i:08d}-0000-4000-8000-{i:012d}"],
        )
    scan(logging)
    assert said(f"{gardener.NAMED_UPDATES_MAX + 1} artists") == [
        (None, "6 artists found without an NFO")
    ]
    assert said("Found without") == []
