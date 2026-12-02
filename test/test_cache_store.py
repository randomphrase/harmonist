"""Provider cache ownership, shared representation and real SQLite contention."""

import asyncio
import logging
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import aiosqlite
import httpx
import pytest

from harmonist import activity_store, background, caa_async, caa_cache, mb_cache, mb_lookup
from harmonist.artist_store import ArtistStore
from harmonist.cache_store import CacheStore


def _cover():
    return activity_store.CachedCoverArt(
        fetched_at=datetime.now(UTC),
        etag='"version"',
        image_url="https://example.test/new",
        width=500,
        height=499,
        length=12345,
        mime="image/png",
        source="release-group",
        digest="new",
        replaced=activity_store.ReplacedFront("https://example.test/old", "old", 250, 249, 4321),
    )


async def _turn():
    future = asyncio.get_running_loop().create_future()
    asyncio.get_running_loop().call_soon(future.set_result, None)
    await future


@pytest.mark.parametrize("database", ["file", "memory", "memory-name", "fallback"])
def test_provider_connections_share_rows_with_sync_callers(tmp_path, database):
    path = tmp_path / "activity.db"
    if database == "fallback":
        with sqlite3.connect(path) as conn:
            conn.execute(f"PRAGMA user_version = {activity_store.SCHEMA_VERSION + 1}")
    if database == "memory":
        activity_store.init_memory()
    elif database == "memory-name":
        activity_store.init(":memory:")
    else:
        activity_store.init(path)
    cover = _cover()
    activity_store.store_release("release", "inc", {"id": "release", "title": "Before"})
    activity_store.store_cover_art("release", cover)

    async def run():
        store = CacheStore()
        try:
            assert (await store.cached_release("release", "inc")).payload["title"] == "Before"
            assert await store.cached_release("release", "different") is None
            assert await store.cached_cover_art("release") == cover
            payload = {
                "id": "release",
                "title": "Après",
                "nested": {"missing": None, "list": [1, True]},
            }
            await store.store_release("release", "inc", payload)
            assert activity_store.cached_release("release", "inc").payload == payload
            await store.store_cover_art("other", cover)
            assert activity_store.cached_cover_art("other") == cover
            negative = activity_store.CachedCoverArt(datetime.now(UTC), source="release")
            await store.store_cover_art("release", negative)
            assert activity_store.cached_cover_art("release") == negative
            activity_store.store_release("release", "inc", {"id": "release", "title": "Sync"})
            assert (await store.cached_release("release", "inc")).payload["title"] == "Sync"
        finally:
            await store.close()

    asyncio.run(run())
    if database in {"memory", "memory-name"}:
        assert not path.exists()
        activity_store.init_memory()
        assert activity_store.cached_release("release", "inc") is None
    elif database == "fallback":
        with sqlite3.connect(path) as conn:
            assert (
                conn.execute("PRAGMA user_version").fetchone()[0]
                == activity_store.SCHEMA_VERSION + 1
            )
            assert (
                conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall() == []
            )
    else:
        activity_store.init(path)
        assert activity_store.cached_release("release", "inc").payload["title"] == "Sync"
        assert activity_store.cached_cover_art("other") == cover


@pytest.mark.parametrize("memory", [True, False])
def test_cache_operations_follow_a_replaced_demo_database(tmp_path, memory):
    path = tmp_path / ".demo-activity.db"

    def reset():
        if memory:
            activity_store.init_memory()
        else:
            for old in tmp_path.glob(".demo-activity.db*"):
                old.unlink()
            activity_store.init(path)

    reset()

    async def run():
        store = CacheStore()
        try:
            await store.store_release("release", "inc", {"before": True})
            await store.store_cover_art("release", _cover())
            reset()
            assert await store.cached_release("release", "inc") is None
            assert await store.cached_cover_art("release") is None
            await store.store_release("release", "inc", {"after": True})
            await store.store_cover_art("release", _cover())
            assert activity_store.cached_release("release", "inc").payload == {"after": True}
            assert (
                activity_store.cached_cover_art("release").image_url == "https://example.test/new"
            )
        finally:
            await store.close()

    asyncio.run(run())


def test_cache_waits_leave_file_workers_free_and_shutdown_finishes_cancelled_writes(tmp_path):
    path = tmp_path / "activity.db"
    activity_store.init(path)

    async def run():
        jobs = background.Jobs(workers=1)
        loop = asyncio.get_running_loop()
        writing = asyncio.Event()
        # Open before taking SQLite's write lock. The trace observes execution,
        # before SQLite waits for the external writer to commit.
        await jobs.cache.cached_release("release", "inc")
        conn = jobs.cache._db._connection
        assert conn is not None
        await conn.set_trace_callback(
            lambda sql: loop.call_soon_threadsafe(writing.set) if "INSERT" in sql else None
        )
        external = sqlite3.connect(path, isolation_level=None)
        external.execute("BEGIN IMMEDIATE")
        first = asyncio.create_task(jobs.cache.store_release("release", "inc", {"version": 1}))
        closing = second = None
        try:
            await asyncio.wait_for(writing.wait(), 5)
            second = asyncio.create_task(jobs.cache.store_release("release", "inc", {"version": 2}))
            await _turn()
            first.cancel()
            second.cancel()
            for task in (first, second):
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert await asyncio.wait_for(jobs.io.run(lambda: "available"), 5) == "available"
            closing = asyncio.create_task(jobs.close())
            await _turn()
            assert not closing.done()
        finally:
            external.rollback()
            external.close()
            await asyncio.wait_for(closing if closing is not None else jobs.close(), 5)
        assert activity_store.cached_release("release", "inc").payload == {"version": 2}
        assert not jobs.cache._db._pending and jobs.cache._db._connection is None
        with pytest.raises(RuntimeError, match="closed"):
            await jobs.cache.cached_release("release", "inc")

    asyncio.run(run())


