"""Identified artists' updates by their own Apply, Inbox and Log choices
(#1382): what's written without asking, what waits for a person and why, what
Activity says is found, and the Settings grid that chooses."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from bs4 import BeautifulSoup
from pydantic import ValidationError

from harmonist import activity, activity_store, config, gardener, nfo_history, nfo_writer
from harmonist.activity_store import Level, Source
from harmonist.artist_updates import News
from harmonist.config import GardenerConfig
from harmonist.formats.owned import Significance as S
from harmonist.job_store import JobStore
from harmonist.web import main
from test.helpers import finished_message
from test.test_artist_biography_updates import (
    ENRICHMENT_NEWS,
    HTML,
    filled_by_refresh,
    linked,
    read_behind_the_page,
    written,
)
from test.test_artist_identify import CAROL, CAROL_MB, history, identify, identify_as
from test.test_artist_inbox_create import Library, _restarted, said, settings_form
from test.test_artist_update_check import _forget_what_was_asked, announced
from test.test_artist_update_inbox import cards, ignore, ignore_box, inbox_count, token_of
from test.test_artist_update_page import AGREES, DAVE, apply, carol
from test.test_artist_web import artist_client
from test.test_nfo_routing import tick

__all__ = [
    "_forget_what_was_asked",
    "_restarted",
    "artist_client",
    "carol",
    "identify",
    "linked",
]


@pytest.fixture(autouse=True)
def _history(monkeypatch):
    """The tests' History is in memory, which is also what Harmonist falls back
    on when it can't open its own, and writes nothing by."""
    monkeypatch.setattr(activity_store, "persistent", lambda: True)


@pytest.fixture(autouse=True)
def _no_reconcile(artist_client, monkeypatch):
    client, _cfg, _network = artist_client
    monkeypatch.setattr(client.app.state.reconcile_runner, "start", Mock(return_value=False))


@dataclass
class Artist:
    """Carol, whose NFO says what MusicBrainz said when it was read."""

    library: Library
    path: Path
    file_key: str
    lookup: Mock

    @property
    def client(self):
        return self.library.client

    def route(self, **chosen: str) -> None:
        """Settings, changed as a save changes them."""
        state = self.client.app.state
        routing = GardenerConfig.model_validate(chosen)
        state.cfg = state.cfg.model_copy(update={"gardener": routing})

    def now(self, **fields: str) -> None:
        """MusicBrainz's stored answer about Carol, as a read keeps it: under
        the ID it was asked about and the one it carries."""
        answer = {**CAROL_MB, **fields}
        for key in {CAROL, fields.get("id", CAROL)}:
            activity_store.store_artist(key, answer)

    def tick(self) -> None:
        """The timer's pass."""
        tick(self.library)

    def nfo(self) -> str:
        return self.path.read_text()

    def groups(self) -> list[str]:
        """The Inbox groups listing her, by level."""
        return [group.removeprefix("artist-update-group-") for group, _card in cards(self.client)]

    def why(self) -> str | None:
        """What her Inbox card says about not being applied."""
        page = BeautifulSoup(self.client.get("/tasks").text, "html.parser")
        line = page.select_one(f"#artist-update-{self.file_key} p.text-warning")
        prefix = "Not applied automatically: "
        if line is None:
            return None
        text = " ".join(line.get_text(" ", strip=True).split())
        assert text.startswith(prefix)
        return text.removeprefix(prefix)

    def ignored(self) -> bool:
        """Whether her page's Ignore box is ticked."""
        box = ignore_box(self.client)
        assert box is not None
        return box.has_attr("checked")

    def undo(self, key: str = CAROL) -> httpx.Response:
        """Undo the newest write in History."""
        _page, events, writes = history(self.client, key)
        entry = next(e for e in events if e.id in writes and writes[e.id].undoable)
        response = self.client.post(
            f"/artist/{key}/undo", data={"event_id": writes[entry.id].event_id}
        )
        assert response.status_code == 200
        return response


@pytest.fixture
def artist(carol, artist_client) -> Artist:
    client, path, file_key, lookup = carol
    _client, cfg, _network = artist_client
    return Artist(Library(client, cfg), path, file_key, lookup)


def applied() -> list[tuple[str | None, str]]:
    return said("Updated automatically")


# --- The settings ------------------------------------------------------------


