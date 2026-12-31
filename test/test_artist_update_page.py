"""An identified artist's update from MusicBrainz on its page, with Apply,
and the Artists page's filter for it (#1054)."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta

import httpx
import pytest
from bs4 import BeautifulSoup

from harmonist import activity_store, id_registry, mb_lookup
from harmonist.formats.owned import Significance
from harmonist.web import artist_work, main
from test.test_artist_identify import CAROL, CAROL_MB, history, identify
from test.test_artist_web import ALICE, artist_client

__all__ = ["artist_client", "identify"]

DAVE = "88888888-8888-4888-8888-888888888888"
# What writing CAROL_MB leaves in a file: nothing for an update to change.
AGREES = (
    f"<artist><name>Carol</name><musicbrainzartistid>{CAROL}</musicbrainzartistid>"
    "<sortname>Carol, The</sortname><type>Group</type><formed>1999</formed>"
    "<style>Kept</style></artist>"
)


@pytest.fixture
def carol(identify):
    """Carol's identified NFO, saying what MusicBrainz said when it was read."""
    client, path, _key, lookup = identify
    path.write_text(AGREES)
    activity_store.store_artist(CAROL, CAROL_MB)
    return client, path, id_registry.get_or_mint(path), lookup


@pytest.fixture
def server_log(caplog):
    """What the server log is given. The app's logger doesn't propagate to the
    root logger, where `caplog` listens."""
    logger = logging.getLogger("harmonist")
    logger.addHandler(caplog.handler)
    yield caplog
    logger.removeHandler(caplog.handler)


def finding(page):
    """The update's section: how far it reaches, and Apply (#1185)."""
    return BeautifulSoup(page.text, "html.parser").select_one("#artist-findings .artist-update")


def digest(page):
    """What Artist info says when folded (#1438), and whether that's a finding,
    which opens it."""
    said = BeautifulSoup(page.text, "html.parser").select_one("#artist-info .album-fold__digest")
    return said.get_text(), said.has_attr("data-finding")


def info_rows(page):
    """Artist info's rows in order, as a list: a field listed twice shows."""
    info = BeautifulSoup(page.text, "html.parser").select_one("#artist-info")
    return [
        (dt.get_text(" ", strip=True), dt.find_next_sibling("dd").get_text(" ", strip=True))
        for dt in info.select(".album-identity__fields dt")
    ]


def apply(client, file_key, token):
    return client.post(f"/artist/{CAROL}/update", data={"file": file_key, "token": token})


def check(page):
    """The read behind a page drawn from a stale answer, if it has one."""
    return BeautifulSoup(page.text, "html.parser").select_one("#artist-check")


def stale(mbid, by=timedelta(hours=2)):
    """Move the stored answer's date back, as the clock would."""
    conn = activity_store._ensure()
    (stamp,) = conn.execute(
        "SELECT fetched_at FROM mb_artist_cache WHERE mbid = ?", (mbid,)
    ).fetchone()
    conn.execute(
        "UPDATE mb_artist_cache SET fetched_at = ? WHERE mbid = ?",
        ((datetime.fromisoformat(stamp) - by).isoformat(), mbid),
    )


def test_an_answer_inside_its_ttl_is_drawn_without_reading_it_again(carol):
    client, _path, _file_key, lookup = carol
    page = client.get(f"/artist/{CAROL}")
    assert check(page) is None
    lookup.assert_not_called()


def test_a_stale_answer_is_drawn_then_read_again_behind_the_page(carol):
    """Past its TTL the stored answer is drawn at once, with no request, and
    read again behind the page with Apply held until it answers, as an album's
    comparison is (#387)."""
    client, path, file_key, lookup = carol
    activity_store.store_artist(CAROL, {**CAROL_MB, "name": "Caroline"})
    stale(CAROL)
    page = client.get(f"/artist/{CAROL}")
    assert [c.after for c in page.context["nfo_updates"][file_key].changes] == ["Caroline"]
    lookup.assert_not_called()
    behind = check(page)
    assert behind["hx-trigger"] == "load"
    assert "#artist-findings button" in behind["hx-disabled-elt"]
    url = behind["hx-get"]
    assert url.startswith(f"/artist/{CAROL}?") and "check=1" in url
    # One request, and the page it draws is judged from that answer.
    lookup.side_effect = lambda mbid: {**CAROL_MB, "name": "Carolyn"}
    checked = client.get(url)
    assert lookup.call_count == 1
    assert [c.after for c in checked.context["nfo_updates"][file_key].changes] == ["Carolyn"]
    assert check(checked) is None
    # Inside the TTL again, the same read asks nobody, and nothing was written.
    client.get(url)
    assert lookup.call_count == 1
    assert path.read_text() == AGREES


