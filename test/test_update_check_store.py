"""Update scheduling and baselines progress independently of filesystem workers."""

import asyncio
import logging
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest

from harmonist import activity_store, background, gardener, library_titles, mb_cache, mb_lookup
from harmonist.job_store import JobStore
from harmonist.models import Album
from harmonist.transforms import TaggingChoices
from harmonist.web.scan_runner import ScanRunner
from test.test_gardener import _forget_what_was_asked, _inc, _release, _store, _tagged

__all__ = ["_forget_what_was_asked"]


@pytest.mark.parametrize("hold_at", ["scheduling", "baseline"])
def test_update_check_reaches_provider_with_file_worker_and_sync_store_busy(
    tmp_path, monkeypatch, hold_at
):
    activity_store.init(tmp_path / "activity.db")
    release = _release()
    album = _tagged(tmp_path / "music", release)
    _store(release, age=gardener.RECHECK_AFTER + timedelta(days=1))

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        loop = asyncio.get_running_loop()
        occupied, requested = asyncio.Event(), asyncio.Event()
        worker_release, network_release = threading.Event(), asyncio.Event()
        worker = None
        calls = []

        def held_worker():
            with activity_store._LOCK:
                loop.call_soon_threadsafe(occupied.set)
                assert worker_release.wait(15), "test did not release the file worker"

        async def occupy():
            nonlocal worker
            worker = asyncio.create_task(jobs.io.run(held_worker))
            await asyncio.wait_for(occupied.wait(), 5)

        async def read_artist(mbid):
            calls.append(mbid)
            if hold_at == "baseline":
                await occupy()

        async def fetch(mbid):
            calls.append(mbid)
            requested.set()
            await network_release.wait()
            return release

        monkeypatch.setattr(mb_lookup, "fetch_release_async", fetch)
        # Connection opening has its own ownership tests. Hold the legacy
        # store lock only after this connection is ready to execute queries.
        await jobs.store.cached_release("rel-aaa", _inc())
        if hold_at == "scheduling":
            await occupy()
        check = asyncio.create_task(
            gardener.sweep(
                [album],
                jobs=jobs,
                artists=gardener.Artists(frozenset({"artist-never-read"}), read_artist),
                limit=2,
            )
        )
        try:
            await asyncio.wait_for(requested.wait(), 5)
            assert calls == ["artist-never-read", "rel-aaa"]
            assert worker is not None and not worker.done()
        finally:
            worker_release.set()
            network_release.set()
            try:
                result = await asyncio.wait_for(check, 5)
                if worker is not None:
                    await asyncio.wait_for(worker, 5)
            finally:
                await jobs.close()
        assert (result.asked, result.artists_asked, result.examined) == (1, 1, 0)
        assert len(result.assessments) == 1 and not result.assessments[0].examined

    asyncio.run(run())


@pytest.mark.parametrize("memory", [False, True])
def test_scheduling_reads_only_timestamps_and_follows_database_replacement(
    tmp_path, caplog, memory
):
    stamp = datetime(2026, 1, 1, tzinfo=UTC)

    def reset():
        if memory:
            activity_store.init_memory()
        else:
            for old in tmp_path.glob("activity.db*"):
                old.unlink()
            activity_store.init(tmp_path / "activity.db")

    def seed(mbid):
        activity_store.store_release(mbid, _inc(), {"id": mbid})
        activity_store.store_release(mbid, "url-rels", {"id": mbid})
        activity_store.store_release("unrelated", "url-rels", {})
        activity_store.store_artist(mbid, {"id": mbid})
        conn = activity_store._ensure()
        conn.execute("UPDATE mb_release_cache SET fetched_at = ?", (stamp.isoformat(),))
        conn.execute("UPDATE mb_artist_cache SET fetched_at = ?", (stamp.isoformat(),))

    reset()
    seed("before-reset")

    async def run():
        store = JobStore()
        try:
            assert await mb_cache.fetch_times_async(store) == {"before-reset": stamp}
            assert await store.artist_fetch_times() == {"before-reset": stamp}
            reset()
            assert await mb_cache.fetch_times_async(store) == {}
            assert await store.artist_fetch_times() == {}
            seed("after-reset")
            activity_store.store_release("bad-release", _inc(), {})
            activity_store.store_artist("bad-artist", {})
            conn = activity_store._ensure()
            conn.execute(
                "UPDATE mb_release_cache SET fetched_at = 'broken' WHERE mbid = 'bad-release'"
            )
            conn.execute(
                "UPDATE mb_artist_cache SET fetched_at = 'broken' WHERE mbid = 'bad-artist'"
            )
            expected = activity_store.release_fetch_times(_inc())
            assert expected == {"after-reset": stamp}

            def timestamps_only(action, table, column, database, trigger):
                if action == sqlite3.SQLITE_READ and column not in {"mbid", "fetched_at", "inc"}:
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            # Deny even loading payloads, not just decoding them. The two
            # timestamp queries must work on the same rows without their blobs.
            assert store._db._connection is not None
            await store._db._connection.set_authorizer(timestamps_only)
            assert await mb_cache.fetch_times_async(store) == expected
            assert await mb_cache.fetch_times_async(store, mbids={"after-reset"}) == expected
            assert await mb_cache.fetch_times_async(store, mbids={"unchecked"}) == {}
            assert await mb_cache.fetch_times_async(store, mbids=set()) == {}
            assert await store.artist_fetch_times() == {"after-reset": stamp}
        finally:
            await store.close()

    asyncio.run(run())
    warnings = [r for r in caplog.records if "unreadable fetched_at" in r.message]
    assert {r.message.rsplit(" ", 1)[-1] for r in warnings} == {"bad-release", "bad-artist"}
    assert all(r.levelno == logging.WARNING and getattr(r, "_activity", False) for r in warnings)