@pytest.mark.parametrize(
    ("chosen", "review", "log"),
    [
        ({}, S.STRUCTURE, S.COSMETIC),
        ({"review_from": "enrichment", "activity_from": "identity"}, S.ENRICHMENT, S.IDENTITY),
        (
            {
                "review_from": "enrichment",
                "artist_review_from": "none",
                "artist_activity_from": "none",
            },
            "none",
            "none",
        ),
    ],
)
def test_the_inbox_and_log_follow_the_tag_choices_until_artists_have_their_own(chosen, review, log):
    routing = GardenerConfig.model_validate(chosen)
    assert (routing.review_artists_from, routing.record_artists_from) == (review, log)


def test_nothing_is_applied_to_artists_because_it_is_for_tags():
    assert GardenerConfig(apply_up_to=S.IDENTITY).artist_apply_up_to == "none"


@pytest.mark.parametrize(
    "field", ["artist_review_from", "artist_apply_up_to", "artist_activity_from"]
)
def test_a_level_no_artist_update_reaches_is_refused_with_the_levels_named(monkeypatch, field):
    with pytest.raises(ValidationError, match="cosmetic, enrichment, identity or none"):
        GardenerConfig.model_validate({field: "structure"})
    monkeypatch.setenv(f"HARMONIST_GARDENER_{field.upper()}", "identity")
    assert getattr(config.load().gardener, field) == S.IDENTITY


# --- Written without asking --------------------------------------------------


def test_an_update_the_level_takes_is_written_with_history_and_undo(artist):
    """From the stored answer, asking MusicBrainz nothing. It isn't in the
    Inbox meanwhile, since it's about to be written."""
    artist.route(artist_apply_up_to="identity", artist_review_from="cosmetic")
    artist.now(name="Caroline")
    assert artist.groups() == []

    artist.tick()

    assert "<name>Caroline</name>" in artist.nfo()
    assert artist.lookup.call_count == 0
    assert applied() == [(CAROL, "Updated automatically — Carol/artist.nfo")]
    assert finished_message() == "Applying updates — 1 artist updated"
    _page, events, writes = history(artist.client, CAROL)
    entry = next(e for e in events if e.message.startswith("Updated automatically"))
    assert [(c.field, c.before, c.after) for c in writes[entry.id].changes] == [
        ("name", "Carol", "Caroline")
    ]
    assert writes[entry.id].undoable

    text, recorded = artist.nfo(), activity_store.artist_history(CAROL)
    artist.tick()
    assert (artist.nfo(), activity_store.artist_history(CAROL)) == (text, recorded)


def test_an_update_beyond_the_level_waits_as_its_own_column_says(artist):
    artist.route(artist_apply_up_to="enrichment", artist_review_from="identity")
    artist.now(name="Caroline")
    artist.tick()
    assert artist.nfo() == AGREES
    assert artist.groups() == ["identity"]
    assert artist.why() is None
    artist.route(artist_apply_up_to="enrichment", artist_review_from="none")
    assert artist.groups() == []


def test_the_tag_choices_neither_apply_nor_keep_back_an_artist_update(artist):
    artist.route(apply_up_to="identity", review_from="cosmetic")
    artist.now(name="Caroline")
    artist.tick()
    assert artist.nfo() == AGREES
    assert artist.groups() == ["identity"]


def test_turning_it_off_stops_a_pass_part_way(artist, monkeypatch):
    """Hundreds may be waiting, so the choice is read again for each."""
    other = artist.path.parent.parent / "Dave" / "artist.nfo"
    other.parent.mkdir()
    other.write_text(AGREES.replace(CAROL, DAVE))
    activity_store.store_artist(DAVE, {**CAROL_MB, "id": DAVE, "name": "David"})
    artist.now(name="Caroline")
    artist.route(artist_apply_up_to="identity")
    write = nfo_history.write

    def then_off(*args, **kwargs):
        artist.route()
        return write(*args, **kwargs)

    monkeypatch.setattr(nfo_history, "write", then_off)
    artist.tick()
    assert "<name>Caroline</name>" in artist.nfo()
    assert "<name>David</name>" not in other.read_text()
    assert finished_message() == "Applying updates — 1 artist updated"


