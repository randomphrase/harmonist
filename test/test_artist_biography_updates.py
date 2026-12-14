"""Biographies in the artist update check (#1074): looked up by the artist
read where a file has none or holds Harmonist's from a Wikidata item
MusicBrainz no longer links, kept beside the stored answer, offered as an
update, and written by Apply without asking Wikipedia again."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from html import escape
from unittest.mock import ANY, AsyncMock

import pytest
from bs4 import BeautifulSoup, Tag

from harmonist import activity_store, artist_nfo, nfo_history, wikimedia
from harmonist.activity_store import Source
from harmonist.artist_updates import News
from harmonist.formats.owned import Significance
from harmonist.nfo_history import Credit
from test.test_artist_identify import (
    BIOGRAPHY,
    CAROL,
    CAROL_MB,
    WIKIDATA,
    history,
    identify,
    mb_lookup_agent,
)
from test.test_artist_update_check import (
    ALICE_MB,
    WEEK_AGO,
    _forget_what_was_asked,
    announced,
    answering,
    check_pass,
)
from test.test_artist_update_page import (
    AGREES,
    apply,
    carol,
    check,
    finding,
    info_rows,
    stale,
)
from test.test_artist_web import ALICE, artist_client

__all__ = ["_forget_what_was_asked", "artist_client", "carol", "identify"]

LINKED = {**CAROL_MB, "url-relation-list": [dict(WIKIDATA)]}
RELINKED = {
    **CAROL_MB,
    "url-relation-list": [{**WIKIDATA, "target": "https://www.wikidata.org/wiki/Q456"}],
}
SAINT = wikimedia.Biography(
    text="Carol is a saint.",
    language="en",
    url="https://en.wikipedia.org/wiki/Saint_Carol",
    revision="7",
)
HTML = artist_nfo.biography_html(BIOGRAPHY.text)
SAINT_HTML = artist_nfo.biography_html(SAINT.text)
ENRICHMENT_NEWS = (CAROL, "Carol", "Update available from MusicBrainz (enrichment)")


@pytest.fixture
def linked(carol, monkeypatch):
    """Carol's identified NFO, which has no biography, Carol linked to a
    Wikidata item on MusicBrainz, and Wikipedia's article for it. Alice's NFO
    is identified too, and read just now."""
    client, path, file_key, lookup = carol
    activity_store.store_artist(CAROL, LINKED)
    activity_store.store_artist(ALICE, ALICE_MB)
    answering(lookup, {CAROL: LINKED, ALICE: ALICE_MB})
    found = AsyncMock(return_value=BIOGRAPHY)
    monkeypatch.setattr(wikimedia, "biography", found)
    return client, path, file_key, lookup, found


def asked(lookup) -> int:
    """How many times MusicBrainz was asked about Carol."""
    return [c.args for c in lookup.call_args_list].count((CAROL,))


def written(html: str) -> str:
    """A biography as the file holds it once written."""
    return f"<biography>{escape(html, quote=False)}</biography>"


def read_behind_the_page(client) -> None:
    """The read a page drawn from a stale answer sends behind itself."""
    stale(CAROL)
    client.get(check(client.get(f"/artist/{CAROL}"))["hx-get"])


def updates(client):
    return client.get(f"/artist/{CAROL}").context["nfo_updates"]


# --- Looked up by the read ---------------------------------------------------


def test_the_check_looks_up_a_biography_a_file_lacks_and_announces_it(linked):
    """Wikipedia is asked behind the one MusicBrainz request, through the item
    MusicBrainz links, and what it found is kept. Nothing is written."""
    client, path, _file_key, lookup, found = linked
    stale(CAROL, by=WEEK_AGO)

    result = check_pass(client)

    assert asked(lookup) == 1
    found.assert_awaited_once_with(
        "Q123", languages=["en"], user_agent=mb_lookup_agent(client), client=ANY
    )
    assert result.artist_news == (News(CAROL, "Carol", Significance.ENRICHMENT),)
    assert announced() == [ENRICHMENT_NEWS]
    assert path.read_text() == AGREES
    stored = activity_store.cached_artist(CAROL)
    assert stored is not None and stored.biography is not None
    assert stored.biography["text"] == BIOGRAPHY.text


def test_what_a_lookup_answered_isn_t_asked_again(linked):
    """Once per item and languages, not once per pass: the text found stays
    the update until it's applied."""
    client, _path, _file_key, lookup, found = linked
    stale(CAROL, by=WEEK_AGO)
    check_pass(client)
    check_pass(client, recheck_after=timedelta(0), limit=2)
    read_behind_the_page(client)
    assert (asked(lookup), found.await_count) == (3, 1)
    assert announced() == [ENRICHMENT_NEWS]


