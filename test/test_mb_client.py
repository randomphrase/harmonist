"""Exercise the real pinned SDK through an offline HTTP boundary (#26).

Pure async/transport tests see pacing and cancellation; module-level lookup
stubs cannot. Lifespan integration additionally proves sync jobs can drain.
"""

import asyncio
from contextlib import asynccontextmanager
from itertools import pairwise
from unittest.mock import AsyncMock

import httpx
import pytest

from harmonist import mb_client, mb_lookup, mb_search

USER_AGENT = "Harmonist/1.35 ( test@example.org )"


@asynccontextmanager
async def running(client):
    await client.start()
    with mb_client.using(client):
        try:
            yield client
        finally:
            await client.close()


def controlled_clock(monkeypatch):
    """Give the running loop a clock that only sleeping moves, and return it.

    A stall between a request's admission and a test's stamp then cannot shorten
    the measured gap, while a request that skips its wait shows as a gap under a
    second. Overlapping sleeps end at their own deadlines.
    """
    now = 0.0
    yield_once = asyncio.sleep

    async def sleep(delay):
        nonlocal now
        deadline = now + delay
        await yield_once(0)
        now = max(now, deadline)

    monkeypatch.setattr(asyncio.get_running_loop(), "time", lambda: now)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    return lambda: now


def test_sync_async_redirects_and_retries_share_one_request_budget(monkeypatch):
    async def run():
        clock = controlled_clock(monkeypatch)
        attempts = []
        redirected = 0

        async def respond(request):
            nonlocal redirected
            attempts.append((clock(), request))
            if request.url.path.endswith("/old"):
                return httpx.Response(301, headers={"Location": "/ws/2/release/new?fmt=json"})
            if request.url.path.endswith("/new"):
                redirected += 1
                if redirected == 1:
                    return httpx.Response(503, headers={"Retry-After": "0"})
            return httpx.Response(200, json={"id": "new", "name": "Artist", "title": "Release"})

        client = mb_client.Client(USER_AGENT, transport=httpx.MockTransport(respond))
        async with running(client):
            release, artist = await asyncio.gather(
                asyncio.to_thread(mb_lookup.fetch_release, "old"),
                mb_lookup.fetch_artist_async("artist"),
            )
            assert release["id"] == "new" and artist["id"] == "new"
            assert len(attempts) == 5  # original, redirect, retry original/redirect, artist
            assert all(b[0] - a[0] >= 1 for a, b in pairwise(attempts))
            for _, request in attempts:
                assert request.headers["User-Agent"] == USER_AGENT
                assert request.headers["Accept"] == "application/json"
            asked = next(
                r.url.params["inc"].split("+") for _, r in attempts if r.url.path.endswith("/old")
            )
            assert set(asked) == set(mb_lookup.RELEASE_INCLUDES)
            sdk = client._sdk
        assert sdk._client.is_closed

    asyncio.run(run())