def test_nothing_is_written_on_a_history_that_cannot_be_kept(artist, monkeypatch):
    """Its stand-in starts empty, so it would say nothing had been ignored, and
    keep nothing to undo with."""
    artist.route(artist_apply_up_to="identity")
    artist.now(name="Caroline")
    monkeypatch.setattr(activity_store, "persistent", lambda: False)
    artist.tick()
    assert artist.nfo() == AGREES
    (failure,) = [
        e for e in activity_store.recent(source=Source.ACTIVITY) if e.level is Level.ERROR
    ]
    assert failure.message.startswith("Artist updates not applied")


# --- Merges ------------------------------------------------------------------


def test_a_merge_is_written_whatever_is_chosen(artist):
    """It has already happened, so there's nothing to ask about, and it never
    waits in the Inbox."""
    artist.route(artist_review_from="cosmetic")
    artist.now(id=DAVE)
    assert artist.groups() == []

    artist.tick()

    assert artist.nfo() == AGREES.replace(CAROL, DAVE)
    assert applied() == [
        (
            DAVE,
            "Updated automatically — Carol/artist.nfo; merged on MusicBrainz into Carol",
        )
    ]
    assert artist.groups() == []


def test_a_merge_leaves_what_nobody_agreed_to_for_its_own_level(artist):
    artist.route(artist_review_from="identity")
    artist.now(id=DAVE, name="Dave")

    artist.tick()

    # The ID alone; the name still waits, under the artist she became.
    assert artist.nfo() == AGREES.replace(CAROL, DAVE)
    assert artist.groups() == ["identity"]
    page = artist.client.get(f"/artist/{DAVE}")
    assert [c.field for c in page.context["nfo_updates"][artist.file_key].changes] == ["name"]


def test_a_merge_is_written_with_the_rest_where_the_level_takes_it(artist):
    artist.route(artist_apply_up_to="identity")
    artist.now(id=DAVE, name="Dave")
    artist.tick()
    assert artist.nfo() == AGREES.replace(CAROL, DAVE).replace("<name>Carol", "<name>Dave")
    assert len(applied()) == 1


def test_a_merge_into_an_artist_with_an_nfo_waits(artist):
    """Written, the two files would claim one artist, and neither would be
    used until someone settled which."""
    other = artist.path.parent.parent / "Dave" / "artist.nfo"
    other.parent.mkdir()
    other.write_text(AGREES.replace(CAROL, DAVE).replace("<name>Carol", "<name>Dave"))
    artist.now(id=DAVE, name="Dave")
    artist.tick()
    assert artist.nfo() == AGREES
    assert artist.groups() == ["identity"]
    assert artist.why() == "Dave already has an NFO"


# --- Kept for a person -------------------------------------------------------


def test_a_replacement_biography_waits_whatever_is_applied(linked, artist):
    filled_by_refresh(linked)
    read_behind_the_page(artist.client)
    artist.route(artist_apply_up_to="identity", artist_review_from="none")
    artist.tick()
    assert written(HTML) in artist.nfo()
    assert applied() == []
    assert artist.groups() == ["enrichment"]
    assert artist.why() == "it would replace the biography Harmonist wrote"


@pytest.mark.parametrize("merged", [False, True])
def test_an_ignored_update_is_left_alone(artist, merged):
    artist.now(name="Caroline", **({"id": DAVE} if merged else {}))
    ignore(artist.client)
    artist.route(artist_apply_up_to="identity", artist_review_from="cosmetic")
    artist.tick()
    assert artist.nfo() == AGREES
    assert artist.groups() == []
    # Until MusicBrainz changes the artist.
    artist.now(name="Carolyn", **({"id": DAVE} if merged else {}))
    artist.tick()
    assert "<name>Carolyn</name>" in artist.nfo()


# --- Undone ------------------------------------------------------------------


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"name": "Caroline"}, id="fields"),
        pytest.param({"id": DAVE}, id="merge"),
        pytest.param({"id": DAVE, "name": "Dave"}, id="merge-and-fields"),
    ],
)
def test_undoing_an_update_ignores_it_until_musicbrainz_changes(artist, fields):
    """Whoever undid it has seen it, so it's neither written again nor listed."""
    artist.route(artist_apply_up_to="identity", artist_review_from="cosmetic")
    artist.now(**fields)
    artist.tick()
    assert artist.nfo() != AGREES

    undone = artist.undo(fields.get("id", CAROL))

    assert artist.nfo() == AGREES
    assert "ignored until MusicBrainz changes" in undone.headers["HX-Trigger"]
    assert "ignored until MusicBrainz changes" in said("NFO fields put back")[0][1]
    artist.tick()
    assert artist.nfo() == AGREES
    assert artist.groups() == []
    # The page keeps the update, with its box ticked.
    assert artist.ignored()
    assert token_of(artist.client, artist.file_key)

    artist.now(**{**fields, "name": "Carolyn"})
    artist.tick()
    assert "<name>Carolyn</name>" in artist.nfo()


