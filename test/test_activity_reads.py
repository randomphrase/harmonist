"""Activity polling uses owned SQL reads and recovers without another write."""

import asyncio
import sqlite3
import threading
from unittest.mock import Mock

import pytest

from harmonist import activity, activity_store, audit, background
from harmonist.job_store import JobStore
from test.test_web import cfg, client

__all__ = ["cfg", "client"]


@pytest.mark.parametrize("failed_query", [2, 3, 4], ids=["page", "detail", "unscoped"])
def test_failed_feed_page_retries_without_new_events(client, monkeypatch, failed_query):
    activity.clear()
    with activity_store.action():
        activity.record("A recorded outcome")
        audit.record("sidecar.update", detail="Scoped detail")
    audit.record("unscoped.bookkeeping")
    original = activity_store.open_async_connection

    def break_one_query(conn):
        selects = 0

        def authorize(action, *_):
            nonlocal selects
            if action == sqlite3.SQLITE_SELECT:
                selects += 1
                if selects == failed_query:
                    return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        conn.set_authorizer(authorize)
        return conn

    # The same real SQL failure reproduces the old synchronous route's bug and
    # exercises the migrated route, without mocking either read implementation.
    conn = break_one_query(activity_store._ensure())
    monkeypatch.setattr(
        activity_store, "open_async_connection", lambda: break_one_query(original())
    )
    try:
        failed = client.get("/activity?audit=1")
        assert failed.status_code == 200
        assert "Activity unavailable" in failed.text
        assert failed.context["events"] == []
        assert failed.context["audit_detail"] == {}
        assert not failed.context["has_more"]
        assert failed.context["feed_version"] == ""

        recovered = client.get(
            "/activity", params={"audit": 1, "have": failed.context["feed_version"]}
        )
        assert recovered.status_code == 200
        assert "A recorded outcome" in recovered.text
        assert "Scoped detail" in recovered.text
        assert "unscoped.bookkeeping" in recovered.text
        assert not recovered.context["store_unavailable"]
        assert (
            client.get(
                "/activity", params={"audit": 1, "have": recovered.context["feed_version"]}
            ).status_code
            == 204
        )
    finally:
        conn.set_authorizer(None)


def test_feed_reads_owned_sql_without_synchronous_helpers(client, monkeypatch):
    activity.clear()
    activity.record("Artist updated", artist_id="artist-key", artist_label="An Artist")
    forbidden = Mock(side_effect=AssertionError("feed reads must use the async store"))
    for name in ("recent", "audit_by_action"):
        monkeypatch.setattr(activity_store, name, forbidden)
    response = client.get("/activity?audit=1")
    assert response.status_code == 200
    assert "Artist updated" in response.text
    assert response.context["events"][0].artist_id == "artist-key"
    assert response.context["events"][0].artist_label == "An Artist"
    forbidden.assert_not_called()


def test_poll_queries_are_grouped_and_unchanged_reads_only_version(client, monkeypatch):
    activity.clear()
    for index in range(3):
        with activity_store.action():
            audit.record("sidecar.update", detail=f"Detail {index}")
            activity.record(f"Outcome {index}", album_id=f"album-{index}", album_label="Album")
    audit.record("unscoped.bookkeeping")
    queries: list[str] = []
    original = activity_store.open_async_connection

    def connect():
        conn = original()
        conn.set_trace_callback(queries.append)
        return conn

    monkeypatch.setattr(activity_store, "open_async_connection", connect)
    response = client.get("/activity?audit=1&limit=2")
    assert response.status_code == 200
    assert response.context["has_more"] and response.context["next_offset"] == 2
    assert [
        e.message for e in response.context["events"] if e.source is activity_store.Source.ACTIVITY
    ] == ["Outcome 2", "Outcome 1"]
    assert len(response.context["audit_detail"]) == 2
    assert len(queries) == 4  # version, page, ONE grouped detail, unscoped rows
    assert sum("action_id IN" in sql for sql in queries) == 1
    queries.clear()
    assert (
        client.get(
            "/activity", params={"audit": 1, "limit": 2, "have": response.context["feed_version"]}
        ).status_code
        == 204
    )
    assert queries == [activity_store.EVENT_VERSION_SELECT]
    queries.clear()
    plain = client.get("/activity", params={"limit": 2, "have": response.context["feed_version"]})
    assert plain.status_code == 200 and plain.context["audit_detail"] == {}
    assert len(queries) == 2  # a view change re-reads the page, without audit