def test_an_artist_never_read_is_read_behind_its_page(identify):
    client, path, _key, lookup = identify
    path.write_text(AGREES)
    page = client.get(f"/artist/{CAROL}")
    lookup.assert_not_called()
    client.get(check(page)["hx-get"])
    assert lookup.call_count == 1
    assert activity_store.cached_artist(CAROL) is not None


def test_a_failed_first_read_is_a_finding(identify):
    client, path, _key, lookup = identify
    path.write_text(AGREES)
    lookup.side_effect = mb_lookup.MBError("unavailable")
    page = client.get(f"/artist/{CAROL}")
    # Unread is nothing to look at yet: the read behind the page is on its way.
    assert digest(page) == ("4 fields", False)
    assert digest(client.get(check(page)["hx-get"])) == ("Couldn't read MusicBrainz", True)


def test_a_failed_read_keeps_the_answer_and_says_so(carol):
    client, _path, file_key, lookup = carol
    activity_store.store_artist(CAROL, {**CAROL_MB, "name": "Caroline"})
    stale(CAROL)
    url = check(client.get(f"/artist/{CAROL}"))["hx-get"]
    lookup.side_effect = mb_lookup.MBError("unavailable")
    checked = client.get(url)
    assert lookup.call_count == 1
    assert [c.after for c in checked.context["nfo_updates"][file_key].changes] == ["Caroline"]
    # It says what the page is showing, and doesn't go round again.
    note = BeautifulSoup(checked.text, "html.parser").select_one("#artist-check-failed")
    assert "Couldn't read MusicBrainz again just now" in note.get_text(" ", strip=True)
    assert digest(checked) == ("Couldn't read MusicBrainz again", True)
    assert check(checked) is None


def feed_entries(client):
    """What Activity shows: each entry's link, if any, and the text after it."""
    feed = BeautifulSoup(client.get("/activity").text, "html.parser")
    found = []
    for row in feed.select("#activity-list > li"):
        link = row.select_one("a")
        words = row.select_one("span.min-w-0").get_text(" ", strip=True)
        found.append((link and (link["href"], link.get_text(strip=True)), words))
    return found


@pytest.mark.parametrize(
    ("failure", "says", "logs"),
    [
        (
            TimeoutError(),
            "MusicBrainz didn't answer within 30 seconds",
            f"MusicBrainz didn't answer for artist {CAROL} within 30 seconds",
        ),
        (
            mb_lookup.MBError("unavailable"),
            "Couldn't read MusicBrainz — unavailable",
            f"could not refresh artist {CAROL}: unavailable",
        ),
        (
            mb_lookup.ArtistNotFoundError(f"MusicBrainz has no artist {CAROL}"),
            "MusicBrainz has no artist with this ID",
            f"could not refresh artist {CAROL}: MusicBrainz has no artist {CAROL}",
        ),
    ],
    ids=["timeout", "error", "gone"],
)
def test_a_failed_read_links_the_artist_in_activity_and_logs_their_id(
    carol, server_log, failure, says, logs
):
    """A person reads who it was, by name; the server log has the ID to look
    up. One warning either way, and no traceback for an outage."""
    client, _path, _file_key, lookup = carol
    stale(CAROL)
    lookup.side_effect = failure

    page = client.get(f"/artist/{CAROL}?check=1")

    assert lookup.call_count == 1
    assert feed_entries(client) == [((f"/artist/{CAROL}", "Carol"), f"Carol · {says}")]
    note = BeautifulSoup(page.text, "html.parser").select_one("#artist-check-failed")
    assert CAROL not in note.get_text()
    warnings = [r for r in server_log.records if r.levelno >= logging.WARNING]
    assert [(r.getMessage(), r.exc_info) for r in warnings] == [(logs, None)]


