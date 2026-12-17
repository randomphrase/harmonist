"""Async artist observations retain history evidence without borrowing file workers."""

import asyncio
import logging
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from harmonist import (
    activity,
    activity_store,
    artist_nfo,
    audit,
    mb_cache,
    mb_lookup,
    nfo_history,
    wikimedia,
)
from harmonist.artist_store import ArtistStore
from harmonist.async_workers import Workers
from harmonist.web import artist_work, main
from test.test_artist_biography_updates import RELINKED
from test.test_artist_identify import CAROL, identify
from test.test_artist_update_page import carol
from test.test_artist_web import artist_client

__all__ = ["artist_client", "carol", "identify"]

TEXT = "A biography with provenance."
CREDIT = nfo_history.Credit("https://example.test/artist", "7", "Q123")


def recorded(before="old", after="artist", revision="7"):
    with activity_store.action():
        event = audit.record("nfo.write", artist_id=after, file="Artist/artist.nfo")
        assert event is not None
        assert CREDIT.item is not None
        assert activity_store.record_nfo_changes(
            event,
            file="Artist/artist.nfo",
            key_before=before,
            changes={"biography": [None, TEXT]},
            sources={"biography": {"url": CREDIT.url, "revision": revision, "item": CREDIT.item}},
        )
        activity.record("Identified", artist_id=after, artist_label="Artist")


@pytest.mark.parametrize("memory", [False, True])
def test_async_provenance_follows_history_keys_limits_and_demo_reset(tmp_path, memory):
    path = tmp_path / "activity.db"

    def reset():
        if memory:
            activity_store.init_memory()
        else:
            for old in tmp_path.glob("activity.db*"):
                old.unlink()
            activity_store.init(path)

    reset()
    recorded(revision="6")
    recorded()
    recorded("unrelated", "someone-else", "99")

    async def run():
        store = ArtistStore()
        try:
            for key in ("old", "artist"):
                assert await store.biography_credit(key, f"  {TEXT}  ") == CREDIT
                assert await store.biography_credit(key, TEXT) == nfo_history.biography_credit(
                    key, TEXT
                )
            assert await store.biography_credit("artist", "Edited by its owner") is None
            assert await store.biography_credit("unknown", TEXT) is None
            # Provenance uses the page's same 200-event history window, which
            # includes Activity entries as well as the audit rows with detail.
            for _ in range(200):
                activity.record("Refreshed", artist_id="artist")
            assert nfo_history.biography_credit("artist", TEXT) is None
            assert await store.biography_credit("artist", TEXT) is None
            reset()
            assert await store.biography_credit("old", TEXT) is None
            recorded(revision="8")
            assert await store.biography_credit("old", TEXT) == nfo_history.Credit(
                CREDIT.url, "8", CREDIT.item
            )
        finally:
            await store.close()

    asyncio.run(run())


def test_baselines_and_freshness_finish_with_the_file_pool_busy(tmp_path, monkeypatch):
    activity_store.init(tmp_path / "activity.db")
    mb_cache.configure(timedelta(days=1))
    activity_store.store_artist("artist", {"id": "artist", "name": "Artist"})
    activity_store.store_artist_biography("artist", {"status": "found", "text": TEXT})
    activity_store.store_artist_picture("artist", {"status": "missing"})
    recorded()
    profile = artist_nfo.Profile(
        path=tmp_path / "artist.nfo",
        mbid="artist",
        name="Artist",
        sort_name="",
        biography_digest=artist_nfo.biography_digest(TEXT),
        facts=(),
        image_ref="",
        modified_ns=0,
        held=(),
    )
    fetch = AsyncMock(side_effect=AssertionError("a baseline read asked a provider"))
    monkeypatch.setattr(mb_lookup, "fetch_artist_async", fetch)
    expected = activity_store.cached_artist("artist")

    async def run():
        work = artist_work.ArtistWork()
        await work.store.cached_artist("artist")
        await work.io.close()
        work.io = Workers(1, "held-artist-files")
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()

        def hold():
            # A synchronous writer also owns the legacy connection lock. An
            # async read must use its own connection, not call the sync API on
            # the event loop or wait for this file worker to become available.
            with activity_store._LOCK:
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(15), "the baseline did not release the file worker"

        held = asyncio.create_task(work.io.run(hold))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            before, credits = await asyncio.wait_for(
                main._baseline(work.store, "artist", [profile]), 5
            )
            assert before == expected
            assert before.biography == {"status": "found", "text": TEXT}
            assert before.picture == {"status": "missing"}
            assert credits == {profile.path: nfo_history.CreditedBiography(TEXT, CREDIT)}
            assert not await asyncio.wait_for(mb_cache.artist_due_async("artist", work.store), 5)
            assert await asyncio.wait_for(mb_cache.artist_due_async("missing", work.store), 5)
            await work.store.store_artist(
                "artist", {"id": "artist"}, fetched_at=datetime.now(UTC) - timedelta(days=2)
            )
            assert await asyncio.wait_for(mb_cache.artist_due_async("artist", work.store), 5)
            assert fetch.await_count == 0
        finally:
            release.set()
            try:
                await held
            finally:
                await work.close()

    asyncio.run(run())


