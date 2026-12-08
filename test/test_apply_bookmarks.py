"""Apply's bookmark preflight is owned, strict, and independent of file workers."""

import asyncio
import logging
import sqlite3
import threading
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI

from harmonist import activity, activity_store, auto_apply, background
from harmonist.job_store import JobStore
from harmonist.tagger import PicardCompatibleTagger
from harmonist.web import main
from test.test_auto_apply import _catalogue_number, _catalogued, _cfg, _flagged, _no_musicbrainz


def _app(tmp_path, album, jobs):
    app = FastAPI()
    app.state.cfg = _cfg(tmp_path, apply_up_to="enrichment")
    app.state.tagger = PicardCompatibleTagger()
    app.state.scan_runner = SimpleNamespace(
        jobs=jobs, has_completed=lambda: True, albums=lambda: [album]
    )
    app.state.sync_runner = app.state.reconcile_runner = SimpleNamespace(is_running=False)
    return app


def _start(app, album, selected):
    if selected:
        return main._start_bulk_apply(app, {album.id: album.mb_version})
    return main._auto_apply_if_idle(
        app, app.state.sync_runner, app.state.reconcile_runner, app.state.scan_runner
    )


@pytest.mark.parametrize("selected", [False, True])
def test_unreadable_bookmarks_stop_writes_report_failure_and_allow_retry(
    tmp_path, monkeypatch, selected
):
    album = _flagged(tmp_path, _catalogued())
    _no_musicbrainz(monkeypatch)
    activity.install_log_handler()
    activity_store.ignore_update(album.id, release_version=album.mb_version)
    before = [
        e for e in activity_store.album_history(album.id) if e.source is activity_store.Source.AUDIT
    ]
    unavailable = threading.Event()
    unavailable.set()
    open_connection = activity_store.open_async_connection

    def authorizer(action, table, column, database, trigger):
        if unavailable.is_set() and action == sqlite3.SQLITE_READ and table == "gardener_ignores":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def opened():
        conn = open_connection()
        conn.set_authorizer(authorizer)
        return conn

    monkeypatch.setattr(activity_store, "open_async_connection", opened)
    conn = activity_store._ensure()
    conn.set_authorizer(authorizer)
    monkeypatch.setattr(main, "_publish_processed", lambda album: None)

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        app = _app(tmp_path, album, jobs)
        try:
            # The listing keeps its existing fallback; writing must not reuse it.
            assert await main._ignored_updates(jobs) == {}
            assert _start(app, album, selected) is None
            await asyncio.wait_for(jobs.wait_idle(), 5)
            assert _catalogue_number(album) is None, "a failed Ignore read must not permit a write"
            assert [
                e
                for e in activity_store.album_history(album.id)
                if e.source is activity_store.Source.AUDIT
            ] == before
            assert not jobs.writes.pass_lock.locked() and not jobs.writes.queue
            errors = [e for e in activity.recent(20) if e.level is activity.Level.ERROR]
            assert any(
                "Updates not applied" in e.message and "ignored" in e.message for e in errors
            )

            unavailable.clear()
            assert _start(app, album, selected) is None
            await asyncio.wait_for(jobs.wait_idle(), 5)
            assert _catalogue_number(album) is None, "recovery must preserve the Ignore bookmark"
            assert not jobs.writes.pass_lock.locked() and not jobs.writes.queue

            assert activity_store.unignore_update(album.id)
            assert _start(app, album, selected) is None
            await asyncio.wait_for(jobs.wait_idle(), 5)
            assert _catalogue_number(album) == "WARPCD-999"
            assert not jobs.writes.pass_lock.locked() and not jobs.writes.queue
        finally:
            unavailable.clear()
            conn.set_authorizer(None)
            await jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize("memory", [False, True])
def test_bookmarks_share_sync_rows_preserve_bad_dates_and_follow_replacement(
    tmp_path, caplog, memory
):
    def reset():
        if memory:
            activity_store.init_memory()
        else:
            for old in tmp_path.glob("activity.db*"):
                old.unlink()
            activity_store.init(tmp_path / "activity.db")

    reset()
    activity_store.ignore_update("first", release_version="reviewed")
    activity_store._ensure().execute("UPDATE gardener_ignores SET ignored_at = 'broken'")

    async def run():
        store = JobStore()
        try:
            rows = await store.ignored_updates()
            assert rows == activity_store.ignored_updates()
            assert rows == {
                "first": activity_store.IgnoredUpdate(
                    "first", "reviewed", datetime.fromtimestamp(0, UTC)
                )
            }
            activity_store.ignore_update("first", release_version="newer")
            activity_store.ignore_update("second", release_version="second-version")
            assert await store.ignored_updates() == activity_store.ignored_updates()
            assert activity_store.unignore_update("first")
            assert set(await store.ignored_updates()) == {"second"}
            reset()
            assert await store.ignored_updates() == {}
            activity_store.ignore_update("replacement", release_version="after-reset")
            assert await store.ignored_updates() == activity_store.ignored_updates()
        finally:
            await store.close()

    asyncio.run(run())
    warnings = [r for r in caplog.records if "gardener_ignores row first" in r.message]
    assert len(warnings) == 2
    assert all(r.levelno == logging.WARNING and getattr(r, "_activity", False) for r in warnings)