def test_undoing_an_update_applied_by_hand_ignores_it_too(artist):
    artist.route(artist_review_from="cosmetic")
    artist.now(name="Caroline")
    apply(artist.client, artist.file_key, token_of(artist.client, artist.file_key))
    artist.undo()
    assert artist.groups() == []
    # Unticking its box lists it again.
    ignore(artist.client, on=False)
    assert artist.groups() == ["identity"]


def test_undoing_that_undo_ends_the_ignore(artist):
    """As applying the update does: a bookmark left behind would hide the next
    difference while MusicBrainz stood still."""
    artist.route(artist_review_from="cosmetic")
    artist.now(name="Caroline")
    apply(artist.client, artist.file_key, token_of(artist.client, artist.file_key))
    artist.undo()
    artist.undo()
    assert "<name>Caroline</name>" in artist.nfo()
    # Another program puts the old name back.
    artist.path.write_text(AGREES)
    assert artist.groups() == ["identity"]


def test_undoing_a_replacement_biography_ignores_it(linked, artist):
    """Harmonist's own text is back, which the update would replace again."""
    filled_by_refresh(linked)
    read_behind_the_page(artist.client)
    artist.route(artist_review_from="cosmetic")
    apply(artist.client, artist.file_key, token_of(artist.client, artist.file_key))
    assert written(HTML) not in artist.nfo()
    artist.undo()
    assert written(HTML) in artist.nfo()
    assert artist.groups() == []


def test_undoing_an_older_change_leaves_a_different_update_waiting(artist):
    artist.route(artist_review_from="cosmetic")
    artist.now(name="Caroline")
    apply(artist.client, artist.file_key, token_of(artist.client, artist.file_key))
    # MusicBrainz takes the name back and corrects another field.
    artist.now(**{"sort-name": "Carol"})
    undone = artist.undo()
    assert artist.nfo() == AGREES
    assert "ignored" not in undone.headers["HX-Trigger"]
    assert artist.groups() == ["enrichment"]


def test_undoing_an_identification_ignores_nothing(artist):
    """It goes back to another artist, whose update nobody has said no to."""
    artist.route(artist_review_from="cosmetic")
    artist.now(name="Caroline")
    artist.lookup.side_effect = lambda _mbid: {**CAROL_MB, "id": DAVE, "name": "Dave"}
    identify_as(artist.client, CAROL, artist.file_key, DAVE)
    assert "<name>Dave</name>" in artist.nfo()
    artist.undo(DAVE)
    assert artist.nfo() == AGREES
    assert artist.groups() == ["identity"]


def test_an_undo_stands_when_the_ignore_cannot_be_saved(artist, monkeypatch):
    """And says so, since the update may be written again."""
    artist.route(artist_review_from="cosmetic")
    artist.now(name="Caroline")
    apply(artist.client, artist.file_key, token_of(artist.client, artist.file_key))
    failing = AsyncMock(side_effect=activity_store.StoreUnavailableError("disk full"))
    monkeypatch.setattr(JobStore, "ignore_artist_update", failing)
    artist.undo()
    assert artist.nfo() == AGREES
    entry = next(e for e in activity.recent(20) if e.message.startswith("NFO fields put back"))
    assert entry.message.endswith("couldn't ignore the update, so it may be written again")
    assert entry.level is Level.WARNING
    assert artist.groups() == ["identity"]


# --- Held --------------------------------------------------------------------