@pytest.mark.parametrize("memory", [False, True])
def test_feed_connection_follows_reset_and_sync_writes(tmp_path, memory):
    def reset():
        if memory:
            activity_store.init_memory()
        else:
            activity_store.init(tmp_path / "activity.db")
        activity.clear()

    reset()
    activity.record("Before reset")

    async def run():
        store = JobStore()
        try:
            before = await store.activity_feed()
            assert [e.message for e in before.events] == ["Before reset"]
            # Real synchronous recorder, observed immediately by the async reader.
            activity.record("A later outcome")
            changed = await store.activity_feed(have=before.version)
            assert [e.message for e in changed.events] == ["A later outcome", "Before reset"]
            reset()
            empty = await store.activity_feed(have=changed.version)
            assert empty.events == [] and not empty.has_more
            activity.record("After reset")
            after = await store.activity_feed(have=empty.version)
            assert [e.message for e in after.events] == ["After reset"]
            # A replacement database can reuse both row IDs and counts. Its
            # first page must not be mistaken for the old database's first page.
            activity_store.init_memory()
            activity.record("Replacement database")
            replaced = await store.activity_feed(have=before.version)
            assert replaced is not None, "reset database reused an unchanged-feed token"
            assert [e.message for e in replaced.events] == ["Replacement database"]
        finally:
            await store.close()

    asyncio.run(run())


def test_version_failure_still_reads_page_and_retries_version(client, monkeypatch):
    activity.clear()
    activity.record("Still readable")
    original = activity_store.open_async_connection

    def connect():
        conn = original()
        denied = False

        def authorize(action, _name, function, *_):
            nonlocal denied
            if not denied and action == sqlite3.SQLITE_FUNCTION and function == "max":
                denied = True
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        conn.set_authorizer(authorize)
        return conn

    monkeypatch.setattr(activity_store, "open_async_connection", connect)
    first = client.get("/activity")
    assert "Still readable" in first.text and not first.context["store_unavailable"]
    assert first.context["feed_version"] == ""
    recovered = client.get("/activity", params={"have": first.context["feed_version"]})
    assert recovered.status_code == 200 and recovered.context["feed_version"]


def test_queued_polls_cancel_and_executing_read_drains_without_file_workers(tmp_path, monkeypatch):
    activity_store.init(tmp_path / "activity.db")
    activity.record("Read through shutdown")

    async def run():
        jobs = background.Jobs(workers=1)
        loop = asyncio.get_running_loop()
        entered, submitted, closing_started = (asyncio.Event() for _ in range(3))
        release = threading.Event()
        queries = []
        original = activity_store.open_async_connection

        def trace(sql):
            queries.append(sql)
            if sql == activity_store.EVENT_VERSION_SELECT:
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(5), "test did not release the executing SQLite read"

        def connect():
            conn = original()
            conn.set_trace_callback(trace)
            return conn

        monkeypatch.setattr(activity_store, "open_async_connection", connect)
        arrivals = 0

        async def queued_poll():
            nonlocal arrivals
            arrivals += 1
            if arrivals == 24:
                submitted.set()
            return await jobs.store.activity_feed(include_audit=True)

        async def close():
            closing_started.set()
            await jobs.close()

        first = asyncio.create_task(jobs.store.activity_feed())
        readers = []
        closing = None
        try:
            await asyncio.wait_for(entered.wait(), 5)
            readers = [asyncio.create_task(queued_poll()) for _ in range(24)]
            await asyncio.wait_for(submitted.wait(), 5)
            assert len(jobs.store._db._pending) == 17
            first.cancel()
            for reader in readers:
                reader.cancel()
            results = await asyncio.gather(first, *readers, return_exceptions=True)
            assert all(isinstance(result, asyncio.CancelledError) for result in results)
            assert await asyncio.wait_for(jobs.io.run(lambda: "available"), 5) == "available"
            closing = asyncio.create_task(close())
            await asyncio.wait_for(closing_started.wait(), 5)
            assert not closing.done()
        finally:
            release.set()
            await asyncio.wait_for(closing if closing else jobs.close(), 5)
            await asyncio.gather(first, *readers, return_exceptions=True)
        assert len(queries) == 2  # executing page finished; queued polls did no SQL
        assert queries[0] == activity_store.EVENT_VERSION_SELECT
        assert "ORDER BY id DESC LIMIT" in queries[1]
        assert not jobs.store._db._pending and jobs.store._db._connection is None

    asyncio.run(run())
