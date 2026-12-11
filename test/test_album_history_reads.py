"""Album History and Undo preparation own their async database reads."""

import asyncio
import sqlite3
import threading
from html import unescape
from unittest.mock import AsyncMock, Mock

import pytest
from starlette.requests import Request

from harmonist import (
    activity,
    activity_store,
    artwork_store,
    audit,
    background,
    mb_lookup,
    tag_history,
)
from harmonist.job_store import JobStore
from test.test_web import (
    _tagging_with_artwork_change,
    _tagging_with_tag_changes,
    cfg,
    client,
)

__all__ = ["cfg", "client"]


@pytest.mark.parametrize("surface", ["history", "tags", "artwork"])
def test_unreadable_detail_is_unavailable_and_cannot_accept_undo(
    client, cfg, tmp_path, monkeypatch, surface
):
    artwork_store.configure(tmp_path / "artwork")
    if surface == "artwork":
        album_id, directory, anchor, _old = _tagging_with_artwork_change(cfg, "UnreadableArt")
    else:
        album_id, directory, anchor = _tagging_with_tag_changes(cfg, "UnreadableTags")
    before = {p: p.read_bytes() for p in directory.iterdir() if p.is_file()}
    start = AsyncMock(side_effect=AssertionError("unreadable history must not accept a write"))
    monkeypatch.setattr(client.app.state.scan_runner.jobs, "start_write_async", start)
    original = activity_store.open_async_connection
    failing = True

    def authorize(action, table, *_):
        if failing and action == sqlite3.SQLITE_READ and table == "tag_changes":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def connect():
        conn = original()
        conn.set_authorizer(authorize)
        return conn

    # Reproduce the existing synchronous route and test the async replacement
    # using the same real SQL failure, without mocking the history API.
    conn = activity_store._ensure()
    conn.set_authorizer(authorize)
    monkeypatch.setattr(activity_store, "open_async_connection", connect)
    try:
        if surface == "history":
            response = client.get(f"/album/{album_id}")
            assert response.status_code == 200
            assert response.context["history_unavailable"]
            assert response.context["history"] == []
            assert response.context["tag_changes"] == {}
            assert response.context["restorable"] == set()
            assert response.context["revertable"] == set()
        else:
            response = client.post(f"/{surface}/restore/{album_id}", data={"event_id": anchor})
            assert response.status_code == 200
            assert "history can't be read" in unescape(response.text)
            assert "album-write-accepted" not in response.headers.get("HX-Trigger", "")
        start.assert_not_called()
        assert {p: p.read_bytes() for p in directory.iterdir() if p.is_file()} == before
        failing = False
        recovered = client.get(f"/album/{album_id}")
        assert recovered.status_code == 200
        assert not recovered.context["history_unavailable"]
        assert recovered.context["tag_changes"]
        assert anchor in recovered.context["restorable" if surface == "artwork" else "revertable"]
    finally:
        conn.set_authorizer(None)


def test_album_page_uses_owned_history_instead_of_sync_helpers(client, cfg, monkeypatch):
    album_id, _directory, anchor = _tagging_with_tag_changes(cfg, "OwnedHistory")
    forbidden = Mock(side_effect=AssertionError("history reads must use the owned async store"))
    monkeypatch.setattr(activity_store, "album_history", forbidden)
    monkeypatch.setattr(activity_store, "tag_changes_for", forbidden)
    network = Mock(side_effect=AssertionError("History must not fetch from MusicBrainz"))
    monkeypatch.setattr(mb_lookup, "fetch_release", network)
    monkeypatch.setattr(mb_lookup, "fetch_release_async", network)
    response = client.get(f"/album/{album_id}")
    assert response.status_code == 200
    assert response.context["tag_changes"][anchor]
    assert anchor in response.context["revertable"]
    forbidden.assert_not_called()
    network.assert_not_called()