@pytest.mark.parametrize("credited", [True, False], ids=["tags", "folder"])
def test_a_failed_read_calls_an_unnamed_artist_what_their_page_does(carol, credited):
    """An NFO with an ID and no name: the page calls them what the tags credit
    them as, or failing that their folder's name, and so does Activity."""
    client, path, _file_key, lookup = carol
    artist = ALICE if credited else CAROL
    if credited:
        path = next(path.parents[1].glob("ArtistInfo/*/artist.nfo"))
    else:
        activity_store.store_artist(CAROL, {**CAROL_MB, "name": "Caroline"})
        stale(CAROL)
    path.write_text(f"<artist><musicbrainzartistid>{artist}</musicbrainzartistid></artist>")
    lookup.side_effect = TimeoutError()

    page = client.get(f"/artist/{artist}?check=1")

    name = page.context["artist"].name
    assert name == ("Alice" if credited else path.parent.name)
    assert [link for link, _words in feed_entries(client)] == [(f"/artist/{artist}", name)]


def test_the_page_s_own_redraws_dont_read_again_after_a_failed_read(carol):
    """A failed read stores nothing, so the answer stays due. The page's own
    redraw, which `tasks-changed` asks for and the user doesn't, draws what's
    stored without reading again; only a visit reads behind itself (#1054)."""
    client, _path, _file_key, lookup = carol
    activity_store.store_artist(CAROL, {**CAROL_MB, "name": "Caroline"})
    stale(CAROL)
    page = client.get(f"/artist/{CAROL}")
    lookup.side_effect = mb_lookup.MBError("unavailable")
    client.get(check(page)["hx-get"])
    assert lookup.call_count == 1
    # What htmx sends for the container's own refresh: its address, aimed at it.
    detail = BeautifulSoup(page.text, "html.parser").select_one("#artist-detail")
    assert detail is not None
    refresh = str(detail["hx-get"])
    redrawn = client.get(refresh, headers={"HX-Target": "artist-detail"})
    assert check(redrawn) is None
    # The same address visited reads behind itself, so a cache mustn't mix them.
    assert check(client.get(refresh)) is not None
    assert "HX-Target" in redrawn.headers["vary"]


def test_a_file_that_says_what_musicbrainz_says_shows_no_update(carol):
    client, _path, _file_key, _lookup = carol
    page = client.get(f"/artist/{CAROL}")
    assert page.context["nfo_updates"] == {}
    assert finding(page) is None
    # Sort name, Type, Formed and Style: the rows it lists with a value.
    assert digest(page) == ("4 fields", False)


def test_the_page_shows_what_the_stored_answer_says_that_the_file_doesn_t(carol):
    client, path, file_key, lookup = carol
    activity_store.store_artist(CAROL, {**CAROL_MB, "name": "Caroline", "disambiguation": "UK"})
    page = client.get(f"/artist/{CAROL}")
    update = page.context["nfo_updates"][file_key]
    assert update.significance is Significance.IDENTITY
    shown = finding(page)
    assert "2 of 8 fields differ" in shown.get_text(" ", strip=True)
    assert digest(page) == ("2 of 8 fields differ", True)
    assert "Identity" in shown.select_one(".sev").get_text()
    # Each field has one row, and one that differs shows it there (#1185). The
    # name has a row only while it differs: the heading is where it's shown.
    # The disambiguation is new: drawn against a placeholder for the NFO's
    # missing value, as an album's added tag is (#1103).
    assert info_rows(page) == [
        ("Name", "Carol → Caroline"),
        ("Sort name", "Carol, The"),
        ("Disambiguation", "→ UK"),
        ("Type", "Group"),
        ("Formed", "1999"),
        ("Style", "Kept"),
        ("Biography", "MusicBrainz links no Wikidata item Add link on MB ↗"),
    ]
    info = BeautifulSoup(page.text, "html.parser").select_one("#artist-info")
    absent = info.select_one("dl .tag-absent") if info else None
    assert absent is not None and absent["aria-label"] == "Not in the NFO"
    assert absent.find_parent("dd").find_previous_sibling("dt").get_text() == "Disambiguation"
    form = shown.select_one("form[hx-post]")
    assert form["hx-post"] == f"/artist/{CAROL}/update"
    assert form.select_one('[name="token"]')["value"] == update.token
    # Drawing the page asks MusicBrainz nothing, and writes nothing.
    lookup.assert_not_called()
    assert path.read_text() == AGREES