@pytest.mark.parametrize("hold_at", ["opening", "query"])
@pytest.mark.parametrize("cancel", [False, True])
def test_bulk_bookmark_wait_retains_sqlite_ownership_and_releases_selection(
    tmp_path, monkeypatch, hold_at, cancel
):
    album = _flagged(tmp_path, _catalogued())
    _no_musicbrainz(monkeypatch)
    open_connection = activity_store.open_async_connection

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        app = _app(tmp_path, album, jobs)
        loop = asyncio.get_running_loop()
        held, closing = asyncio.Event(), asyncio.Event()
        release = threading.Event()
        queries: list[str] = []

        def hold():
            loop.call_soon_threadsafe(held.set)
            assert release.wait(15), "test did not release the bookmark query"

        def opened():
            conn = open_connection()
            conn.set_trace_callback(queries.append)
            if hold_at == "opening":
                hold()
            else:

                def authorizer(action, table, column, database, trigger):
                    if (
                        action == sqlite3.SQLITE_READ
                        and table == "gardener_ignores"
                        and column == "album_id"
                    ):
                        hold()
                    return sqlite3.SQLITE_OK

                conn.set_authorizer(authorizer)
            return conn

        async def close():
            closing.set()
            await jobs.close()

        monkeypatch.setattr(activity_store, "open_async_connection", opened)
        drain = None
        try:
            assert _start(app, album, True) is None
            await asyncio.wait_for(held.wait(), 5)
            assert jobs.writes.pass_lock.locked() and jobs.writes.queue == {album.id: "queued"}
            if cancel:
                assert len(jobs._tasks) == 1
                next(iter(jobs._tasks)).cancel()
                await asyncio.wait_for(jobs.wait_idle(), 5)
                assert not jobs.writes.pass_lock.locked() and not jobs.writes.queue
            assert len(jobs.store._db._pending) == 1, "the accepted query must still be owned"
            drain = asyncio.create_task(close())
            await asyncio.wait_for(closing.wait(), 5)
            assert not drain.done(), "shutdown must wait for SQLite"
            assert _catalogue_number(album) is None
        finally:
            release.set()
            await asyncio.wait_for(drain if drain is not None else jobs.close(), 5)
            drained = not jobs.store._db._pending and jobs.store._db._connection is None
            # Preserve test cleanup when mutation-checking a missing owner close.
            await asyncio.wait_for(jobs.store.close(), 5)
        assert not jobs.writes.pass_lock.locked() and not jobs.writes.queue
        assert _catalogue_number(album) is None
        assert len([sql for sql in queries if "FROM gardener_ignores" in sql]) == 1
        assert drained

    asyncio.run(run())


@pytest.mark.parametrize("selected", [False, True])
def test_apply_bookmarks_progress_with_file_worker_and_legacy_store_busy(
    tmp_path, monkeypatch, selected
):
    album = _flagged(tmp_path, _catalogued())
    activity_store.ignore_update(album.id, release_version=album.mb_version)
    expected = activity_store.ignored_updates()

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        app = _app(tmp_path, album, jobs)
        loop = asyncio.get_running_loop()
        busy, ready = asyncio.Event(), asyncio.Event()
        release = threading.Event()
        observed = []

        def hold():
            with activity_store._LOCK:
                loop.call_soon_threadsafe(busy.set)
                assert release.wait(15), "test did not release the file worker"

        async def automatic(albums, cfg, tagger, ignored, **kwargs):
            observed.append(ignored)
            ready.set()

        async def selected_pass(todo, chosen, cfg, tagger, ignored, **kwargs):
            try:
                observed.append(ignored)
                ready.set()
            finally:
                auto_apply.release_claim()

        monkeypatch.setattr(auto_apply, "apply_due", automatic)
        monkeypatch.setattr(auto_apply, "write_claimed", selected_pass)
        await jobs.store.cached_release("not-present", "inc")
        worker = asyncio.create_task(jobs.io.run(hold))
        try:
            await asyncio.wait_for(busy.wait(), 5)
            assert _start(app, album, selected) is None
            await asyncio.wait_for(ready.wait(), 5)
            assert observed == [expected]
            assert not worker.done()
        finally:
            release.set()
            await asyncio.wait_for(jobs.wait_idle(), 5)
            await asyncio.wait_for(worker, 5)
            await jobs.close()

    asyncio.run(run())