@pytest.mark.parametrize("memory", [False, True])
def test_history_keeps_aliases_shared_ids_grouping_and_reset(tmp_path, monkeypatch, memory):
    if memory:
        activity_store.init_memory()
    else:
        activity_store.init(tmp_path / "history.db")
    for old, new in (
        ("earliest", "old"),
        ("old", "copy"),
        ("copy", "old"),
        ("shared-old", "release"),
    ):
        activity_store.record_alias(old, new)
    for album_id in ("copy", "old", "earliest", "release", "shared-old", "unrelated"):
        with activity_store.action():
            event_id = audit.record("tag.track", album_id=album_id, file=f"{album_id}.m4a")
            assert event_id is not None
            activity_store.record_tag_changes(
                event_id, file=f"{album_id}.m4a", changes={"title": ["Before", "After"]}
            )
            activity.record(f"Tagged {album_id}", album_id=album_id)
    expected = activity_store.album_history("copy", also=("release",))
    expected_detail = activity_store.tag_changes_for([event.id for event in expected])
    queries: list[str] = []
    original = activity_store.open_async_connection

    def connect():
        conn = original()
        conn.set_trace_callback(queries.append)
        return conn

    monkeypatch.setattr(activity_store, "open_async_connection", connect)

    async def run():
        store = JobStore()
        try:
            history = await store.album_history("copy", also=("release", "copy"))
            assert history.events == expected and history.detail == expected_detail
            assert {e.album_id for e in history.events} == {
                "copy",
                "old",
                "earliest",
                "release",
                "shared-old",
            }
            assert len(tag_history.group_records(history.events, history.detail)) == 5
            assert sum("FROM tag_changes" in sql for sql in queries) == 1
            assert sum("FROM events WHERE" in sql for sql in queries) == 1
            assert sum("FROM album_aliases" in sql for sql in queries) == 3
            queries.clear()
            waiting = await store.album_history("copy", also=("release",), with_detail=False)
            assert waiting.events == expected and waiting.detail == {}
            assert all("FROM tag_changes" not in sql for sql in queries)
            for index in range(205):
                activity.record(f"Later {index}", album_id="earliest")
            later = await store.album_history("copy", also=("release",))
            assert later.events == activity_store.album_history("copy", also=("release",))
            assert len(later.events) == 200 and later.events[0].message == "Later 204"
            activity_store.init_memory()
            activity.record("After reset", album_id="copy")
            reset = await store.album_history("copy", also=("release",))
            assert [e.message for e in reset.events] == ["After reset"]
            assert reset.detail == {}
        finally:
            await store.close()

    asyncio.run(run())


def test_malformed_detail_logs_without_sync_recording(client, cfg, monkeypatch, caplog):
    album_id, _directory, _anchor = _tagging_with_tag_changes(cfg, "MalformedHistory")
    activity_store._ensure().execute("UPDATE tag_changes SET changes = '{bad json'")
    forbidden = Mock(side_effect=AssertionError("async decoding must not synchronously record"))
    monkeypatch.setattr(activity_store, "append", forbidden)

    async def run():
        store = JobStore()
        try:
            history = await store.album_history(album_id)
            assert history.events and history.detail == {}
        finally:
            await store.close()

    asyncio.run(run())
    assert "unreadable JSON" in caplog.text
    forbidden.assert_not_called()


@pytest.mark.parametrize("queued", [False, True], ids=["executing", "queued"])
def test_cancelled_undo_preparation_never_accepts_write_and_shutdown_drains(
    client, cfg, monkeypatch, queued
):
    album_id, directory, anchor = _tagging_with_tag_changes(cfg, "CancelledUndo")
    before = {p: p.read_bytes() for p in directory.iterdir() if p.is_file()}
    endpoint = next(
        r.endpoint
        for r in client.app.routes
        if getattr(r, "path", None) == "/tags/restore/{album_id}"
    )
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": f"/tags/restore/{album_id}",
            "headers": [],
            "app": client.app,
        }
    )

    async def run():
        jobs = background.Jobs(workers=1)
        monkeypatch.setattr(client.app.state.scan_runner, "jobs", jobs)
        start = AsyncMock(side_effect=AssertionError("cancelled Undo must not start writing"))
        monkeypatch.setattr(jobs, "start_write_async", start)
        loop = asyncio.get_running_loop()
        entered, preparing, closing_started = (asyncio.Event() for _ in range(3))
        release = threading.Event()
        queries = []
        original_connect = activity_store.open_async_connection

        def trace(sql):
            queries.append(sql)
            if len(queries) == 1:
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(5), "test did not release SQLite"

        def connect():
            conn = original_connect()
            conn.set_trace_callback(trace)
            return conn

        monkeypatch.setattr(activity_store, "open_async_connection", connect)
        original_history = jobs.store.album_history

        async def history(*args, **kwargs):
            preparing.set()
            return await original_history(*args, **kwargs)

        monkeypatch.setattr(jobs.store, "album_history", history)

        async def close():
            closing_started.set()
            await jobs.close()

        blocker = reading = closing = None
        try:
            if queued:
                blocker = asyncio.create_task(original_history("blocker"))
                await asyncio.wait_for(entered.wait(), 5)
            reading = asyncio.create_task(endpoint(request, album_id, anchor))
            await asyncio.wait_for(preparing.wait(), 5)
            await asyncio.wait_for(entered.wait(), 5)
            reading.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reading
            assert await asyncio.wait_for(jobs.io.run(lambda: "available"), 5) == "available"
            closing = asyncio.create_task(close())
            await asyncio.wait_for(closing_started.wait(), 5)
            assert not closing.done()
        finally:
            if reading is not None:
                reading.cancel()
            release.set()
            await asyncio.wait_for(closing if closing else jobs.close(), 5)
            await asyncio.gather(
                *(t for t in (blocker, reading) if t is not None), return_exceptions=True
            )
        start.assert_not_called()
        assert not jobs.store._db._pending and jobs.store._db._connection is None
        if queued:
            assert all(album_id not in sql for sql in queries), (
                "obsolete queued preparation executed SQL"
            )
        else:
            assert sum("FROM tag_changes" in sql for sql in queries) == 1, (
                "executing read was abandoned"
            )

    asyncio.run(run())
    assert {p: p.read_bytes() for p in directory.iterdir() if p.is_file()} == before
