"""Settings status reads are awaitable and distinguish unavailable history."""

import asyncio
import logging
import sqlite3
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from harmonist import activity_store, background, gardener, mb_lookup
from harmonist.config import GardenerConfig
from test.test_gardener import _forget_what_was_asked, _inc, _release, _store, _tagged
from test.test_web import _post_settings, _update_status_line, cfg, client

__all__ = ["_forget_what_was_asked", "cfg", "client"]


def _seed(client, cfg, monkeypatch):
    activity_store.init(cfg.paths.config_dir / "activity.db")
    album = _tagged(cfg.paths.music_dir, _release())
    _store(_release())
    client.app.state.cfg = cfg.model_copy(update={"gardener": GardenerConfig(level="review")})
    monkeypatch.setattr(client.app.state.scan_runner, "albums", lambda: [album])
    return album


@pytest.mark.parametrize("render", ["page", "poll", "saved", "rejected"])
def test_unavailable_status_keeps_settings_usable_and_recovers(
    client, cfg, monkeypatch, caplog, render
):
    _seed(client, cfg, monkeypatch)
    unavailable = threading.Event()
    unavailable.set()
    opened = activity_store.open_async_connection

    def authorize(action, table, column, database, trigger):
        if unavailable.is_set() and action == sqlite3.SQLITE_READ and column == "fetched_at":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def connect():
        conn = opened()
        conn.set_authorizer(authorize)
        return conn

    monkeypatch.setattr(activity_store, "open_async_connection", connect)
    conn = activity_store._ensure()
    conn.set_authorizer(authorize)
    fetch = AsyncMock()
    sync_fetch = Mock()
    monkeypatch.setattr(mb_lookup, "fetch_release_async", fetch)
    monkeypatch.setattr(mb_lookup, "fetch_release", sync_fetch)
    try:
        if render in {"saved", "rejected"}:
            response = _post_settings(
                client,
                gardener_level="review",
                download_format="invalid" if render == "rejected" else "flac",
            )
            assert ("Couldn't save" if render == "rejected" else "Settings saved") in response.text
            assert (cfg.paths.config_dir / "harmonist.toml").exists() == (render == "saved")
        else:
            response = client.get("/settings" if render == "page" else "/settings/update-check")
        assert response.status_code == 200
        line = _update_status_line(response.text)
        assert "status unavailable" in line.text
        assert "albums checked" not in line.text
        assert line["hx-get"] == "/settings/update-check"
        assert line["hx-trigger"] == "every 60s"
        assert any(r.levelno == logging.ERROR and r.exc_info for r in caplog.records)

        unavailable.clear()
        line = _update_status_line(client.get("/settings/update-check").text)
        assert "1 of 1 albums checked" in line.text
        assert "status unavailable" not in line.text
        fetch.assert_not_called()
        sync_fetch.assert_not_called()
    finally:
        unavailable.clear()
        conn.set_authorizer(None)


def test_status_poll_finishes_while_file_worker_and_sync_database_lock_are_busy(
    client, cfg, monkeypatch
):
    _seed(client, cfg, monkeypatch)

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        client.app.state.scan_runner.jobs = jobs
        await jobs.store.cached_release("rel-aaa", _inc())
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()

        def occupy():
            with activity_store._LOCK:
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(10), "test did not release the file worker"

        worker = asyncio.create_task(jobs.io.run(occupy))
        await asyncio.wait_for(entered.wait(), 5)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=client.app), base_url="http://testserver"
        ) as http:
            request = asyncio.create_task(http.get("/settings/update-check"))
            try:
                done, _ = await asyncio.wait({request}, timeout=2)
                assert request in done, "the status poll waited for a file worker or sync SQLite"
                response = request.result()
                assert response.status_code == 200
                assert "1 of 1 albums checked" in _update_status_line(response.text).text
                assert not worker.done()
            finally:
                release.set()
                await asyncio.wait_for(asyncio.gather(worker, request), 5)
                await jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize("memory", [False, True])
def test_status_uses_live_timestamps_counts_albums_and_honours_merge_cooldown(
    client, cfg, monkeypatch, memory
):
    album = _seed(client, cfg, monkeypatch)
    if memory:
        activity_store.init_memory()
    now = datetime.now(UTC)
    merged = replace(album, sidecar=replace(album.sidecar, mb_release_id="merged"))
    unmatched = replace(album, sidecar=None)
    monkeypatch.setattr(
        client.app.state.scan_runner, "albums", lambda: [album, album, merged, unmatched]
    )
    gardener._asked["merged"] = now
    # One release with two albums, plus a merged ID with an in-memory cooldown.
    _store(_release(), age=gardener.RECHECK_AFTER + timedelta(days=1))
    line = _update_status_line(client.get("/settings/update-check").text)
    assert "1 of 3 albums checked" in line.text and "2 waiting" in line.text
    _store(_release())
    line = _update_status_line(client.get("/settings/update-check").text)
    assert "3 of 3 albums checked" in line.text
    assert "waiting" not in line.text


@pytest.mark.parametrize("cancel", [False, True])
def test_status_query_stays_owned_through_request_cancellation_and_shutdown(
    client, cfg, monkeypatch, cancel
):
    _seed(client, cfg, monkeypatch)

    async def run():
        jobs = client.app.state.scan_runner.jobs
        jobs.attach_loop()
        await jobs.store.cached_release("rel-aaa", _inc())
        conn = jobs.store._db._connection
        assert conn is not None
        loop = asyncio.get_running_loop()
        entered, closing = asyncio.Event(), asyncio.Event()
        release = threading.Event()

        def authorize(action, table, column, database, trigger):
            if action == sqlite3.SQLITE_READ and column == "fetched_at":
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(10), "test did not release the SQLite query"
            return sqlite3.SQLITE_OK

        await conn.set_authorizer(authorize)
        close = jobs.store._db.close

        async def closing_store():
            closing.set()
            await close()

        monkeypatch.setattr(jobs.store._db, "close", closing_store)
        shutdown = None
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=client.app), base_url="http://testserver"
        ) as http:
            request = asyncio.create_task(http.get("/settings/update-check"))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                # A second request proves the event loop remains responsive.
                response = await asyncio.wait_for(http.get("/scan/status"), 5)
                assert response.status_code == 200
                if cancel:
                    request.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await request
                shutdown = asyncio.create_task(jobs.close())
                await asyncio.wait_for(closing.wait(), 5)
                assert not shutdown.done()
            finally:
                release.set()
                result = await asyncio.gather(request, return_exceptions=True)
                if shutdown is not None:
                    await asyncio.wait_for(shutdown, 5)
                drained = jobs.store._db._connection is None
                await close()  # Also clean up when mutation-checking omitted shutdown.
        assert drained, "shutdown left the accepted status query/connection unowned"
        if not cancel:
            assert "1 of 1 albums checked" in _update_status_line(result[0].text).text

    asyncio.run(run())