def test_one_that_cannot_be_written_waits_with_the_reason(artist, monkeypatch):
    artist.route(artist_apply_up_to="identity", artist_review_from="none")
    artist.now(name="Caroline")
    write = Mock(side_effect=nfo_writer.NfoWriteError("the folder is read-only"))
    monkeypatch.setattr(nfo_history, "write", write)

    artist.tick()
    artist.tick()

    # Tried and said once, not every ten minutes.
    assert write.call_count == 1
    assert said("Artist update not applied") == [
        (CAROL, "Artist update not applied: the folder is read-only")
    ]
    assert finished_message() == "Applying updates — 0 artists updated, 1 held for review"
    assert artist.groups() == ["identity"]
    assert artist.why() == "the folder is read-only"
    # Tried again once there's something else to write.
    artist.now(name="Carolyn")
    assert artist.groups() == []
    artist.tick()
    assert write.call_count == 2


def test_one_that_cannot_be_written_is_not_tried_again_as_its_merge(artist, monkeypatch):
    """It's the file that can't be written, so its ID alone can't be either,
    and trying the two by turns would say so at every pass."""
    artist.route(artist_apply_up_to="identity")
    artist.now(id=DAVE, name="Dave")
    write = Mock(side_effect=nfo_writer.NfoWriteError("the folder is read-only"))
    monkeypatch.setattr(nfo_history, "write", write)
    for _ in range(3):
        artist.tick()
    assert write.call_count == 1
    assert len(said("Artist update not applied")) == 1
    assert artist.why() == "the folder is read-only"


def test_one_that_fails_unexpectedly_does_not_end_every_pass(artist, monkeypatch):
    """It ends the one it happened in, and is held for the next, which gets to
    the artists after it."""
    other = artist.path.parent.parent / "Dave" / "artist.nfo"
    other.parent.mkdir()
    other.write_text(AGREES.replace(CAROL, DAVE).replace("<name>Carol", "<name>Dave"))
    activity_store.store_artist(DAVE, {**CAROL_MB, "id": DAVE, "name": "David"})
    artist.now(name="Caroline")
    artist.route(artist_apply_up_to="identity")
    write = nfo_history.write

    def fails_for_carol(path, **kwargs):
        if path == artist.path:
            raise RuntimeError("a fault of ours")
        return write(path, **kwargs)

    monkeypatch.setattr(nfo_history, "write", fails_for_carol)
    artist.tick()
    assert "<name>David</name>" not in other.read_text()
    artist.tick()
    assert "<name>David</name>" in other.read_text()
    assert artist.why() == "it couldn't be written"


def test_a_file_that_changes_under_the_pass_is_judged_by_the_next(artist, monkeypatch):
    """Neither written nor held: someone has just been at it."""
    artist.route(artist_apply_up_to="identity")
    artist.now(name="Caroline")
    write = nfo_history.write

    def changed_first(path, **kwargs):
        path.write_text(AGREES.replace("Kept", "Changed"))
        return write(path, **kwargs)

    monkeypatch.setattr(nfo_history, "write", changed_first)
    artist.tick()
    assert "Caroline" not in artist.nfo()
    assert said("Artist update not applied") == []

    monkeypatch.setattr(nfo_history, "write", write)
    artist.library.client.app.state.scan_runner.refresh_nfo(artist.path)
    artist.tick()
    assert artist.nfo() == AGREES.replace("Kept", "Changed").replace(
        "<name>Carol", "<name>Caroline"
    )


def test_the_inbox_count_leaves_out_what_is_about_to_be_applied(artist):
    artist.route(artist_review_from="cosmetic")
    empty = inbox_count(artist.client)
    artist.now(name="Caroline")
    assert inbox_count(artist.client) == empty + 1
    artist.route(artist_review_from="cosmetic", artist_apply_up_to="identity")
    assert inbox_count(artist.client) == empty


# --- Activity ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("chosen", "recorded"),
    [
        ({}, True),
        ({"activity_from": "identity"}, False),
        ({"activity_from": "identity", "artist_activity_from": "enrichment"}, True),
        ({"artist_activity_from": "identity"}, False),
        # Its write says so itself.
        ({"artist_apply_up_to": "enrichment"}, False),
        ({"apply_up_to": "enrichment"}, True),
    ],
)
def test_the_log_takes_artists_by_their_own_level(chosen, recorded):
    gardener.configure_routing(lambda: GardenerConfig.model_validate(chosen))
    gardener.record_artist_update(News(CAROL, "Carol", S.ENRICHMENT))
    assert announced() == ([ENRICHMENT_NEWS] if recorded else [])


