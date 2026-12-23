"""The background update check for identified artist NFOs (#1072): artists in
the album check's queue and rate, read through the shared read, and each new
update recorded in Activity once."""

from __future__ import annotations

import asyncio
import copy
import logging
from datetime import timedelta
from unittest.mock import AsyncMock

import httpx
import pytest

from harmonist import (
    activity_store,
    background,
    fanart_tv,
    gardener,
    mb_client,
    mb_lookup,
    wikimedia,
)
from harmonist.activity_store import Source
from harmonist.artist_updates import News
from harmonist.config import GardenerConfig
from harmonist.formats.owned import Significance
from harmonist.web import artist_work, main
from test.async_sweep import async_release_stubs, owned_sweep, sweep
from test.test_artist_identify import (
    BIOGRAPHY,
    CAROL,
    CAROL_MB,
    WIKIDATA,
    history,
    identify,
    identify_as,
)
from test.test_artist_update_page import AGREES, carol, check, stale
from test.test_artist_web import ALICE, artist_client
from test.test_gardener import (
    _engaged_timers,
    _moved_albums,
    _release,
    _serving,
    _store,
    _stub_runner,
    _tagged,
)

__all__ = ["artist_client", "async_release_stubs", "carol", "identify"]
pytestmark = pytest.mark.usefixtures("async_release_stubs")

DAVE = "88888888-8888-4888-8888-888888888888"
ERIN = "99999999-9999-4999-8999-999999999999"
CAROLINE = {**CAROL_MB, "name": "Caroline"}
ALICE_MB = {"id": ALICE, "name": "Alice"}
WEEK_AGO = gardener.RECHECK_AFTER + timedelta(days=1)


@pytest.fixture(autouse=True)
def _forget_what_was_asked():
    """The pass's pacing state is the module's and outlives a test."""
    gardener._asked.clear()
    gardener._consecutive_failures = 0
    yield
    gardener._asked.clear()
    gardener._consecutive_failures = 0


def announced() -> list[tuple[str | None, str | None, str]]:
    """The updates Activity records, oldest first: artist, label, message."""
    return [
        (e.artist_id, e.artist_label, e.message)
        for e in reversed(activity_store.recent(source=Source.ACTIVITY))
        if e.message.startswith(("Update available", "Update check:"))
    ]


IDENTITY_NEWS = (CAROL, "Carol", "Update available from MusicBrainz (identity)")


class Reader:
    """The runtime's read, as the pass sees it: what each artist's read finds
    new, or the failure it raises. Every request lands in `calls`."""

    def __init__(self, calls: list[str], answers: dict[str, object] | None = None) -> None:
        self.calls = calls
        self.answers = answers or {}

    async def __call__(self, mbid: str) -> News | None:
        self.calls.append(mbid)
        answer = self.answers.get(mbid)
        if isinstance(answer, BaseException):
            raise answer
        assert answer is None or isinstance(answer, News)
        return answer


def artists(reader: Reader, *ids: str) -> gardener.Artists:
    return gardener.Artists(frozenset(ids), reader)


def read_artist(mbid: str, *, days: float) -> None:
    """Keep an answer for `mbid` as one read `days` ago."""
    activity_store.store_artist(mbid, {"id": mbid, "name": mbid})
    stale(mbid, by=timedelta(days=days))


def releases_into(monkeypatch, calls: list[str], *releases: dict) -> None:
    """Answer release fetches from `releases`, each request landing in `calls`
    beside the artists', so the order across both shows."""
    by_id = {str(r["id"]): r for r in releases}

    def fetch(mbid: str) -> dict:
        calls.append(mbid)
        return copy.deepcopy(by_id[mbid])

    monkeypatch.setattr(mb_lookup, "fetch_release", fetch)


# --- One queue, one rate ------------------------------------------------------


def test_artists_and_albums_are_asked_about_stalest_first(tmp_path, monkeypatch):
    """One clock for both: when each was last read from MusicBrainz."""
    activity_store.init(tmp_path / "activity.db")
    album = _tagged(tmp_path, _release())
    _store(_release(), age=timedelta(days=10))
    read_artist(DAVE, days=9)
    calls: list[str] = []
    releases_into(monkeypatch, calls, _release())

    result = sweep([album], artists=artists(Reader(calls), DAVE, ERIN), limit=3)

    # Never read goes first, then the album read ten days ago, then the artist read nine.
    assert calls == [ERIN, "rel-aaa", DAVE]
    assert (result.asked, result.artists_asked) == (1, 2)