def test_cancelled_http_wait_stops_immediately_and_the_next_request_can_run(monkeypatch):
    async def run():
        entered, cancelled = asyncio.Event(), asyncio.Event()
        calls = []

        async def respond(request):
            calls.append(request)
            if len(calls) == 1:
                entered.set()
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()
            return httpx.Response(200, json={"id": "second"})

        client = mb_client.Client(USER_AGENT, transport=httpx.MockTransport(respond))
        async with running(client):
            task = asyncio.create_task(mb_lookup.fetch_artist_async("first"))
            await asyncio.wait_for(entered.wait(), 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
            assert cancelled.is_set()
            assert (await mb_lookup.fetch_artist_async("second"))["id"] == "second"
            assert len(calls) == 2

    asyncio.run(run())


def test_cancelled_admission_spends_no_request_and_shutdown_cancels_active_read():
    async def run():
        entered, stopped = asyncio.Event(), asyncio.Event()
        calls = []

        async def respond(request):
            calls.append(request)
            entered.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        client = mb_client.Client(USER_AGENT, transport=httpx.MockTransport(respond))
        async with running(client):
            first = asyncio.create_task(mb_lookup.fetch_artist_async("first"))
            await asyncio.wait_for(entered.wait(), 2)
            waiting = asyncio.Event()

            async def second():
                waiting.set()
                return await mb_lookup.fetch_artist_async("second")

            queued = asyncio.create_task(second())
            await asyncio.wait_for(waiting.wait(), 2)
            queued.cancel()
            with pytest.raises(asyncio.CancelledError):
                await queued
            await client.close()
            with pytest.raises(asyncio.CancelledError):
                await first
            assert stopped.is_set() and len(calls) == 1

    asyncio.run(run())


@pytest.mark.parametrize("status", [404, 500, 429, 503])
def test_typed_failures_and_bounded_attempts(monkeypatch, status):
    async def run():
        requests = []

        async def respond(request):
            requests.append(request)
            return httpx.Response(status, headers={"Retry-After": "0"}, text="provider 404 text")

        client = mb_client.Client(USER_AGENT, transport=httpx.MockTransport(respond))
        monkeypatch.setattr(client, "_pace", AsyncMock())  # pacing is exercised above
        async with running(client):
            error = mb_lookup.ArtistNotFoundError if status == 404 else mb_lookup.MBError
            with pytest.raises(error) as failure:
                await mb_lookup.fetch_artist_async("artist")
            if status != 404:
                assert not isinstance(failure.value, mb_lookup.ArtistNotFoundError)
            assert len(requests) == (3 if status in {429, 503} else 1)

    asyncio.run(run())


def test_retry_after_is_bounded_by_the_whole_operation_deadline(monkeypatch):
    async def run():
        loop = asyncio.get_running_loop()
        now = loop.time
        offset = 0.0
        monkeypatch.setattr(loop, "time", lambda: now() + offset)
        entered = asyncio.Event()
        calls = []

        async def respond(request):
            calls.append(request)
            entered.set()
            return httpx.Response(503, headers={"Retry-After": "86400"})

        async with running(mb_client.Client(USER_AGENT, transport=httpx.MockTransport(respond))):
            task = asyncio.create_task(mb_lookup.fetch_artist_async("artist"))
            await asyncio.wait_for(entered.wait(), 2)
            offset = 61
            with pytest.raises(mb_lookup.MBError, match="deadline"):
                await asyncio.wait_for(task, 2)
            assert len(calls) == 1

    asyncio.run(run())


def test_sync_bridge_refuses_to_block_the_owning_loop():
    async def run():
        async with running(mb_client.Client(USER_AGENT)):
            with pytest.raises(RuntimeError, match="async MusicBrainz API"):
                mb_lookup.fetch_release("release")

    asyncio.run(run())


def test_settings_update_keeps_client_budget_and_environment_cannot_change_endpoint(monkeypatch):
    monkeypatch.setenv("MUSICBRAINZPY_BASE_URL", "https://wrong.example/")
    monkeypatch.setenv("MUSICBRAINZPY_USERNAME", "unexpected")
    monkeypatch.setenv("MUSICBRAINZPY_PASSWORD", "unexpected")

    async def run():
        clock = controlled_clock(monkeypatch)
        requests = []

        async def respond(request):
            requests.append((clock(), request))
            return httpx.Response(200, json={"id": "artist"})

        client = mb_client.Client(USER_AGENT, transport=httpx.MockTransport(respond))
        async with running(client):
            await mb_lookup.fetch_artist_async("artist")
            mb_lookup.configure("Updated/2 ( test@example.org )")
            await mb_lookup.fetch_artist_async("artist")
        assert requests[1][0] - requests[0][0] >= 1
        assert requests[1][1].headers["User-Agent"] == "Updated/2 ( test@example.org )"
        assert all(
            r.url.host == "musicbrainz.org" and "Authorization" not in r.headers
            for _, r in requests
        )

    asyncio.run(run())


def test_disc_id_is_exact_and_search_keeps_total_for_truncated_answers(monkeypatch):
    async def run():
        requests = []

        async def respond(request):
            requests.append(request)
            if "/discid/" in request.url.path:
                return httpx.Response(404)
            return httpx.Response(
                200,
                json={
                    "count": 15,
                    "offset": 0,
                    "releases": [{"id": "release", "title": "Title", "track-count": 10}],
                },
            )

        client = mb_client.Client(USER_AGENT, transport=httpx.MockTransport(respond))
        monkeypatch.setattr(client, "_pace", AsyncMock())
        async with running(client):
            assert await asyncio.to_thread(mb_search.search_disc_id, "disc") == ([], 0)
            results, total = await asyncio.to_thread(mb_search.search_releases, "Artist", "Title")
            assert total == 15 and results[0]["track_count"] == 10
        assert len(requests) == 2
        assert requests[0].url.params["cdstubs"] == "no"
        assert "toc" not in requests[0].url.params

    asyncio.run(run())


def test_url_group_and_disc_answers_reach_existing_consumers(monkeypatch):
    async def run():
        requests = []
        release = {
            "id": "release",
            "title": "Title",
            "artist-credit": [
                {
                    "name": "Artist",
                    "artist": {"id": "artist", "name": "Artist", "sort-name": "Artist"},
                }
            ],
            "media": [{"position": 1, "format": "CD", "track-count": 10}],
            "relations": [
                {
                    "target-type": "url",
                    "type": "purchase for download",
                    "url": {"id": "url", "resource": "https://artist.bandcamp.com/album/title"},
                }
            ],
        }

        async def respond(request):
            requests.append(request)
            if request.url.path.endswith("/url"):
                return httpx.Response(
                    200,
                    json={
                        "id": "url",
                        "relations": [
                            {
                                "target-type": "release",
                                "type": "purchase for download",
                                "release": release,
                            }
                        ],
                    },
                )
            return httpx.Response(200, json={"releases": [release], "release-count": 12})

        client = mb_client.Client(USER_AGENT, transport=httpx.MockTransport(respond))
        monkeypatch.setattr(client, "_pace", AsyncMock())
        async with running(client):
            assert await asyncio.to_thread(
                mb_lookup.lookup_by_bandcamp_url, "https://artist.bandcamp.com/album/title"
            ) == ["release"]
            assert await asyncio.to_thread(mb_lookup.browse_release_group_releases, "group") == [
                ("release", ["https://artist.bandcamp.com/album/title"])
            ]
            editions, total = await asyncio.to_thread(
                mb_lookup.browse_release_group_editions, "group"
            )
            assert total == 12 and editions[0]["id"] == "release"
            discs, count = await asyncio.to_thread(mb_search.search_disc_id, "disc")
            assert count == 1 and discs[0]["track_count"] == 10
            assert discs[0]["artist"] == "Artist"
        assert len(requests) == 4
        assert requests[1].url.params["release-group"] == "group"
        assert requests[1].url.params["limit"] == "100"

    asyncio.run(run())