def test_a_replacement_biography_is_logged_whatever_is_applied(linked, artist):
    """Nothing is about to write it, so nothing else would say it's there."""
    filled_by_refresh(linked)
    earlier = len(announced())
    artist.route(artist_apply_up_to="identity")
    read_behind_the_page(artist.client)
    assert announced()[earlier:] == [ENRICHMENT_NEWS]


# --- Settings ----------------------------------------------------------------


def rows(client) -> dict[str, tuple[str, list[str]]]:
    """Each level's count and ticked columns, in the grid's order."""
    page = BeautifulSoup(client.get("/settings").text, "html.parser")
    return {
        str(row["data-artist-level"]): (
            row.select_one(".update-routing__count").get_text(strip=True),
            [str(box["name"]).rsplit("_", 1)[1] for box in row.select("input[checked]")],
        )
        for row in page.select("[data-artist-level]")
    }


def save(artist: Artist, **ticked: list[str]):
    """Settings saved with the grid's columns ticked."""
    columns = {f"gardener_artist_{column}": levels for column, levels in ticked.items()}
    data = settings_form(gardener_artist_routing="1", **columns)
    response = artist.library.running(lambda browser: browser.post("/settings", data=data))
    assert response.status_code == 200
    return response


def saved(artist: Artist) -> dict[str, str]:
    """The artist choices in the config file."""
    directory = artist.client.app.state.cfg.paths.config_dir
    chosen = tomllib.loads((directory / "harmonist.toml").read_text())["gardener"]
    return {name: value for name, value in chosen.items() if name.startswith("artist_")}


def test_the_grid_starts_as_the_tag_choices_have_it_and_counts_artists(artist):
    artist.route(review_from="identity", activity_from="enrichment", apply_up_to="cosmetic")
    artist.now(name="Caroline")
    assert rows(artist.client) == {
        "identity": ("1 artist", ["review", "log"]),
        "enrichment": ("0 artists", ["log"]),
        "cosmetic": ("0 artists", []),
    }
    ignore(artist.client)
    assert rows(artist.client)["identity"][0] == "0 artists"


def test_the_counts_are_blank_where_the_answers_cannot_be_read(artist, monkeypatch):
    broken = AsyncMock(side_effect=activity_store.StoreUnavailableError("could not read"))
    monkeypatch.setattr("harmonist.artist_store.ArtistStore.cached_artists", broken)
    assert [count for count, _ticks in rows(artist.client).values()] == ["", "", ""]


def test_saving_keeps_each_column_and_applies_at_once(artist):
    artist.now(**{"sort-name": "Carol, A"})
    save(
        artist,
        apply=["cosmetic", "enrichment"],
        review=["identity"],
        log=["identity", "enrichment"],
    )
    assert saved(artist) == {
        "artist_review_from": "identity",
        "artist_apply_up_to": "enrichment",
        "artist_activity_from": "enrichment",
    }
    assert "<sortname>Carol, A</sortname>" in artist.nfo()
    assert rows(artist.client) == {
        "identity": ("0 artists", ["review", "log"]),
        "enrichment": ("0 artists", ["apply", "log"]),
        "cosmetic": ("0 artists", ["apply"]),
    }


def test_unticking_every_level_no_longer_follows_the_tag_choices(artist):
    artist.route(review_from="cosmetic")
    save(artist)
    assert saved(artist) == {
        "artist_review_from": "none",
        "artist_apply_up_to": "none",
        "artist_activity_from": "none",
    }
    assert artist.client.app.state.cfg.gardener.review_artists_from == "none"


def test_a_form_without_the_grid_leaves_artists_following_the_tag_choices(artist, monkeypatch):
    monkeypatch.setattr(main, "_auto_apply_if_idle", Mock(return_value=None))
    form = settings_form(gardener_routing="1", gardener_review=["structure", "identity"])
    assert artist.client.post("/settings", data=form).status_code == 200
    assert saved(artist) == {"artist_apply_up_to": "none"}
    assert artist.client.app.state.cfg.gardener.review_artists_from == S.IDENTITY


def test_a_level_the_grid_does_not_offer_refuses_the_save(artist):
    response = save(artist, apply=["structure"])
    assert "Couldn't save" in response.text
    assert artist.client.app.state.cfg.gardener.artist_apply_up_to == "none"