def test_one_album_and_one_artist_due_take_one_tick_s_share_between_them(tmp_path, monkeypatch):
    """One slice covers the merged list, so the rate is the albums' rate
    rather than an artists' rate added to it."""
    activity_store.init(tmp_path / "activity.db")
    album = _tagged(tmp_path, _release())
    _store(_release(), age=timedelta(days=10))
    calls: list[str] = []
    releases_into(monkeypatch, calls, _release())

    sweep([album], artists=artists(Reader(calls), ERIN))

    assert calls == [ERIN]


def test_an_artist_read_in_the_last_week_isn_t_asked_about(tmp_path):
    activity_store.init(tmp_path / "activity.db")
    read_artist(DAVE, days=6)
    read_artist(ERIN, days=8)
    calls: list[str] = []

    sweep([], artists=artists(Reader(calls), DAVE, ERIN), limit=5)

    assert calls == [ERIN]


# --- Failures, as the album check has them -----------------------------------


@pytest.mark.parametrize(
    "failure", [mb_lookup.MBError("unavailable"), TimeoutError()], ids=["error", "timeout"]
)
def test_musicbrainz_failing_on_an_artist_counts_toward_giving_up(tmp_path, caplog, failure):
    """One run of failures across albums and artists: either is MusicBrainz
    not answering. Each stays out of Activity (`_diagnostic`); only giving up
    is the user's to hear about."""
    activity_store.init(tmp_path / "activity.db")
    gardener._consecutive_failures = gardener._GIVE_UP_AFTER - 1
    calls: list[str] = []
    reader = Reader(calls, {DAVE: failure, ERIN: failure})

    result = sweep([], artists=artists(reader, DAVE, ERIN), limit=2)

    assert (calls, result.failed, result.gave_up) == ([DAVE], 1, True)
    (line,) = [r for r in caplog.records if "could not read artist" in r.getMessage()]
    assert line.levelno == logging.WARNING and line._diagnostic is True
    assert not line.exc_info and DAVE in line.message and "MusicBrainz" in line.message
    assert ("unavailable" if str(failure) else "timed out") in line.message
    assert any("giving up" in r.getMessage() for r in caplog.records)


def test_an_artist_musicbrainz_has_no_record_of_is_an_answer(tmp_path):
    """A 404 isn't a failure, so it ends a run of them, and the artist isn't
    asked about again this session: nothing is kept for an absence."""
    activity_store.init(tmp_path / "activity.db")
    gardener._consecutive_failures = 3
    calls: list[str] = []
    reader = Reader(calls, {DAVE: mb_lookup.ArtistNotFoundError("gone")})

    result = sweep([], artists=artists(reader, DAVE), limit=1)
    assert (result.failed, result.gone, gardener._consecutive_failures) == (0, 1, 0)

    sweep([], artists=artists(reader, DAVE), limit=1)
    assert calls == [DAVE]


def test_the_pass_ends_at_the_artist_the_runtime_stopped_on(tmp_path):
    """Shutdown closes the artist runtime before the job pool, so a pass can
    meet a runtime that's stopping. It ends there, with nothing counted."""
    activity_store.init(tmp_path / "activity.db")
    calls: list[str] = []
    reader = Reader(calls, {DAVE: background.Stopped()})

    result = sweep([], artists=artists(reader, DAVE, ERIN), limit=2)

    assert calls == [DAVE]
    assert (result.failed, result.gave_up, gardener._consecutive_failures) == (0, False, 0)


# --- The digest ---------------------------------------------------------------


def test_the_digest_names_each_artist_with_a_new_update(tmp_path):
    activity_store.init(tmp_path / "activity.db")
    news = News(CAROL, "Carol", Significance.IDENTITY)
    reader = Reader([], {CAROL: news})

    result = sweep([], artists=artists(reader, CAROL, DAVE), limit=2)

    assert result.artist_news == (news,)
    assert announced() == [IDENTITY_NEWS]