def test_unavailable_async_provenance_cannot_authorize_biography_replacement(
    carol, monkeypatch, caplog
):
    client, path, _file, _lookup = carol
    nfo_history.write(
        path,
        root=client.app.state.cfg.paths.music_dir,
        expected=path.read_bytes(),
        wanted={"biography": TEXT},
        credits={"biography": CREDIT},
    )
    runner = client.app.state.scan_runner
    runner.refresh_now()
    monkeypatch.setattr(runner, "is_engaged", lambda: True)
    fetch = AsyncMock(return_value=RELINKED)
    biography = AsyncMock(side_effect=AssertionError("unproven biography was replaced"))
    monkeypatch.setattr(mb_lookup, "fetch_artist_async", fetch)
    monkeypatch.setattr(wikimedia, "biography", biography)

    async def run():
        work = artist_work.ArtistWork()
        try:
            await work.store.cached_artist(CAROL)
            conn = work.store._db._connection
            # Break only the async connection's provenance query; the sync
            # history remains intact and proves this is not a missing record.
            async with conn.execute("CREATE TEMP TABLE nfo_changes (unreadable TEXT)"):
                pass
            assert nfo_history.biography_credit(CAROL, TEXT) == CREDIT
            with pytest.raises(activity_store.StoreUnavailableError):
                await work.store.biography_credit(CAROL, TEXT)
            _read, looked, news = await main._observe_artist(
                work,
                CAROL,
                runner,
                asking=main._asking(client.app.state.cfg),
                deadline=asyncio.get_running_loop().time() + 5,
                ask=False,
            )
            assert looked is None and news is None
            assert fetch.await_count == 1 and biography.await_count == 0
            assert TEXT in path.read_text()
            async with conn.execute("CREATE TEMP TABLE mb_artist_cache (unreadable TEXT)"):
                pass
            with pytest.raises(activity_store.StoreUnavailableError):
                await work.store.cached_artist(CAROL)
            before, credits = await main._baseline(
                work.store, CAROL, runner.nfo_inventory().by_key[CAROL]
            )
            assert before is None and credits == {path: None}
        finally:
            await work.close()

    asyncio.run(run())
    failures = [r for r in caplog.records if r.name == "harmonist.artist_store"]
    assert failures and all(
        r.levelno == logging.ERROR and r.exc_info and r._activity for r in failures
    )


def test_artist_shutdown_drains_cancelled_writes_and_reads_behind_sqlite_contention(tmp_path):
    path = tmp_path / "activity.db"
    activity_store.init(path)

    async def run():
        work = artist_work.ArtistWork()
        await work.store.cached_artist("artist")
        writing = asyncio.Event()
        loop = asyncio.get_running_loop()
        conn = work.store._db._connection
        await conn.set_trace_callback(
            lambda sql: loop.call_soon_threadsafe(writing.set) if "INSERT" in sql else None
        )
        external = sqlite3.connect(path, isolation_level=None)
        external.execute("BEGIN IMMEDIATE")
        first = asyncio.create_task(work.store.store_artist("artist", {"version": 1}))
        closing = None
        try:
            await asyncio.wait_for(writing.wait(), 5)
            second = asyncio.create_task(work.store.store_artist("artist", {"version": 2}))
            reading = asyncio.create_task(work.store.cached_artist("artist"))
            turn = loop.create_future()
            loop.call_soon(turn.set_result, None)
            await turn
            for task in (first, second, reading):
                task.cancel()
            for task in (first, second, reading):
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert await asyncio.wait_for(work.io.run(lambda: "available"), 5) == "available"
            closing = asyncio.create_task(work.close())
            turn = loop.create_future()
            loop.call_soon(turn.set_result, None)
            await turn
            assert not closing.done()
        finally:
            external.rollback()
            external.close()
            await asyncio.wait_for(closing if closing is not None else work.close(), 5)
        assert activity_store.cached_artist("artist").payload == {"version": 2}
        assert not work.store._db._pending and work.store._db._connection is None
        with pytest.raises(RuntimeError, match="closed"):
            await work.store.cached_artist("artist")

    asyncio.run(run())