def test_apply_writes_what_was_shown_with_history_and_undo(carol):
    client, path, file_key, lookup = carol
    activity_store.store_artist(CAROL, {**CAROL_MB, "name": "Caroline", "disambiguation": "UK"})
    token = client.get(f"/artist/{CAROL}").context["nfo_updates"][file_key].token
    response = apply(client, file_key, token)
    assert response.headers["HX-Redirect"] == f"/artist/{CAROL}"
    status = json.loads(response.headers["HX-Trigger"])["harmonist-status"]
    assert status["verb"] == "Updated" and status["level"] == "info"
    text = path.read_text()
    assert "<name>Caroline</name>" in text and "<disambiguation>UK</disambiguation>" in text
    assert "<style>Kept</style>" in text
    lookup.assert_not_called()
    page, events, writes = history(client, CAROL)
    assert page.context["nfo_updates"] == {}
    updated = writes[next(e.id for e in events if e.message.startswith("Updated"))]
    assert updated.undoable
    client.post(f"/artist/{CAROL}/undo", data={"event_id": updated.event_id})
    assert path.read_text() == AGREES


def test_applying_twice_writes_and_records_once(carol):
    client, path, file_key, _lookup = carol
    activity_store.store_artist(CAROL, {**CAROL_MB, "name": "Caroline"})
    token = client.get(f"/artist/{CAROL}").context["nfo_updates"][file_key].token
    apply(client, file_key, token)
    written = path.read_text()
    again = apply(client, file_key, token)
    assert json.loads(again.headers["HX-Trigger"])["harmonist-status"]["verb"] == "Not updated"
    assert path.read_text() == written
    _page, events, _writes = history(client, CAROL)
    assert len([e for e in events if e.message.startswith("Updated")]) == 1


def test_apply_writes_nothing_when_the_answer_has_moved_since(carol):
    client, path, file_key, _lookup = carol
    activity_store.store_artist(CAROL, {**CAROL_MB, "name": "Caroline"})
    token = client.get(f"/artist/{CAROL}").context["nfo_updates"][file_key].token
    activity_store.store_artist(CAROL, {**CAROL_MB, "name": "Carolyn"})
    response = apply(client, file_key, token)
    status = json.loads(response.headers["HX-Trigger"])["harmonist-status"]
    assert status["verb"] == "Not updated" and status["level"] == "warning"
    assert response.headers["HX-Redirect"] == f"/artist/{CAROL}"
    assert path.read_text() == AGREES
    _page, events, _writes = history(client, CAROL)
    assert not [e for e in events if e.message.startswith("Updated")]


def test_apply_writes_nothing_when_the_file_has_moved_since(carol):
    client, path, file_key, _lookup = carol
    activity_store.store_artist(CAROL, {**CAROL_MB, "name": "Caroline"})
    token = client.get(f"/artist/{CAROL}").context["nfo_updates"][file_key].token
    edited = AGREES.replace("<style>Kept</style>", "<gender>Female</gender>")
    path.write_text(edited)
    response = apply(client, file_key, token)
    assert json.loads(response.headers["HX-Trigger"])["harmonist-status"]["verb"] == "Not updated"
    assert path.read_text() == edited


def test_a_merge_is_written_with_the_rest_and_moves_the_page(carol):
    """MusicBrainz answers the file's ID with the artist it was merged into;
    the merge doesn't raise the level, and is written by Apply (#268)."""
    client, path, file_key, _lookup = carol
    activity_store.store_artist(CAROL, {**CAROL_MB, "id": DAVE, "name": "Dave"})
    page = client.get(f"/artist/{CAROL}")
    update = page.context["nfo_updates"][file_key]
    assert update.merged_to == DAVE and update.significance is Significance.IDENTITY
    legend = finding(page).select_one(".album-update__legend")
    assert "MusicBrainz merged this artist into" in legend.get_text(" ", strip=True)
    assert legend.select_one(f'a[href="https://musicbrainz.org/artist/{DAVE}"]') is not None
    labels = [label for label, _value in info_rows(page)]
    assert labels[:2] == ["Name", "MusicBrainz ID"]
    response = apply(client, file_key, update.token)
    assert response.headers["HX-Redirect"] == f"/artist/{DAVE}"
    status = json.loads(response.headers["HX-Trigger"])["harmonist-status"]
    assert "merged on MusicBrainz into Dave" in status["details"]
    assert f"<musicbrainzartistid>{DAVE}</musicbrainzartistid>" in path.read_text()
    # The page under the old ID leads to the new one.
    moved = client.get(f"/artist/{CAROL}", follow_redirects=False)
    assert moved.status_code == 307 and moved.headers["location"].startswith(f"/artist/{DAVE}")