def test_albums_and_artists_past_the_cap_share_one_counted_line(tmp_path, monkeypatch):
    activity_store.init(tmp_path / "activity.db")
    albums = _moved_albums(tmp_path, 3)
    _serving(
        monkeypatch, *(_release(f"Album {i} (remastered)", mbid=f"rel-{i:03d}") for i in range(3))
    )
    found = {mbid: News(mbid, mbid, Significance.ENRICHMENT) for mbid in (CAROL, DAVE, ERIN)}

    sweep(albums, artists=artists(Reader([], dict(found)), *found), limit=6)

    assert announced() == [
        (None, None, "Update check: 3 albums and 3 artists now have an update available")
    ]


def test_an_artist_update_below_the_activity_level_isn_t_recorded(tmp_path):
    activity_store.init(tmp_path / "activity.db")
    gardener.configure_routing(lambda: GardenerConfig(activity_from=Significance.IDENTITY))
    reader = Reader(
        [],
        {
            CAROL: News(CAROL, "Carol", Significance.IDENTITY),
            DAVE: News(DAVE, "Dave", Significance.ENRICHMENT),
        },
    )

    sweep([], artists=artists(reader, CAROL, DAVE), limit=2)

    assert announced() == [IDENTITY_NEWS]


# --- Through the artist runtime ----------------------------------------------


def answering(lookup, answers: dict[str, dict]) -> None:
    lookup.side_effect = lambda mbid: copy.deepcopy(answers[mbid])


def check_pass(client, **kwargs) -> gardener.PassResult:
    """One owned async pass, with the artist runtime on this test's loop."""
    asking = main._asking(client.app.state.cfg)

    async def run() -> gardener.PassResult:
        work = artist_work.ArtistWork()
        try:
            return await owned_sweep(
                [],
                artists=await main._artist_check(work, client.app.state.scan_runner, asking),
                **kwargs,
            )
        finally:
            await work.close()

    return asyncio.run(run())


def test_the_check_reads_a_due_artist_once_and_records_its_new_update(carol):
    """One MusicBrainz request for the artist, and nothing else: no picture
    lookup, no biography lookup without a Wikidata link (#1074), and nothing
    written."""
    client, path, _file_key, lookup = carol
    stale(CAROL, by=WEEK_AGO)
    activity_store.store_artist(ALICE, ALICE_MB)  # read just now, so not due
    answering(lookup, {CAROL: CAROLINE, ALICE: ALICE_MB})

    result = check_pass(client)

    assert [c.args for c in lookup.call_args_list] == [(CAROL,)]
    assert result.artists_asked == 1
    stored = activity_store.cached_artist(CAROL)
    assert stored is not None and stored.payload["name"] == "Caroline"
    assert announced() == [IDENTITY_NEWS]
    fanart_tv.artist_thumb.assert_not_called()
    wikimedia.picture.assert_not_called()
    assert path.read_text() == AGREES

    # Read now, so not due; and asked again regardless, the same answer is no news.
    check_pass(client)
    assert lookup.call_count == 1
    check_pass(client, recheck_after=timedelta(0), limit=2)
    assert lookup.call_count == 3
    assert announced() == [IDENTITY_NEWS]


def test_a_check_and_a_visit_to_the_same_artist_share_one_request(carol, monkeypatch):
    client, _path, _file_key, _lookup = carol
    stale(CAROL, by=WEEK_AGO)
    activity_store.store_artist(ALICE, ALICE_MB)
    asked: list[str] = []

    async def run():
        work = artist_work.ArtistWork()
        client.app.state.artist_work = work
        entered, release, joined = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def held(mbid):
            asked.append(mbid)
            entered.set()
            await release.wait()
            return dict(CAROLINE)

        monkeypatch.setattr(mb_lookup, "fetch_artist_async", held)
        shared = work.refresh

        async def refresh(key, fn, **kwargs):
            if key in work._refreshes._tasks:
                joined.set()
            await shared(key, fn, **kwargs)

        work.refresh = refresh  # type: ignore[method-assign]
        try:
            checks = await main._artist_check(
                work, client.app.state.scan_runner, main._asking(client.app.state.cfg)
            )
            checking = asyncio.create_task(owned_sweep([], artists=checks))
            await asyncio.wait_for(entered.wait(), 5)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=client.app), base_url="http://127.0.0.1"
            ) as browser:
                visit = asyncio.create_task(browser.get(f"/artist/{CAROL}?check=1"))
                await asyncio.wait_for(joined.wait(), 5)
                release.set()
                response = await asyncio.wait_for(visit, 5)
            result = await asyncio.wait_for(checking, 5)
        finally:
            release.set()
            await work.close()
            del client.app.state.artist_work
        assert response.status_code == 200
        return result

    result = asyncio.run(run())
    assert asked == [CAROL]
    assert result.artist_news == (News(CAROL, "Carol", Significance.IDENTITY),)
    assert announced() == [IDENTITY_NEWS]


