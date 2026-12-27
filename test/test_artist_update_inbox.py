"""Identified artists' updates in the Inbox (#1078): a group per level, held by
the albums' review threshold, applied as a selection through the check the
artist page's Apply makes, and ignored until MusicBrainz changes the artist."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import Mock

import httpx
import pytest
from bs4 import BeautifulSoup

from harmonist import activity_store, album_writes, artist_nfo, artist_updates, auto_apply
from harmonist.activity_store import CachedArtist, Source
from harmonist.config import GardenerConfig
from harmonist.formats.owned import Significance
from harmonist.web import artist_work
from test.helpers import finished_message
from test.test_artist_biography_updates import (
    HTML,
    SAINT,
    SAINT_HTML,
    filled_by_refresh,
    linked,
    read_behind_the_page,
    written,
)
from test.test_artist_identify import CAROL, CAROL_MB, history, identify
from test.test_artist_update_check import _forget_what_was_asked
from test.test_artist_update_page import AGREES, DAVE, apply, carol
from test.test_artist_web import artist_client

__all__ = ["_forget_what_was_asked", "artist_client", "carol", "identify", "linked"]

#: Carol renamed on MusicBrainz: an Identity update.
CAROLINE = {**CAROL_MB, "name": "Caroline"}
#: Carol's sort name corrected: an Enrichment update.
RESORTED = {**CAROL_MB, "sort-name": "Carol, A"}
#: Carol merged into Dave, and nothing else changed: no level.
MERGED = {**CAROL_MB, "id": DAVE}


@pytest.fixture(autouse=True)
def _no_reconcile(artist_client, monkeypatch):
    """The library's unconfirmed album carries a release ID, which would start
    a reconcile on drawing the Inbox, and a reconcile in flight draws its
    progress in place of the update groups."""
    client, _cfg, _network = artist_client
    monkeypatch.setattr(client.app.state.reconcile_runner, "start", Mock(return_value=False))


def route(client, review_from) -> None:
    """Set the Inbox threshold on the running app, as a Settings save does."""
    state = client.app.state
    state.cfg = state.cfg.model_copy(update={"gardener": GardenerConfig(review_from=review_from)})


def inbox(client) -> BeautifulSoup:
    return BeautifulSoup(client.get("/tasks").text, "html.parser")


def cards(client) -> list[tuple[str, str]]:
    """Each artist update card in the Inbox, as (its group's id, its id)."""
    found = []
    for card in inbox(client).select("#inbox-artist-updates .update-card"):
        group = card.find_parent("form")
        assert group is not None
        found.append((str(group["id"]), str(card["id"])))
    return found


def card_of(client, file_key):
    return inbox(client).select_one(f"#artist-update-{file_key}")


def token_of(client, file_key) -> str:
    return client.get(f"/artist/{CAROL}").context["nfo_updates"][file_key].token


def inbox_count(client) -> int:
    """The navigation's Inbox badge."""
    return client.get("/status").json()["counts"]["inbox"]


def need_attention(client) -> int:
    """The Inbox's own "N need attention" line."""
    return int(inbox(client).select_one("p.text-muted > span.font-bold").get_text())


def status(response) -> dict:
    return json.loads(response.headers["HX-Trigger"])["harmonist-status"]


def apply_selected(client, *picks: str):
    """Post a selection of artist update cards, and wait for the pass it
    starts, with the artist runtime on this test's loop, as the app's lifespan
    would own it."""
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
                response = await browser.post("/artist-updates/apply", data={"artist": list(picks)})
            await client.app.state.scan_runner.jobs.wait_idle()
            return response
        finally:
            del client.app.state.artist_work
            await work.close()

    return asyncio.run(run())


def not_applied() -> list[tuple[str | None, str]]:
    """The selection's refusals Activity recorded: artist, message."""
    return [
        (e.artist_id, e.message)
        for e in activity_store.recent(source=Source.ACTIVITY)
        if e.message.startswith("Artist update not applied")
    ]


def ignore(client, *, on: bool = True):
    return client.post(f"/artist/{CAROL}/ignore-update", data={"ignore": "true"} if on else {})


def ignore_box(client):
    page = BeautifulSoup(client.get(f"/artist/{CAROL}").text, "html.parser")
    return page.select_one(f'input[hx-post="/artist/{CAROL}/ignore-update"]')


# --- Where an update waits ----------------------------------------------------


def test_an_update_the_threshold_takes_waits_in_its_level_s_group(carol):
    """Structure alone waits by default, which no artist update reaches."""
    client, path, file_key, _lookup = carol
    activity_store.store_artist(CAROL, CAROLINE)
    assert cards(client) == []

    route(client, Significance.IDENTITY)

    assert cards(client) == [("artist-update-group-identity", f"artist-update-{file_key}")]
    card = card_of(client, file_key)
    box = card.select_one("input.update-pick")
    assert (box["name"], box["value"], box["data-pick"]) == (
        "artist",
        f"{file_key}:{token_of(client, file_key)}",
        f"artist:{file_key}",
    )
    assert card.select_one(f'a[href="/artist/{CAROL}"]').get_text(strip=True) == "Carol"
    rows = card.select_one(".update-card__lead .tag-changes")
    assert [dt.get_text(strip=True) for dt in rows.select("dt")] == ["Name"]
    assert rows.select_one(".tag-changes__before").get_text(strip=True) == "Carol"
    assert rows.select_one(".tag-changes__after").get_text(strip=True) == "Caroline"
    assert path.read_text() == AGREES


def test_an_update_below_the_threshold_isn_t_in_the_inbox(carol):
    client, _path, file_key, _lookup = carol
    activity_store.store_artist(CAROL, RESORTED)
    route(client, Significance.IDENTITY)
    assert cards(client) == []
    route(client, Significance.ENRICHMENT)
    assert cards(client) == [("artist-update-group-enrichment", f"artist-update-{file_key}")]


def test_the_inbox_counts_each_artist_update(carol):
    client, _path, _file_key, _lookup = carol
    activity_store.store_artist(CAROL, CAROLINE)
    before = inbox_count(client), need_attention(client)
    route(client, Significance.IDENTITY)
    assert (inbox_count(client), need_attention(client)) == (before[0] + 1, before[1] + 1)


def test_an_artist_two_files_claim_waits_on_its_conflict_not_in_the_inbox(carol):
    """Neither file supplies the artist, and its page shows no update to
    review or ignore, so neither file's update has a card."""
    client, path, file_key, _lookup = carol
    activity_store.store_artist(CAROL, CAROLINE)
    route(client, Significance.IDENTITY)
    twin = path.parent.parent / "Carol again" / "artist.nfo"
    twin.parent.mkdir()
    twin.write_text(AGREES)
    assert cards(client) == []
    twin.unlink()
    assert cards(client) == [("artist-update-group-identity", f"artist-update-{file_key}")]


def test_an_unreadable_store_says_so_rather_than_listing_nothing(carol, monkeypatch):
    """No cards would read as no updates: a claim nobody checked."""
    client, _path, _file_key, _lookup = carol
    activity_store.store_artist(CAROL, CAROLINE)
    route(client, Significance.IDENTITY)

    async def unreadable(self, _mbids, *, held):
        raise activity_store.StoreUnavailableError("could not read the stored artists")

    monkeypatch.setattr("harmonist.artist_store.ArtistStore.cached_artists", unreadable)

    soup = inbox(client)
    assert soup.select_one("#inbox-artist-updates") is None
    notice = soup.select_one("#inbox-artist-updates-unavailable")
    assert notice is not None and "can't be listed" in notice.get_text()
    # Under the section's own heading, which folds it as any section's does
    # (#1221), with no count to give.
    fold = notice.find_parent("details")
    assert fold is not None
    assert fold["id"] == "group-ARTIST-UPDATES" and fold.has_attr("open")
    assert fold.summary.h2.get_text(strip=True) == "Artist updates"


def merged_beside_dave(path) -> None:
    """Carol merged into Dave, who has an NFO: written, the two would claim
    one artist, so it isn't written without asking (#1382)."""
    activity_store.store_artist(CAROL, MERGED)
    dave = path.parent.parent / "Dave" / "artist.nfo"
    dave.parent.mkdir()
    dave.write_text(AGREES.replace(CAROL, DAVE))


def test_a_merge_only_update_waits_whatever_the_threshold(carol):
    """One kept from being written, that is. It has no level for a threshold
    to place, and nothing else would bring it to anyone."""
    client, path, file_key, _lookup = carol
    route(client, "none")
    activity_store.store_artist(CAROL, MERGED)
    assert cards(client) == []  # about to be written

    merged_beside_dave(path)
    assert cards(client) == [("artist-update-group-merged", f"artist-update-{file_key}")]


# --- Showing a biography --------------------------------------------------------


#: Another article for the item MusicBrainz now links, long enough to run past
#: a card's three lead lines.
LONG_SAINT = replace(
    SAINT, text="Carol is a saint.\nShe is remembered for a single miracle in Pawnee in 1999."
)
#: Its text as shown, a paragraph to a line with a blank line between.
LONG_SAINT_SHOWN = artist_nfo.biography_text(artist_nfo.biography_html(LONG_SAINT.text))


def test_a_replacement_biography_is_readable_on_its_card(linked):
    """The lead shows the first lines of each side, as History will; the whole
    text the write puts there is on the card, behind its button, since ticking
    the card agrees to it."""
    client, path, file_key, _lookup, found = linked
    filled_by_refresh(linked)
    found.return_value = LONG_SAINT
    read_behind_the_page(client)
    route(client, Significance.ENRICHMENT)

    card = card_of(client, file_key)

    lead = card.select_one(".update-card__lead")
    assert [side.get_text(" ", strip=True) for side in lead.select(".line-clamp-3")] == [
        artist_nfo.biography_text(HTML),
        f"→ {LONG_SAINT_SHOWN}",
    ]
    whole = card.select_one(".update-card__all")
    after = whole.select_one(".tag-changes__after")
    assert after.get_text(strip=True) == LONG_SAINT_SHOWN
    assert after.find_parent(class_="line-clamp-3") is None
    assert after.find_parent(class_="artist-update__whole") is not None
    assert whole.select_one(f'a[href="{SAINT.url}"]') is not None
    more = card.select_one(".update-card__more")
    assert more["aria-controls"] == whole["id"]
    assert more.get_text(" ", strip=True).startswith("Show the whole biography")
    assert written(HTML) in path.read_text()


# --- Applying a selection -------------------------------------------------------


def test_a_selection_writes_each_card_s_update_with_history_and_undo(carol):
    """From the stored answer, asking MusicBrainz nothing, as drawing the card
    asked nothing."""
    client, path, file_key, lookup = carol
    activity_store.store_artist(CAROL, CAROLINE)
    route(client, Significance.IDENTITY)

    response = apply_selected(client, f"{file_key}:{token_of(client, file_key)}")

    assert lookup.call_count == 0

    assert (status(response)["verb"], status(response)["details"]) == (
        "Applying updates",
        "1 artist selected",
    )
    assert "<name>Caroline</name>" in path.read_text()
    assert finished_message() == "Applying updates — 1 artist updated"
    _page, events, writes = history(client, CAROL)
    entry = next(e for e in events if e.message.startswith("Updated"))
    assert [(c.field, c.before, c.after) for c in writes[entry.id].changes] == [
        ("name", "Carol", "Caroline")
    ]
    assert writes[entry.id].undoable
    assert cards(client) == []


def test_applying_the_same_selection_again_writes_and_records_nothing(carol):
    """The second pass finds nothing left to write: no write, no History line,
    and no refusal in Activity."""
    client, path, file_key, _lookup = carol
    activity_store.store_artist(CAROL, CAROLINE)
    route(client, Significance.IDENTITY)
    pick = f"{file_key}:{token_of(client, file_key)}"
    apply_selected(client, pick)
    text, recorded = path.read_bytes(), activity_store.artist_history(CAROL)

    apply_selected(client, pick)

    assert path.read_bytes() == text
    assert activity_store.artist_history(CAROL) == recorded
    assert not_applied() == []
    assert finished_message() == "Applying updates — Nothing to apply: already up to date"


def test_a_replacement_biography_is_applied_from_the_inbox(linked):
    """A person applying it, as the artist page's Apply is."""
    client, path, file_key, _lookup, _found = linked
    filled_by_refresh(linked)
    read_behind_the_page(client)
    route(client, Significance.ENRICHMENT)
    # A biography this short shows whole in the lead, so there's nothing more
    # for a button to show.
    assert card_of(client, file_key).select_one(".update-card__more") is None

    apply_selected(client, f"{file_key}:{token_of(client, file_key)}")

    assert written(SAINT_HTML) in path.read_text()


def test_an_update_that_moved_since_it_was_selected_is_left_alone_and_said_so(carol):
    """The card is a review of the update it showed: once MusicBrainz moves,
    nothing is written, the reason goes to Activity, and the card stays."""
    client, path, file_key, _lookup = carol
    activity_store.store_artist(CAROL, CAROLINE)
    route(client, Significance.IDENTITY)
    token = token_of(client, file_key)
    activity_store.store_artist(CAROL, {**CAROL_MB, "name": "Carolyn"})

    apply_selected(client, f"{file_key}:{token}")

    assert path.read_text() == AGREES
    assert not_applied() == [
        (CAROL, "Artist update not applied: MusicBrainz or the file changed after it was selected")
    ]
    assert finished_message() == "Applying updates — 0 artists updated, 1 couldn't be: see Activity"
    assert cards(client) == [("artist-update-group-identity", f"artist-update-{file_key}")]


def test_a_selection_waits_for_no_pass_already_applying(carol):
    """One pass at a time, shared with the albums': a selection made while
    another runs is refused with a reason rather than queued."""
    client, path, file_key, _lookup = carol
    activity_store.store_artist(CAROL, CAROLINE)
    owner = client.app.state.scan_runner.jobs.writes
    owner.pass_lock.acquire()
    try:
        response = apply_selected(client, f"{file_key}:{token_of(client, file_key)}")
    finally:
        owner.pass_lock.release()
    assert (status(response)["verb"], status(response)["details"]) == (
        "Not applied",
        "Updates are already being applied",
    )
    assert path.read_text() == AGREES


def test_a_claimed_card_shows_it_is_waiting_its_turn(carol):
    """The pass is claimed before the response, so the Inbox it redraws shows
    the card queued, and no other selection can be made meanwhile."""
    client, _path, file_key, _lookup = carol
    activity_store.store_artist(CAROL, CAROLINE)
    route(client, Significance.IDENTITY)
    with album_writes.using(client.app.state.scan_runner.jobs.writes):
        assert auto_apply.claim_artists([file_key])
        try:
            card = card_of(client, file_key)
            assert "update-card--queued" in card["class"]
            assert card.select_one(".update-card__place").get_text(strip=True) == "Queued"
            assert card.select_one("input.update-pick").has_attr("disabled")
            group = card.find_parent("form")
            assert group is not None
            tools = group.select_one(".inbox-fold__tools")
            assert tools is not None and "Applying…" in tools.get_text()
            assert not auto_apply.claim_artists([file_key])
        finally:
            auto_apply.release_artist_claim()
    assert "update-card--queued" not in card_of(client, file_key)["class"]


def test_nothing_selected_applies_nothing(carol):
    client, _path, _file_key, _lookup = carol
    response = client.post("/artist-updates/apply", data={})
    assert status(response)["verb"] == "Nothing applied"


# --- Ignoring an update ------------------------------------------------------


def test_ignoring_takes_an_update_out_of_the_inbox_and_the_artists_filter(carol):
    """The page keeps the update, and the Artists page its badge, since the
    difference is still real."""
    client, path, file_key, _lookup = carol
    activity_store.store_artist(CAROL, CAROLINE)
    route(client, Significance.IDENTITY)
    before = inbox_count(client)
    assert not ignore_box(client).has_attr("checked")

    response = ignore(client)

    assert status(response)["verb"] == "Ignored"
    assert cards(client) == []
    assert inbox_count(client) == before - 1
    listed = client.get("/artists?updates=any").context["artists_view"]
    assert listed["rows"] == []
    assert listed["update_levels"] == {CAROL: Significance.IDENTITY}
    assert client.get(f"/artist/{CAROL}").context["nfo_updates"][file_key] is not None
    assert ignore_box(client).has_attr("checked")
    assert path.read_text() == AGREES


def test_an_ignore_lapses_when_musicbrainz_changes_the_artist(carol):
    client, _path, file_key, _lookup = carol
    activity_store.store_artist(CAROL, CAROLINE)
    route(client, Significance.IDENTITY)
    ignore(client)
    activity_store.store_artist(CAROL, {**CAROL_MB, "name": "Carolyn"})
    assert cards(client) == [("artist-update-group-identity", f"artist-update-{file_key}")]


def test_unticking_lists_the_update_again(carol):
    client, _path, file_key, _lookup = carol
    activity_store.store_artist(CAROL, CAROLINE)
    route(client, Significance.IDENTITY)
    ignore(client)
    response = ignore(client, on=False)
    assert status(response)["verb"] == "Listing updates again"
    assert cards(client) == [("artist-update-group-identity", f"artist-update-{file_key}")]


def test_applying_an_update_ends_its_ignore(carol):
    """There's nothing left to wait for, and a bookmark left behind would mute
    the next difference while MusicBrainz stood still."""
    client, path, file_key, _lookup = carol
    activity_store.store_artist(CAROL, CAROLINE)
    route(client, Significance.IDENTITY)
    ignore(client)
    apply(client, file_key, token_of(client, file_key))
    assert "<name>Caroline</name>" in path.read_text()

    # Another program puts the old name back; MusicBrainz hasn't moved.
    path.write_text(AGREES)

    assert cards(client) == [("artist-update-group-identity", f"artist-update-{file_key}")]


def test_a_merge_only_update_can_be_ignored_and_taken_back(carol):
    """It has no level, but it's written without asking, so someone who
    doesn't want it needs a way to say so (#1382)."""
    client, path, file_key, _lookup = carol
    merged_beside_dave(path)
    route(client, "none")
    waiting = [("artist-update-group-merged", f"artist-update-{file_key}")]
    assert cards(client) == waiting

    assert status(ignore(client))["verb"] == "Ignored"

    assert cards(client) == []
    box = ignore_box(client)
    assert box is not None and box.has_attr("checked")
    ignore(client, on=False)
    assert cards(client) == waiting


def test_an_ignore_is_bookmarked_against_musicbrainz_s_answer_alone():
    """Not the biography lookup kept beside it: ↻ asks Wikipedia again and
    keeps the article's newest revision, which isn't MusicBrainz changing."""
    now = datetime.now(UTC)
    found = {"status": "found", "item": "Q1", "text": "Carol.", "revision": "1"}
    revised = {**found, "revision": "2"}
    version = artist_updates.answer_version
    assert version(CachedArtist(CAROL_MB, now, found)) == version(
        CachedArtist(CAROL_MB, now, revised)
    )
    assert version(CachedArtist(CAROL_MB, now, found)) != version(
        CachedArtist(CAROLINE, now, found)
    )


@pytest.mark.parametrize("ignored", [False, True])
def test_the_artist_page_offers_ignore_beside_its_update(carol, ignored):
    client, _path, _file_key, _lookup = carol
    activity_store.store_artist(CAROL, CAROLINE)
    if ignored:
        ignore(client)
    box = ignore_box(client)
    assert box is not None and box.has_attr("checked") is ignored
    page = BeautifulSoup(client.get(f"/artist/{CAROL}").text, "html.parser")
    assert page.select_one(f'a[href="https://musicbrainz.org/artist/{CAROL}/edit"]') is not None