def test_timestamp_query_failure_is_loud_and_keeps_the_shared_tick_budget(
    tmp_path, monkeypatch, caplog
):
    activity_store.init(tmp_path / "activity.db")
    release = _release()
    album = _tagged(tmp_path / "music", release)
    _store(release)  # Both would be fresh if scheduling could read their dates.
    activity_store.store_artist("artist", {"id": "artist"})
    fetch = AsyncMock(return_value=release)
    artist = AsyncMock()
    monkeypatch.setattr(mb_lookup, "fetch_release_async", fetch)

    async def run():
        jobs = background.Jobs()
        jobs.attach_loop()
        try:
            await jobs.store.cached_release("rel-aaa", _inc())
            conn = jobs.store._db._connection
            assert conn is not None

            def no_timestamp_queries(action, table, column, database, trigger):
                if action == sqlite3.SQLITE_READ and column == "mbid":
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            await conn.set_authorizer(no_timestamp_queries)
            result = await gardener.sweep(
                [album], jobs=jobs, artists=gardener.Artists(frozenset({"artist"}), artist), limit=1
            )
            assert (result.asked, result.artists_asked) == (1, 0)
        finally:
            await jobs.close()

    asyncio.run(run())
    assert fetch.await_count == 1 and artist.await_count == 0
    failures = [r for r in caplog.records if "fetch_times() failed" in r.message]
    assert len(failures) == 2
    assert all(
        r.levelno == logging.ERROR and r.exc_info and getattr(r, "_activity", False)
        for r in failures
    )


def test_stored_baseline_observes_release_groups_without_fetching_expired_or_missing_rows(
    tmp_path, monkeypatch
):
    activity_store.init(tmp_path / "activity.db")
    release = _release()
    first = _tagged(tmp_path, release)
    second = _tagged(tmp_path, _release(mbid="rel-bbb"), name="Another edition")
    changes = []
    library_titles.configure(lambda before, after: changes.append((before, after)))
    library_titles.reset_from([first, second])
    changes.clear()
    moved = {**release, "release-group": {"id": "other-group"}}
    _store(moved, age=timedelta(days=365))
    activity_store.store_release("urls-only", "url-rels", {"id": "urls-only"})
    fetch = AsyncMock(side_effect=AssertionError("baseline must never spend a provider request"))
    monkeypatch.setattr(mb_lookup, "fetch_release_async", fetch)

    async def run():
        store = JobStore()
        try:
            assert await mb_cache.stored_release_async("missing", store) is None
            assert await mb_cache.stored_release_async("urls-only", store) is None
            assert await mb_cache.stored_release_async("rel-aaa", store) == moved
            # Repeating an observation must not queue another library recheck.
            assert await mb_cache.stored_release_async("rel-aaa", store) == moved
        finally:
            await store.close()

    asyncio.run(run())
    members = frozenset({("rel-aaa", "other-group"), ("rel-bbb", "rg-aaa")})
    assert library_titles.choices(TaggingChoices()).library_releases == members
    assert changes == [(frozenset({("rel-aaa", "rg-aaa"), ("rel-bbb", "rg-aaa")}), members)]
    assert fetch.await_count == 0


def test_cached_page_observes_one_membership_transition_for_the_whole_batch(tmp_path, monkeypatch):
    activity_store.init(tmp_path / "activity.db")
    albums = [_tagged(tmp_path, _release(mbid=key), name=key) for key in ("one", "two", "three")]
    changes = Mock()
    library_titles.configure(changes)
    library_titles.reset_from(albums)
    changes.reset_mock()
    original = library_titles.choices(TaggingChoices()).library_releases
    assert original == {(key, "rg-aaa") for key in ("one", "two", "three")}
    for key in ("one", "two"):
        _store({**_release(mbid=key), "release-group": {"id": "corrected"}})
    _store({"id": "three"})  # missing group overrides the tag too
    fetch = AsyncMock(side_effect=AssertionError("a stored batch must stay offline"))
    monkeypatch.setattr(mb_lookup, "fetch_release_async", fetch)

    async def run():
        store = JobStore()
        try:
            for _ in range(2):
                found = await mb_cache.stored_releases_async(
                    ["one", "two", "three", "one", "absent"], store
                )
                assert set(found) == {"one", "two", "three"}
        finally:
            await store.close()

    asyncio.run(run())
    expected = frozenset({("one", "corrected"), ("two", "corrected")})
    assert library_titles.choices(TaggingChoices()).library_releases == expected
    changes.assert_called_once_with(original, expected)
    fetch.assert_not_awaited()