def test_a_visit_that_reads_an_artist_again_records_its_new_update_once(carol):
    """As an album page's read does (#1024): the read behind the page is a
    live check like the background one."""
    client, _path, _file_key, lookup = carol
    stale(CAROL)
    answering(lookup, {CAROL: CAROLINE})
    url = check(client.get(f"/artist/{CAROL}"))["hx-get"]

    client.get(url)
    assert announced() == [IDENTITY_NEWS]

    # Past the TTL again, with nothing new from MusicBrainz.
    stale(CAROL)
    client.get(url)
    assert lookup.call_count == 2
    assert announced() == [IDENTITY_NEWS]


def test_refresh_records_the_new_update_it_reads(carol):
    """↻ fills in what's missing and leaves the update for Apply, so the
    update it reads is news like any other."""
    client, path, file_key, lookup = carol
    answering(lookup, {CAROL: CAROLINE})

    client.post(f"/artist/{CAROL}/refresh", data={"file": file_key})

    assert lookup.call_count == 1
    assert announced() == [IDENTITY_NEWS]
    assert path.read_text() == AGREES


def test_an_update_refresh_reads_isn_t_part_of_what_it_fills_in(carol, monkeypatch):
    """The fill-in's History row keeps its changes and its Undo. The update ↻
    read is an observation that changed nothing, so it belongs to no action,
    as the check's digest doesn't."""
    client, _path, file_key, lookup = carol
    answering(lookup, {CAROL: {**CAROLINE, "url-relation-list": [dict(WIKIDATA)]}})
    monkeypatch.setattr(wikimedia, "biography", AsyncMock(return_value=BIOGRAPHY))

    client.post(f"/artist/{CAROL}/refresh", data={"file": file_key})

    _page, events, writes = history(client, CAROL)
    filled = next(e for e in events if e.message.startswith("Filled in"))
    news = next(e for e in events if e.message.startswith("Update available"))
    assert (filled.id in writes, news.id in writes, news.action_id) == (True, False, None)


def test_identify_writes_what_it_reads_rather_than_announcing_it(carol):
    client, path, file_key, lookup = carol
    answering(lookup, {CAROL: CAROLINE})

    identify_as(client, CAROL, file_key)

    assert lookup.call_count == 1
    assert "<name>Caroline</name>" in path.read_text()
    assert announced() == []


def test_refresh_and_a_visit_reading_the_same_answer_record_it_once(carol, monkeypatch):
    """↻ asks on its own behalf rather than sharing the visit's read, so both
    can read the same change at once. The first to keep it announces it."""
    client, _path, file_key, _lookup = carol
    stale(CAROL)
    asked: list[str] = []

    async def run():
        work = artist_work.ArtistWork()
        client.app.state.artist_work = work
        # Both reads have their baseline before either keeps its answer.
        together = asyncio.Barrier(2)

        async def read(mbid):
            asked.append(mbid)
            await asyncio.wait_for(together.wait(), 5)
            return dict(CAROLINE)

        monkeypatch.setattr(mb_lookup, "fetch_artist_async", read)
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=client.app),
                base_url="http://127.0.0.1",
                headers={"HX-Request": "true"},
            ) as browser:
                return await asyncio.wait_for(
                    asyncio.gather(
                        browser.get(f"/artist/{CAROL}?check=1"),
                        browser.post(f"/artist/{CAROL}/refresh", data={"file": file_key}),
                    ),
                    timeout=10,
                )
        finally:
            await work.close()
            del client.app.state.artist_work

    responses = asyncio.run(run())
    assert [r.status_code for r in responses] == [200, 200]
    assert asked == [CAROL, CAROL]
    assert announced() == [IDENTITY_NEWS]


