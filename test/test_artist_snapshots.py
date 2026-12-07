"""Published artist evidence must not queue behind filesystem work (#1117)."""

import asyncio
import threading
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import Request

from harmonist import gardener, mb_lookup
from harmonist.artist_updates import News
from harmonist.async_workers import Workers
from harmonist.config import GardenerConfig
from harmonist.formats.owned import Significance
from harmonist.web import artist_work, main
from test.test_artist_identify import CAROL, CAROL_MB, identify
from test.test_artist_update_page import carol, stale
from test.test_artist_web import ALICE, artist_client

__all__ = ["artist_client", "carol", "identify"]


@asynccontextmanager
async def occupied(pool):
    """Hold the sole worker until the caller has observed its async result."""
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()

    def hold():
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(15), "the artist read did not release the file worker"

    held = asyncio.create_task(pool.run(hold))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        yield
    finally:
        release.set()
        await held


@pytest.mark.parametrize("reading", ["due", "observe"])
def test_published_artist_reads_finish_with_the_file_pool_busy(carol, monkeypatch, reading):
    client, _path, _file, _lookup = carol
    runner = client.app.state.scan_runner
    runner.refresh_now()
    monkeypatch.setattr(runner, "is_engaged", lambda: True)
    scan = Mock(wraps=runner.scan_nfos_now)
    monkeypatch.setattr(runner, "scan_nfos_now", scan)
    stale(CAROL)
    fetch = AsyncMock(return_value={**CAROL_MB, "name": "Caroline"})
    monkeypatch.setattr(mb_lookup, "fetch_artist_async", fetch)

    async def run():
        work = artist_work.ArtistWork()
        await work.io.close()
        work.io = Workers(1, "held-artist-files")
        try:
            async with occupied(work.io):
                if reading == "due":
                    request = Request({"type": "http", "app": client.app})
                    assert (
                        await asyncio.wait_for(main._artist_due(request, CAROL, work), 5) == CAROL
                    )
                else:
                    read, looked, news = await asyncio.wait_for(
                        main._observe_artist(
                            work,
                            CAROL,
                            runner,
                            asking=main._asking(client.app.state.cfg),
                            deadline=asyncio.get_running_loop().time() + 10,
                            ask=False,
                        ),
                        5,
                    )
                    assert read.payload["name"] == "Caroline"
                    assert looked is None
                    assert news == News(CAROL, "Carol", Significance.IDENTITY)
        finally:
            await work.close()

    asyncio.run(run())
    assert fetch.await_count == (1 if reading == "observe" else 0)
    scan.assert_not_called()


def test_scheduled_check_gets_published_candidates_with_its_file_pool_busy(carol, monkeypatch):
    client, _path, _file, _lookup = carol
    runner = client.app.state.scan_runner
    runner.refresh_now()
    monkeypatch.setattr(runner, "is_engaged", lambda: True)
    client.app.state.cfg.gardener = GardenerConfig(level="review")

    async def run():
        work = artist_work.ArtistWork()
        client.app.state.artist_work = work
        runner.jobs.attach_loop()
        await runner.jobs.io.close()
        runner.jobs.io = Workers(1, "held-background-files")
        entered = asyncio.Event()
        candidates = []

        async def sweep(albums, *, artists, **kwargs):
            candidates.append(artists.ids)
            entered.set()

        monkeypatch.setattr(gardener, "sweep", sweep)
        try:
            async with occupied(runner.jobs.io):
                assert (
                    main._update_check_if_idle(
                        client.app,
                        client.app.state.sync_runner,
                        client.app.state.reconcile_runner,
                        runner,
                    )
                    is None
                )
                await asyncio.wait_for(entered.wait(), 5)
                assert candidates == [frozenset({ALICE, CAROL})]
        finally:
            await runner.jobs.close()
            await work.close()
            del client.app.state.artist_work

    asyncio.run(run())


@pytest.mark.parametrize("engaged", [False, True])
@pytest.mark.parametrize("reading", ["due", "check"])
def test_artist_reads_scan_off_loop_only_without_a_published_owner(
    carol, monkeypatch, engaged, reading
):
    client, _path, _file, _lookup = carol
    runner = client.app.state.scan_runner
    # A live owner's empty initial snapshot is authoritative until its first
    # publication; it must not cause an opportunistic scan on a slow NAS.
    assert not runner.has_completed()
    monkeypatch.setattr(runner, "is_engaged", lambda: engaged)
    scan = runner.scan_nfos_now
    threads = []
    stale(CAROL)

    def scan_in_worker():
        threads.append(threading.get_ident())
        assert threading.get_ident() != threading.main_thread().ident
        return scan()

    monkeypatch.setattr(runner, "scan_nfos_now", scan_in_worker)

    async def run():
        work = artist_work.ArtistWork()
        try:
            if reading == "due":
                request = Request({"type": "http", "app": client.app})
                assert await main._artist_due(request, CAROL, work) == (None if engaged else CAROL)
            else:
                check = await main._artist_check(work, runner, main._asking(client.app.state.cfg))
                assert check.ids == (frozenset() if engaged else frozenset({ALICE, CAROL}))
        finally:
            await runner.jobs.close()
            await work.close()

    asyncio.run(run())
    assert len(threads) == (0 if engaged else 1)


def test_startup_taking_ownership_supersedes_a_queued_fallback(carol, monkeypatch):
    client, _path, _file, _lookup = carol
    runner = client.app.state.scan_runner
    scan = Mock(wraps=runner.scan_nfos_now)
    monkeypatch.setattr(runner, "scan_nfos_now", scan)

    async def run():
        work = artist_work.ArtistWork()
        await work.io.close()
        work.io = Workers(1, "held-artist-files")
        waiting = asyncio.Event()

        def unengaged():
            waiting.set()
            return False

        monkeypatch.setattr(runner, "is_engaged", unengaged)
        try:
            async with occupied(work.io):
                request = Request({"type": "http", "app": client.app})
                reading = asyncio.create_task(main._artist_due(request, CAROL, work))
                await asyncio.wait_for(waiting.wait(), 5)
                monkeypatch.setattr(runner, "is_engaged", lambda: True)
            assert await asyncio.wait_for(reading, 5) is None
        finally:
            await work.close()

    asyncio.run(run())
    scan.assert_not_called()
