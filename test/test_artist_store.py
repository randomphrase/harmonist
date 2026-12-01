"""The async artist path shares the durable or ephemeral store with sync writers."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from unittest.mock import AsyncMock, Mock

import pytest

from harmonist import activity_store, artist_fill, mb_cache, mb_lookup
from harmonist.artist_store import ArtistRead, ArtistStore


def receipt(mbid):
    stored = activity_store.cached_artist(mbid)
    return ArtistRead(stored.payload, (mbid,), stored.fetched_at, activity_store.generation())


@pytest.mark.parametrize("database", ["file", "memory", "memory-name", "fallback"])
def test_artist_connections_share_the_initialized_store(tmp_path, monkeypatch, database):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "activity.db"
    if database == "fallback":
        with sqlite3.connect(path) as db:
            db.execute(f"PRAGMA user_version = {activity_store.SCHEMA_VERSION + 1}")
    if database == "memory":
        activity_store.init_memory()
    elif database == "memory-name":
        activity_store.init(":memory:")
        assert not (tmp_path / ":memory:").exists()
    else:
        activity_store.init(path)
    activity_store.store_artist("artist", {"name": "Before"})
    activity_store.store_artist_biography("artist", {"status": "missing"})

    async def run():
        store = ArtistStore()
        try:
            await store.store_artist("artist", {"name": "After"})
            await store.keep_lookups(
                "artist", read=receipt("artist"), biography=None, picture={"status": "found"}
            )
            saved = activity_store.cached_artist("artist")
            assert saved is not None and saved.payload == {"name": "After"}
            assert saved.biography == {"status": "missing"}
            assert saved.picture == {"status": "found"}
            activity_store.store_artist("artist", {"name": "Sync writer"})
            conn = await store._connect()
            async with conn.execute(
                "SELECT payload FROM mb_artist_cache WHERE mbid = 'artist'"
            ) as cursor:
                row = await cursor.fetchone()
            assert row is not None and json.loads(row[0]) == {"name": "Sync writer"}
        finally:
            await store.close()

    asyncio.run(run())
    saved = activity_store.cached_artist("artist")
    assert saved is not None and saved.payload == {"name": "Sync writer"}
    if database in {"memory", "memory-name"}:
        assert not path.exists()
        activity_store.init_memory()
        assert activity_store.cached_artist("artist") is None
    elif database == "fallback":
        with sqlite3.connect(path) as db:
            assert (
                db.execute("PRAGMA user_version").fetchone()[0] == activity_store.SCHEMA_VERSION + 1
            )
            assert (
                db.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall() == []
            )
    else:
        activity_store.init(path)
        saved = activity_store.cached_artist("artist")
        assert saved is not None and saved.payload == {"name": "Sync writer"}


@pytest.mark.parametrize("database", ["memory", "same-path"])
def test_artist_writes_follow_the_store_after_a_demo_reset(tmp_path, database):
    """Reset demo replaces the store under a live runtime: later answers must
    land where the pages read, not in the orphaned one. With history kept, the
    replacement is a new file at the old one's path, as the demo's folder is
    deleted and seeded again."""
    path = tmp_path / ".demo-activity.db"

    def replace():
        if database == "memory":
            activity_store.init_memory()
        else:
            for old in tmp_path.glob(".demo-activity.db*"):
                old.unlink()
            activity_store.init(path)

    replace()

    async def run():
        store = ArtistStore()
        try:
            await store.store_artist("artist", {"name": "Before reset"})
            replace()
            assert activity_store.cached_artist("artist") is None
            await store.store_artist("artist", {"name": "After reset"})
            await store.keep_lookups(
                "artist", read=receipt("artist"), biography={"status": "missing"}, picture=None
            )
        finally:
            await store.close()

    asyncio.run(run())
    saved = activity_store.cached_artist("artist")
    assert saved is not None and saved.payload == {"name": "After reset"}
    assert saved.biography == {"status": "missing"}


def test_async_artist_fetch_is_live_and_stores_under_both_ids(tmp_path, monkeypatch):
    """A merged artist's answer is kept under the ID it carries, and under the
    one asked about, where a file still naming it finds it (#1054)."""
    activity_store.init(tmp_path / "activity.db")
    activity_store.store_artist("old", {"id": "old", "name": "Stale"})
    read = AsyncMock(return_value={"id": "merged", "name": "Live"})
    monkeypatch.setattr(mb_lookup, "fetch_artist_async", read)

    async def run():
        store = ArtistStore()
        try:
            assert (await mb_cache.fetch_artist_async("old", store)).payload == read.return_value
            merged = activity_store.cached_artist("merged")
            assert merged is not None and merged.payload == read.return_value
            previous = activity_store.cached_artist("old")
            assert previous is not None and previous.payload == read.return_value
            read.side_effect = mb_lookup.MBError("unavailable")
            with pytest.raises(mb_lookup.MBError, match="unavailable"):
                await mb_cache.fetch_artist_async("missing", store)
            assert activity_store.cached_artist("missing") is None
        finally:
            await store.close()

    asyncio.run(run())
    assert read.call_count == 2


def test_async_store_connection_failure_is_loud_and_does_not_fail_the_lookup(
    tmp_path, monkeypatch, caplog
):
    activity_store.init(tmp_path / "activity.db")
    monkeypatch.setattr(mb_lookup, "fetch_artist_async", AsyncMock(return_value={"id": "artist"}))
    monkeypatch.setattr(
        activity_store,
        "open_artist_connection",
        Mock(side_effect=sqlite3.OperationalError("locked")),
    )

    async def run():
        store = ArtistStore()
        try:
            read = await mb_cache.fetch_artist_async("artist", store)
            assert read.payload == {"id": "artist"}
            await store.keep_lookups(
                "artist", read=read, biography={"status": "missing"}, picture=None
            )
        finally:
            await store.close()

    asyncio.run(run())
    assert activity_store.cached_artist("artist") is None
    assert "artist_store store_artist(artist) failed" in caplog.text
    assert "artist_store biography lookup(artist) failed" in caplog.text


def test_queued_lookup_checks_each_merged_alias_at_the_sqlite_write(tmp_path, monkeypatch):
    """Even a synchronous fetch of the same payload supersedes old lookups.
    The check belongs in SQL, after any wait for the async connection."""
    activity_store.init(tmp_path / "activity.db")
    payload = {"id": "merged", "name": "Artist"}
    fetch = AsyncMock(return_value=payload)
    monkeypatch.setattr(mb_lookup, "fetch_artist_async", fetch)

    async def run():
        store = ArtistStore()
        queued, release = asyncio.Event(), asyncio.Event()
        read = await mb_cache.fetch_artist_async("old", store)
        fresh = artist_fill.Filled(
            biography_lookup={"status": "found", "text": "new"},
            picture_lookup={"status": "found"},
        )
        stale = artist_fill.Filled(
            biography_lookup={"status": "failed"}, picture_lookup={"status": "failed"}
        )
        connect = store._connect

        async def held():
            connection = await connect()
            queued.set()
            await release.wait()
            return connection

        monkeypatch.setattr(store, "_connect", held)
        pending = asyncio.create_task(stale.keep(read, store))
        try:
            await asyncio.wait_for(queued.wait(), 5)
            assert fresh.biography_lookup is not None and fresh.picture_lookup is not None
            for key in ("old", "merged"):
                activity_store.store_artist(key, payload)
                activity_store.store_artist_biography(key, fresh.biography_lookup)
                activity_store.store_artist_picture(key, fresh.picture_lookup)
            release.set()
            await asyncio.wait_for(pending, 5)
            for key in ("old", "merged"):
                saved = activity_store.cached_artist(key)
                assert saved.biography == fresh.biography_lookup
                assert saved.picture == fresh.picture_lookup
            # A result belonging to the current read still publishes.
            current = await mb_cache.fetch_artist_async("old", store)
            await stale.keep(current, store)
            assert activity_store.cached_artist("old").biography == stale.biography_lookup
            assert activity_store.cached_artist("merged").picture == stale.picture_lookup
        finally:
            release.set()
            await asyncio.gather(pending, return_exceptions=True)
            await store.close()

    asyncio.run(run())
    assert fetch.await_count == 2