def test_cached_page_and_gardener_reuse_matching_tag_membership(tmp_path, monkeypatch):
    activity_store.init(tmp_path / "activity.db")
    root = tmp_path / "music"
    for key in ("one", "two"):
        _tagged(root, _release(mbid=key), name=key)
    runner = ScanRunner(root)
    runner.refresh_now()
    for key in ("one", "two"):
        _store(_release("Changed", mbid=key))
    settings = TaggingChoices()
    gardener.configure(lambda: library_titles.choices(settings), owner=runner)
    snapshot = library_titles.choices(settings).library_releases
    assert snapshot == {("one", "rg-aaa"), ("two", "rg-aaa")}
    build = Mock(wraps=library_titles._membership)
    monkeypatch.setattr(library_titles, "_membership", build)
    fetch = AsyncMock(side_effect=AssertionError("rechecking must stay offline"))
    monkeypatch.setattr(mb_lookup, "fetch_release_async", fetch)

    async def run():
        jobs = runner.jobs
        jobs.attach_loop()
        try:
            with background.using(jobs):
                found = await mb_cache.stored_releases_async(["one", "two"], jobs.store)
                assert set(found) == {"one", "two"}
                result = await gardener.recheck_rebuilt_async(runner.albums(), jobs)
            assert result.flagged == 2
            assert all(a.update_available for a in runner.albums())
        finally:
            await jobs.close()

    asyncio.run(run())
    assert library_titles.choices(settings).library_releases is snapshot
    assert build.call_count == 0
    fetch.assert_not_awaited()


def test_gardener_rejects_membership_changed_during_final_cache_read(tmp_path, monkeypatch):
    activity_store.init(tmp_path / "activity.db")
    root = tmp_path / "music"
    _tagged(root, _release(), name="First")
    other = _tagged(root, _release(mbid="other"), name="Other")
    runner = ScanRunner(root)
    runner.refresh_now()
    reading = next(a for a in runner.albums() if a.path != other.path)
    _store(_release("Changed"))
    gardener.configure(lambda: library_titles.choices(TaggingChoices()), owner=runner)
    rechecks: list[Album] = []
    runner.set_on_rebuilt(rechecks.extend)
    read = mb_cache.stored_release_async

    async def changed(mbid, store):
        payload = await read(mbid, store)
        library_titles.upsert(other.path, None)
        return payload

    monkeypatch.setattr(mb_cache, "stored_release_async", changed)

    async def run():
        jobs = runner.jobs
        jobs.attach_loop()
        try:
            with background.using(jobs):
                result = await gardener.recheck_rebuilt_async([reading], jobs)
            assert result.flagged == 0
            assert runner.current(reading) is reading
            assert rechecks == [reading]
        finally:
            await jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize("hold_at", ["opening", "query"])
def test_shutdown_drains_active_timestamp_read_and_discards_cancelled_queued_read(
    tmp_path, monkeypatch, hold_at
):
    activity_store.init(tmp_path / "activity.db")
    open_connection = activity_store.open_async_connection

    async def run():
        store = JobStore()
        loop = asyncio.get_running_loop()
        held, queued, closing = asyncio.Event(), asyncio.Event(), asyncio.Event()
        release = threading.Event()
        queries: list[str] = []

        def hold():
            loop.call_soon_threadsafe(held.set)
            assert release.wait(15), "test did not release SQLite"

        def opened():
            conn = open_connection()
            conn.set_trace_callback(queries.append)
            if hold_at == "opening":
                hold()
            else:

                def authorizer(action, table, column, database, trigger):
                    if (
                        action == sqlite3.SQLITE_READ
                        and table == "mb_release_cache"
                        and column == "mbid"
                    ):
                        hold()
                    return sqlite3.SQLITE_OK

                conn.set_authorizer(authorizer)
            return conn

        async def read_artist():
            queued.set()
            return await store.artist_fetch_times()

        async def close():
            closing.set()
            await store.close()

        monkeypatch.setattr(activity_store, "open_async_connection", opened)
        first = asyncio.create_task(store.release_fetch_times(_inc()))
        second = drain = None
        try:
            await asyncio.wait_for(held.wait(), 5)
            second = asyncio.create_task(read_artist())
            await asyncio.wait_for(queued.wait(), 5)
            assert len(store._db._pending) == 2
            for task in (first, second):
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            drain = asyncio.create_task(close())
            await asyncio.wait_for(closing.wait(), 5)
            assert not drain.done(), "shutdown must wait for the executing query"
        finally:
            release.set()
            await asyncio.wait_for(drain if drain is not None else store.close(), 5)
            await asyncio.gather(
                first, *([second] if second is not None else []), return_exceptions=True
            )
        assert len([sql for sql in queries if "FROM mb_release_cache" in sql]) == 1
        assert not [sql for sql in queries if "FROM mb_artist_cache" in sql]
        assert store._db._connection is None and not store._db._pending

    asyncio.run(run())