def test_no_article_is_an_answer_too(linked):
    client, _path, _file_key, lookup, found = linked
    found.return_value = None
    stale(CAROL, by=WEEK_AGO)
    check_pass(client)
    check_pass(client, recheck_after=timedelta(0), limit=2)
    assert (asked(lookup), found.await_count) == (2, 1)
    assert updates(client) == {}
    assert announced() == []


def test_a_failed_lookup_fails_nothing_else_and_is_asked_again(linked):
    """MusicBrainz's answer stands, the failure stays out of Activity and the
    check's count, and the next read asks again."""
    client, _path, _file_key, _lookup, found = linked
    found.side_effect = wikimedia.WikimediaError("503")
    stale(CAROL, by=WEEK_AGO)

    result = check_pass(client)

    assert (result.artists_asked, result.failed) == (1, 0)
    stored = activity_store.cached_artist(CAROL)
    assert stored is not None and stored.biography is not None
    assert stored.biography["status"] == "failed"
    assert activity_store.recent(source=Source.ACTIVITY) == []

    found.side_effect = None
    check_pass(client, recheck_after=timedelta(0), limit=2)
    assert found.await_count == 2
    assert announced() == [ENRICHMENT_NEWS]


def test_a_visit_s_read_looks_it_up_and_the_page_offers_it(linked):
    """A visit's read moves the artist to the back of the check's queue, so it
    looks up as the check would."""
    client, path, file_key, lookup, found = linked

    read_behind_the_page(client)

    assert (asked(lookup), found.await_count) == (1, 1)
    assert announced() == [ENRICHMENT_NEWS]
    page = client.get(f"/artist/{CAROL}")
    update = page.context["nfo_updates"][file_key]
    assert [(c.field, c.before, c.after) for c in update.changes] == [("biography", None, HTML)]
    assert finding(page) is not None
    # One Biography row, which says what it would become in place of why the
    # file has none (#1185).
    assert [value for label, value in info_rows(page) if label == "Biography"] == [
        "→ From Wikipedia ↗"
    ]
    row = biography(page)
    absent = row.select_one("dd .tag-absent")
    assert absent is not None and absent["aria-label"] == "Not in the NFO"
    assert row.select_one(f'dd .tag-fields__mb a[href="{BIOGRAPHY.url}"]') is not None
    (text,) = row.select(".artist-bio__text")
    assert text.get_text() == artist_nfo.biography_text(HTML)
    assert "tag-fields__mb" in text.get_attribute_list("class")
    listed = client.get("/artists?updates=any").context["artists_view"]
    assert listed["update_levels"] == {CAROL: Significance.ENRICHMENT}
    assert path.read_text() == AGREES


def biography(page) -> Tag:
    """Artist info's Biography row, and the text under it."""
    row = BeautifulSoup(page.text, "html.parser").select_one("#artist-info #artist-biography")
    assert row is not None
    return row


@pytest.mark.parametrize("paragraphs", [1, 8])
def test_a_long_new_biography_shows_its_first_lines_until_show_all(linked, paragraphs):
    """As the file's own does (#1025, #1185). The hexagon says whose text it is
    without relying on colour, so it's on the row, where cutting the text short
    can't take it away."""
    client, _path, _file_key, _lookup, found = linked
    text = "\n".join(["Carol are a band from Pawnee."] * paragraphs)
    found.return_value = replace(BIOGRAPHY, text=text)

    read_behind_the_page(client)

    row = biography(client.get(f"/artist/{CAROL}"))
    toggle = row.select_one(".artist-bio > details.artist-bio__more:not([open])")
    assert (toggle is not None) is (paragraphs > 1)
    (mark,) = row.select(".mb-mark")
    assert mark.find_parent("dd") is not None
    assert mark.find_parent(class_="artist-bio__text") is None


def test_apply_writes_the_kept_text_asking_wikipedia_nothing(linked):
    """And records the item it was found through, which a later read judges a
    replacement by."""
    client, path, file_key, lookup, found = linked
    read_behind_the_page(client)
    token = updates(client)[file_key].token

    response = apply(client, file_key, token)

    assert response.headers["HX-Redirect"] == f"/artist/{CAROL}"
    assert (asked(lookup), found.await_count) == (1, 1)
    assert written(HTML) in path.read_text()
    page, events, writes = history(client, CAROL)
    write = writes[next(e.id for e in events if e.message.startswith("Updated"))]
    (change,) = write.changes
    assert (change.field, change.after) == ("biography", HTML)
    assert change.credit == Credit(BIOGRAPHY.url, BIOGRAPHY.revision, "Q123")
    assert page.context["biography_credit"] == change.credit
    assert page.context["nfo_updates"] == {}

    # Applied again, the same update writes and records nothing.
    text, recorded = path.read_bytes(), activity_store.artist_history(CAROL)
    apply(client, file_key, token)
    assert path.read_bytes() == text
    assert activity_store.artist_history(CAROL) == recorded