def test_the_artists_page_filters_and_marks_artists_with_an_update(carol):
    client, _path, _file_key, _lookup = carol
    activity_store.store_artist(CAROL, {**CAROL_MB, "sort-name": "Carol, A"})
    listed = client.get("/artists?updates=any").context["artists_view"]
    assert [a.key for a in listed["rows"]] == [CAROL]
    assert listed["update_levels"] == {CAROL: Significance.ENRICHMENT}
    counts = {
        o["value"]: o["count"]
        for f in listed["facets"]
        if f["key"] == "updates"
        for o in f["choices"]
    }
    assert counts == {"any": 1, "identity": 0, "enrichment": 1, "cosmetic": 0}
    assert client.get("/artists?updates=identity").context["artists_view"]["rows"] == []
    card = BeautifulSoup(client.get("/artists?updates=any").text, "html.parser")
    assert "Enrichment" in card.select_one(".artist-card .sev").get_text()
    # The filter rides along to the artist page and back.
    detail = listed["detail_urls"][CAROL]
    assert "artist_updates=any" in detail
    assert "updates=any" in client.get(detail).context["artist_back_url"]


def test_simultaneous_passive_checks_share_one_lookup(carol, monkeypatch):
    client, _path, _file_key, lookup = carol
    stale(CAROL)
    barrier = asyncio.Barrier(2)
    original = main._artist_due

    async def due(request, key, work):
        result = await original(request, key, work)
        await asyncio.wait_for(barrier.wait(), 5)
        return result

    monkeypatch.setattr(main, "_artist_due", due)

    async def run():
        work = artist_work.ArtistWork()
        client.app.state.artist_work = work
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=client.app), base_url="http://127.0.0.1"
            ) as browser:
                responses = await asyncio.wait_for(
                    asyncio.gather(
                        browser.get(f"/artist/{CAROL}?check=1"),
                        browser.get(f"/artist/{CAROL}?check=1"),
                    ),
                    timeout=10,
                )
            assert [r.status_code for r in responses] == [200, 200]
            assert lookup.call_count == 1
        finally:
            await work.close()

    asyncio.run(run())


def test_apply_rechecks_the_answer_after_waiting_for_write_access(carol):
    client, path, file_key, _lookup = carol
    activity_store.store_artist(CAROL, {**CAROL_MB, "name": "Caroline"})
    token = client.get(f"/artist/{CAROL}").context["nfo_updates"][file_key].token

    async def run():
        work = artist_work.ArtistWork()
        client.app.state.artist_work = work
        waiting = asyncio.Event()

        class ObservedLock(asyncio.Lock):
            async def acquire(self):
                if self.locked():
                    waiting.set()
                return await super().acquire()

        lock = ObservedLock()
        work._paths[path.resolve()] = lock
        await lock.acquire()
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=client.app),
                base_url="http://127.0.0.1",
                headers={"HX-Request": "true"},
            ) as browser:
                request = asyncio.create_task(
                    browser.post(f"/artist/{CAROL}/update", data={"file": file_key, "token": token})
                )
                await asyncio.wait_for(waiting.wait(), timeout=5)
                await work.io.run(
                    lambda: activity_store.store_artist(CAROL, {**CAROL_MB, "name": "Carolyn"})
                )
                lock.release()
                response = await asyncio.wait_for(request, timeout=5)
            outcome = json.loads(response.headers["HX-Trigger"])["harmonist-status"]
            assert (outcome["verb"], path.read_text()) == ("Not updated", AGREES)
        finally:
            if lock.locked():
                lock.release()
            await work.close()

    asyncio.run(run())
