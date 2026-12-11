"""Native interactive reads and current evidence at the accepted-write boundary."""

import asyncio
import threading
from copy import deepcopy
from unittest.mock import AsyncMock

import httpx
import pytest

from harmonist import (
    activity,
    activity_store,
    album_writes,
    background,
    mb_cache,
    mb_client,
    mb_lookup,
    mb_search,
    retag,
)
from harmonist.web import main
from test.helpers import finish_writes
from test.test_mb_client import USER_AGENT, running
from test.test_web import (
    _confirmation_fields,
    _confirmation_setup,
    _id_for,
    _make_album,
    cfg,
    client,
)

__all__ = ["cfg", "client"]


@pytest.mark.parametrize("outcome", ["success", "cancel", "failure"])
def test_search_route_awaits_native_http_and_cancels_without_a_worker(cfg, monkeypatch, outcome):
    cfg.paths.config_dir.mkdir(parents=True)
    _make_album(cfg, "Search")
    app = main.create_app(cfg)
    runner = app.state.scan_runner
    runner.jobs = background.Jobs(workers=1)
    runner.set_on_first_complete(lambda: None)
    client_type = mb_client.Client

    def forbidden(*args, **kwargs):
        raise AssertionError("interactive provider reads must not enter the synchronous bridge")

    monkeypatch.setattr(client_type, "sync", forbidden)

    async def run():
        entered, release, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def respond(request):
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
            if outcome == "failure":
                return httpx.Response(503, text="unavailable")
            return httpx.Response(
                200,
                json={
                    "count": 12,
                    "offset": 0,
                    "releases": [{"id": "release", "title": "Found release", "track-count": 1}],
                },
            )

        monkeypatch.setattr(
            mb_client,
            "Client",
            lambda agent: client_type(agent, transport=httpx.MockTransport(respond)),
        )
        async with app.router.lifespan_context(app):
            await asyncio.wait_for(runner._task, 5)
            monkeypatch.setattr(activity_store, "append", forbidden)
            album = runner.albums()[0]
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app), base_url="http://testserver"
            ) as browser:
                request = asyncio.create_task(
                    browser.post(
                        f"/manual/{album.id}/search",
                        data={"artist": "Artist", "title": "Title"},
                        headers={"HX-Request": "true"},
                    )
                )
                try:
                    await asyncio.wait_for(entered.wait(), 5)
                    assert await asyncio.wait_for(runner.jobs.io.run(lambda: 42), 5) == 42
                    if outcome == "cancel":
                        request.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await request
                        await asyncio.wait_for(cancelled.wait(), 5)
                    else:
                        release.set()
                        response = await asyncio.wait_for(request, 5)
                        assert response.status_code == 200
                        if outcome == "failure":
                            assert "MB search failed" in response.text
                        else:
                            assert "Found release" in response.text
                            assert "12" in response.text
                finally:
                    release.set()
                    await asyncio.gather(request, return_exceptions=True)

    asyncio.run(run())


def test_native_search_and_url_apis_preserve_exact_queries_and_shapes(monkeypatch):
    async def run():
        asked = []

        async def respond(request):
            asked.append(request)
            if "/discid/" in request.url.path:
                return httpx.Response(404)
            if request.url.path.endswith("/url"):
                return httpx.Response(
                    200,
                    json={
                        "id": "url",
                        "resource": "https://artist.bandcamp.com/album/a",
                        "relations": [
                            {
                                "type": "purchase for download",
                                "target-type": "release",
                                "release": {"id": "release", "title": "Found"},
                            },
                        ],
                    },
                )
            if request.url.path.endswith("/artist"):
                return httpx.Response(
                    200,
                    json={"count": 1, "offset": 0, "artists": [{"id": "artist", "name": "Found"}]},
                )
            return httpx.Response(
                200,
                json={
                    "count": 15,
                    "offset": 0,
                    "releases": [{"id": "release", "title": "Found", "track-count": 10}],
                },
            )

        transport = mb_client.Client(USER_AGENT, transport=httpx.MockTransport(respond))
        monkeypatch.setattr(transport, "_pace", AsyncMock())
        async with running(transport):
            assert await mb_search.search_disc_id_async("disc") == ([], 0)
            releases, total = await mb_search.search_releases_async("Artist", "Title")
            assert total == 15 and releases[0]["track_count"] == 10
            artists, total = await mb_search.search_artists_async("Found")
            assert total == 1 and artists[0]["name"] == "Found"
            assert await mb_lookup.lookup_by_bandcamp_url_async(
                "https://artist.bandcamp.com/album/a"
            ) == ["release"]
        assert asked[0].url.params["cdstubs"] == "no"
        assert "toc" not in asked[0].url.params
        assert asked[1].url.params["query"] == 'artist:"Artist" AND release:"Title"'
        assert asked[2].url.params["query"] == 'artist:"Found" OR alias:"Found"'

    asyncio.run(run())


def test_url_candidates_keep_total_when_one_release_is_unavailable(monkeypatch):
    monkeypatch.setattr(
        mb_lookup, "lookup_by_bandcamp_url_async", AsyncMock(return_value=["first", "missing"])
    )
    fetch = AsyncMock(side_effect=[{"id": "first", "title": "Found"}, mb_lookup.MBError("gone")])
    monkeypatch.setattr(mb_cache, "fetch_release_async", fetch)

    async def run():
        jobs = background.Jobs()
        try:
            rows, total = await mb_lookup.candidate_summaries_for_url_async(
                "https://artist.bandcamp.com/album/a", jobs.store
            )
            assert [r["id"] for r in rows] == ["first"]
            assert total == 2  # The partial page must never imply one unique match.
            assert fetch.await_count == 2
            assert all(call.kwargs["max_age"] == mb_cache.FRESH for call in fetch.await_args_list)
        finally:
            await jobs.close()

    asyncio.run(run())


def test_confirm_rechecks_cache_after_preparation_before_writing(client, cfg, monkeypatch):
    root, release, *_ = _confirmation_setup(cfg, monkeypatch, old_mbid=None)
    aid = _id_for(cfg, root)
    fields = _confirmation_fields(client.get(f"/assignments/{aid}").text)
    before = {p: p.read_bytes() for p in root.iterdir() if p.is_file()}
    prepared = threading.Event()
    resume = asyncio.Event()
    original = retag.prepare_tagging_async

    async def hold(*args, **kwargs):
        result = await original(*args, **kwargs)
        if album_writes.executing():
            prepared.set()
            await asyncio.wait_for(resume.wait(), 5)
        return result

    monkeypatch.setattr(retag, "prepare_tagging_async", hold)
    response = client.post(f"/confirm/{aid}", data=fields)
    try:
        assert "confirmation-applied" in response.headers.get("HX-Trigger", "")
        assert prepared.wait(5)
        newer = deepcopy(release)
        newer["title"] = "Changed after preparation"
        activity_store.store_release(newer["id"], mb_cache._key(mb_lookup.RELEASE_INCLUDES), newer)
    finally:
        client.portal.call(resume.set)
        finish_writes(client.app)
    assert {p: p.read_bytes() for p in before} == before
    assert any(e.message.startswith("Not matched") for e in activity.recent())