@pytest.mark.parametrize("store_type", [CacheStore, ArtistStore])
def test_cancelled_open_and_close_waiters_do_not_orphan_a_connection(
    tmp_path, monkeypatch, store_type
):
    activity_store.init(tmp_path / "activity.db")

    async def run():
        store = store_type()
        loop = asyncio.get_running_loop()
        entered, closed = asyncio.Event(), asyncio.Event()
        release = threading.Event()
        open_connection = activity_store.open_async_connection
        close_connection = aiosqlite.Connection.close
        connections = []

        def open_held():
            conn = open_connection()
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return conn

        async def observed_close(conn):
            await close_connection(conn)
            connections.append(conn)
            closed.set()

        monkeypatch.setattr(activity_store, "open_async_connection", open_held)
        monkeypatch.setattr(aiosqlite.Connection, "close", observed_close)
        reading = asyncio.create_task(
            store.cached_artist("artist")
            if store_type is ArtistStore
            else store.cached_release("release", "inc")
        )
        try:
            await asyncio.wait_for(entered.wait(), 5)
            reading.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reading
            closing = asyncio.create_task(store.close())
            await _turn()
            assert not closing.done()
            closing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await closing
        finally:
            release.set()
            await asyncio.wait_for(store.close(), 5)
        assert closed.is_set() and len(connections) == 1
        assert not store._db._pending and store._db._connection is None

    asyncio.run(run())


def test_native_cache_hits_do_not_need_the_busy_file_pool(tmp_path, monkeypatch):
    activity_store.init(tmp_path / "activity.db")
    mb_cache.configure(timedelta(days=1))
    caa_cache.configure(timedelta(days=1))
    activity_store.store_release(
        "release", mb_cache._key(mb_lookup.RELEASE_INCLUDES), {"id": "release"}
    )
    activity_store.store_release("release", caa_cache._listing_key("release"), {"images": []})
    fetch = AsyncMock(side_effect=AssertionError("fresh cache asked MusicBrainz"))
    monkeypatch.setattr(mb_lookup, "fetch_release_async", fetch)
    calls = []

    async def run():
        jobs = background.Jobs(workers=1)
        loop = asyncio.get_running_loop()
        busy = asyncio.Event()
        release = threading.Event()

        def hold():
            loop.call_soon_threadsafe(busy.set)
            assert release.wait(15)

        def http(request):
            calls.append(request)
            raise AssertionError("fresh cache asked the archive")

        archive = caa_async.Archive(
            jobs, http=httpx.AsyncClient(transport=httpx.MockTransport(http))
        )
        held = asyncio.create_task(jobs.io.run(hold))
        try:
            await asyncio.wait_for(busy.wait(), 5)
            assert await asyncio.wait_for(
                mb_cache.fetch_release_async("release", jobs.cache), 5
            ) == {"id": "release"}
            assert await asyncio.wait_for(archive.listing("release", "release"), 5) == []
            assert fetch.await_count == 0 and calls == []
        finally:
            release.set()
            await held
            await jobs.close()
            await archive.close()

    asyncio.run(run())


def test_cache_connection_failures_are_loud_and_preserve_live_fetches(
    tmp_path, monkeypatch, caplog
):
    activity_store.init(tmp_path / "activity.db")
    fetch = AsyncMock(return_value={"id": "canonical"})
    monkeypatch.setattr(mb_lookup, "fetch_release_async", fetch)

    def unavailable():
        raise sqlite3.OperationalError("cannot open cache")

    monkeypatch.setattr(activity_store, "open_async_connection", unavailable)

    async def run():
        store = CacheStore()
        try:
            assert await mb_cache.fetch_release_async("old", store) == {"id": "canonical"}
            assert await store.cached_cover_art("canonical") is None
            await store.store_cover_art("canonical", _cover())
        finally:
            await store.close()

    asyncio.run(run())
    assert fetch.await_count == 1
    assert (
        activity_store.cached_release("canonical", mb_cache._key(mb_lookup.RELEASE_INCLUDES))
        is None
    )
    failures = [r for r in caplog.records if r.name == "harmonist.cache_store"]
    assert len(failures) == 4
    assert all(
        r.levelno == logging.ERROR and r.exc_info and getattr(r, "_activity", False)
        for r in failures
    )


@pytest.mark.parametrize("store_type", [CacheStore, ArtistStore])
def test_cancelled_cache_failure_is_still_reported(tmp_path, monkeypatch, caplog, store_type):
    activity_store.init(tmp_path / "activity.db")

    async def run():
        store = store_type()
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()

        def unavailable():
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            raise sqlite3.OperationalError("cache open failed after cancellation")

        monkeypatch.setattr(activity_store, "open_async_connection", unavailable)
        reading = asyncio.create_task(
            store.cached_artist("artist")
            if store_type is ArtistStore
            else store.cached_release("release", "inc")
        )
        try:
            await asyncio.wait_for(entered.wait(), 5)
            reading.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reading
        finally:
            release.set()
            await asyncio.wait_for(store.close(), 5)
        assert not store._db._pending

    asyncio.run(run())
    assert any(
        "abandoned database operation failed" in r.message
        and r.exc_info
        and "cache open failed after cancellation" in str(r.exc_info[1])
        for r in caplog.records
    )