# --- Replaced when MusicBrainz links another item ----------------------------


def filled_by_refresh(linked) -> None:
    """↻ fills Carol's biography in from Q123, then MusicBrainz links Q456,
    whose article is another."""
    client, path, file_key, lookup, found = linked
    client.post(f"/artist/{CAROL}/refresh", data={"file": file_key})
    assert written(HTML) in path.read_text()
    # ↻ asked Wikipedia once, in its read, and filled in what that found.
    assert found.await_count == 1
    answering(lookup, {CAROL: RELINKED, ALICE: ALICE_MB})
    found.return_value = SAINT


def test_harmonist_s_biography_is_replaced_once_musicbrainz_links_another_item(linked):
    client, path, file_key, _lookup, found = linked
    filled_by_refresh(linked)

    read_behind_the_page(client)

    found.assert_awaited_with(
        "Q456", languages=["en"], user_agent=mb_lookup_agent(client), client=ANY
    )
    assert announced()[-1] == ENRICHMENT_NEWS
    page = client.get(f"/artist/{CAROL}")
    update = page.context["nfo_updates"][file_key]
    (change,) = update.changes
    assert (change.before, change.after, change.replacement) == (HTML, SAINT_HTML, True)
    # Each text's credit leads to its own article, on the one row (#1185).
    assert finding(page) is not None
    row = biography(page)
    assert [a["href"] for a in row.select("dd a")] == [BIOGRAPHY.url, SAINT.url]
    mark = row.select_one("dd .tag-fields__mb .mb-mark")
    assert mark is not None and "now links" in mark["aria-label"]
    # The text it replaces stands over the new one, and ends in the turn down
    # to it (#1124), beside the text rather than cut short with it.
    old, new = row.select(".artist-bio__text")
    assert old.get_text() == artist_nfo.biography_text(HTML)
    assert new.get_text() == SAINT.text
    turn = old.find_next_sibling()
    assert turn is not None and turn["aria-label"] == "becomes"
    # Nothing is written until a person applies it.
    assert written(HTML) in path.read_text()

    apply(client, file_key, update.token)

    assert written(SAINT_HTML) in path.read_text()
    page, events, writes = history(client, CAROL)
    write = writes[next(e.id for e in events if e.message.startswith("Updated"))]
    assert [c.credit for c in write.changes] == [Credit(SAINT.url, SAINT.revision, "Q456")]
    assert updates(client) == {}
    # History shows the first lines of each side, the old over the new: drawn
    # inline and clamped as one, the new text would be cut off after the old.
    soup = BeautifulSoup(page.text, "html.parser")
    newest = next(dt for dt in soup.select(".tag-changes dt") if dt.get_text() == "Biography")
    sides = newest.find_next_sibling("dd").select(".line-clamp-3")
    assert [side.get_text(" ", strip=True) for side in sides] == [
        artist_nfo.biography_text(HTML),
        f"→ {SAINT.text}",
    ]


def test_refresh_looks_a_replacement_up_but_leaves_it_for_apply(linked):
    """↻ fills in only what's missing; a replacement waits for a person."""
    client, path, file_key, _lookup, found = linked
    filled_by_refresh(linked)

    client.post(f"/artist/{CAROL}/refresh", data={"file": file_key})

    assert found.await_count == 2
    assert written(HTML) in path.read_text()
    (change,) = updates(client)[file_key].changes
    assert (change.after, change.replacement) == (SAINT_HTML, True)


@pytest.mark.parametrize(
    "credit",
    [
        pytest.param(Credit(BIOGRAPHY.url, BIOGRAPHY.revision), id="written-before-1074"),
        pytest.param(None, id="someone-else-s"),
    ],
)
def test_a_biography_harmonist_can_t_tell_is_its_own_from_another_item_stays(linked, credit):
    """One written before the item was recorded has nothing to compare, and
    one from Kodi, Jellyfin or the user is never replaced, so neither is
    looked up for."""
    client, path, _file_key, lookup, found = linked
    if credit is None:
        path.write_text(AGREES.replace("<formed>", f"{written(HTML)}<formed>"))
    else:
        nfo_history.write(
            path,
            root=client.app.state.cfg.paths.music_dir,
            expected=path.read_bytes(),
            wanted={"biography": HTML},
            credits={"biography": credit},
        )
    answering(lookup, {CAROL: RELINKED, ALICE: ALICE_MB})

    read_behind_the_page(client)

    assert asked(lookup) == 1
    found.assert_not_awaited()
    assert updates(client) == {}
    assert written(HTML) in path.read_text()