def test_an_expected_failure_of_the_shared_read_isn_t_logged_as_an_error(carol, caplog):
    """The readers say what went wrong: the page beside the answer it still
    shows, the check in its own count. A traceback at ERROR would say a
    MusicBrainz wobble was a defect."""
    client, _path, _file_key, lookup = carol
    stale(CAROL)
    lookup.side_effect = mb_lookup.MBError("unavailable")

    page = client.get(f"/artist/{CAROL}?check=1")

    assert page.status_code == 200 and lookup.call_count == 1
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_an_unexpected_failure_of_the_shared_read_is_still_an_error(caplog):
    async def run():
        work = artist_work.ArtistWork()
        try:
            for failure in (mb_lookup.MBError("unavailable"), RuntimeError("defect")):

                async def failing(failure=failure):
                    raise failure

                with pytest.raises(type(failure)):
                    await work.refresh("artist", failing, quiet=(mb_lookup.MBError,))
        finally:
            await work.close()

    asyncio.run(run())
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert [type(r.exc_info[1]) for r in errors if r.exc_info] == [RuntimeError]


@pytest.mark.parametrize("when", ["before", "during"])
def test_the_check_stops_cleanly_when_the_runtime_stops(carol, monkeypatch, when):
    """Refused before an artist's read starts, or cancelled part-way through
    it: either way the pass ends there, counts no failure, and records
    nothing."""
    client, _path, _file_key, _lookup = carol
    stale(CAROL, by=WEEK_AGO)  # due, after Alice, who was never read
    asked: list[str] = []

    async def run():
        work = artist_work.ArtistWork()
        entered = asyncio.Event()

        async def held(mbid):
            asked.append(mbid)
            entered.set()
            await asyncio.Future()  # until the runtime cancels it

        monkeypatch.setattr(mb_lookup, "fetch_artist_async", held)
        checks = await main._artist_check(
            work, client.app.state.scan_runner, main._asking(client.app.state.cfg)
        )
        if when == "before":
            work.stop()
        checking = asyncio.create_task(owned_sweep([], artists=checks, limit=2))
        try:
            if when == "during":
                await asyncio.wait_for(entered.wait(), 5)
                work.stop()
            return await asyncio.wait_for(checking, 5)
        finally:
            await work.close()

    result = asyncio.run(run())
    assert asked == ([] if when == "before" else [ALICE])
    assert (result.failed, result.gave_up, gardener._consecutive_failures) == (0, False, 0)
    assert announced() == []


def test_the_tick_hands_the_check_the_identified_artists_and_the_runtime(carol, monkeypatch):
    """The read runs on the artist runtime with the application's MusicBrainz
    client, so the check spends the one shared request budget (#26)."""
    client, _path, _file_key, _lookup = carol
    cfg = client.app.state.cfg
    cfg.gardener = GardenerConfig(level="review")
    stale(CAROL, by=WEEK_AGO)
    seen: dict[str, object] = {}
    asked: list[tuple[str, object]] = []

    async def read(mbid):
        asked.append((mbid, mb_client.current()))
        return dict(CAROLINE)

    async def sweep(albums, *, artists=None, **kwargs):
        assert artists is not None
        seen["ids"] = artists.ids
        seen["news"] = await artists.read(CAROL)
        return gardener.PassResult(asked=0, assessments=(), newly_flagged=(), gone=0, failed=0)

    monkeypatch.setattr(mb_lookup, "fetch_artist_async", read)
    monkeypatch.setattr(gardener, "sweep", sweep)
    with _engaged_timers(cfg, monkeypatch) as (app, _actions):
        # Idle stand-ins for the sync and the startup reconcile, which the tick
        # would otherwise stand aside for: its guards aren't what's under test.
        runner = app.state.scan_runner
        assert main._update_check_if_idle(app, _stub_runner(), _stub_runner(), runner) is None
        asyncio.run(runner.jobs.wait_idle())
        musicbrainz = app.state.musicbrainz

    assert seen == {"ids": {ALICE, CAROL}, "news": News(CAROL, "Carol", Significance.IDENTITY)}
    assert asked == [(CAROL, musicbrainz)]
