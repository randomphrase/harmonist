"""Ignore mutations commit through the async owner before reporting an outcome."""

import asyncio
import json
import sqlite3
import threading
from collections.abc import Callable
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import Request

from harmonist import activity, activity_store, artist_updates, live_counts
from harmonist.formats.owned import Significance
from harmonist.job_store import JobStore
from harmonist.web import artist_work
from test.test_artist_identify import CAROL, identify
from test.test_artist_update_inbox import CAROLINE, route
from test.test_artist_update_page import DAVE, carol
from test.test_artist_web import artist_client
from test.test_update_routing import _flagged_library, cfg, client

__all__ = ["artist_client", "carol", "cfg", "client", "identify"]


@pytest.fixture(params=["album", "artist"])
def bookmark(request, monkeypatch):
    if request.param == "album":
        browser = request.getfixturevalue("client")
        config = request.getfixturevalue("cfg")
        albums = _flagged_library(config, monkeypatch, {"Muted": Significance.STRUCTURE})
        live_counts.reset_from(albums)
        key = albums[0].id
        return SimpleNamespace(
            browser=browser,
            url=f"/library/{key}/ignore-update",
            key=key,
            table="gardener_ignores",
            seed=partial(activity_store.ignore_update, key, release_version="v1"),
            read=activity_store.ignored_updates,
        )
    browser, _file, _key, _lookup = request.getfixturevalue("carol")
    monkeypatch.setattr(browser.app.state.reconcile_runner, "start", Mock(return_value=False))
    route(browser, Significance.IDENTITY)
    activity_store.store_artist(CAROL, CAROLINE)
    stored = activity_store.cached_artist(CAROL)
    assert stored is not None
    version = artist_updates.answer_version(stored)
    assert version is not None
    return SimpleNamespace(
        browser=browser,
        url=f"/artist/{CAROL}/ignore-update",
        key=CAROL,
        table="artist_ignores",
        seed=partial(activity_store.ignore_artist_update, CAROL, answer_version=version),
        read=activity_store.ignored_artist_updates,
    )


def deny_writes(conn, table):
    def authorize(action, name, column, database, trigger):
        if name == table and action in {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_DELETE}:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    conn.set_authorizer(authorize)


def test_checkbox_writes_do_not_use_the_legacy_connection(bookmark):
    conn = activity_store._ensure()
    deny_writes(conn, bookmark.table)
    try:
        response = bookmark.browser.post(bookmark.url, data={"ignore": "true"})
        assert response.status_code == 200
        assert bookmark.key in bookmark.read()
        response = bookmark.browser.post(bookmark.url)
        assert response.status_code == 200
        assert bookmark.key not in bookmark.read()
    finally:
        conn.set_authorizer(None)


@pytest.fixture(params=["album", "artist"])
def file_write(request, monkeypatch, loop_jobs, bridge_mb_stubs):
    read: Callable[[], object]
    if request.param == "album":
        from test import test_mb_merge as merge
        from test.artwork_helpers import StubArchive
        from test.helpers import finish_writes

        browser = request.getfixturevalue("client")
        bridge_mb_stubs(browser.app.state.scan_runner.jobs)
        archive = StubArchive(browser.app.state.scan_runner.jobs)
        browser.app.state.cover_archive = archive
        request.addfinalizer(lambda: asyncio.run(archive.close()))
        config = request.getfixturevalue("cfg")
        folder = merge._album(config)
        merge._redirects_to(monkeypatch, merge.NEW_MBID)
        monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)
        for key in (merge.OLD_MBID, merge.NEW_MBID):
            activity_store.ignore_update(key, release_version="v1")

        def apply():
            response = browser.post(f"/retag/{merge.OLD_MBID}")
            finish_writes(browser.app)
            assert response.status_code == 200
            assert merge._file_mbids(folder) == {merge.NEW_MBID}

        read = activity_store.ignored_updates
        table = "gardener_ignores"
        identity = merge.NEW_MBID
    else:
        from test.test_artist_update_inbox import token_of
        from test.test_artist_update_page import apply as artist_apply

        browser, path, key, _lookup = request.getfixturevalue("carol")
        activity_store.store_artist(CAROL, {**CAROLINE, "id": DAVE})
        route(browser, Significance.IDENTITY)
        activity_store.ignore_artist_update(CAROL, answer_version="v1")
        token = token_of(browser, key)

        def apply():
            response = artist_apply(browser, key, token)
            assert response.status_code == 200
            assert "<name>Caroline</name>" in path.read_text()
            assert f"<musicbrainzartistid>{DAVE}</musicbrainzartistid>" in path.read_text()

        read = activity_store.ignored_artist_updates
        table = "artist_ignores"
        identity = DAVE
    jobs = loop_jobs(browser.app.state.scan_runner.jobs, client=browser)
    browser.app.state.musicbrainz = jobs.musicbrainz
    return SimpleNamespace(apply=apply, read=read, table=table, identity=identity, jobs=jobs)


@pytest.mark.parametrize("fails", [False, True])
def test_file_write_clears_async_or_records_its_separate_failure(file_write, fails):
    conn = activity_store._ensure()
    if fails:
        conn.execute(
            f"CREATE TRIGGER unavailable BEFORE DELETE ON {file_write.table} "
            "BEGIN SELECT RAISE(ABORT, 'bookmark store unavailable'); END"
        )
    deny_writes(conn, file_write.table)
    try:
        file_write.apply()
        assert bool(file_write.read()) is fails
        errors = [e for e in activity.recent(50) if e.level is activity.Level.ERROR]
        assert len(errors) == int(fails)
        if fails:
            error = errors[0]
            assert "Ignore could not be cleared" in error.message
            assert (error.album_id or error.artist_id) == file_write.identity
            assert error.action_id is not None
            assert any(
                e.level is activity.Level.INFO and e.action_id == error.action_id
                for e in activity.recent(50)
            )
    finally:
        conn.set_authorizer(None)
        conn.execute("DROP TRIGGER IF EXISTS unavailable")


@pytest.mark.parametrize("ignore", [False, True])
def test_a_failed_checkbox_write_is_distinct_from_success_or_noop(bookmark, monkeypatch, ignore):
    if not ignore:
        bookmark.seed()
    before = bookmark.read()
    opened = activity_store.open_async_connection

    def connect():
        conn = opened()
        deny_writes(conn, bookmark.table)
        return conn

    monkeypatch.setattr(activity_store, "open_async_connection", connect)
    conn = activity_store._ensure()
    deny_writes(conn, bookmark.table)
    try:
        response = bookmark.browser.post(bookmark.url, data={"ignore": "true"} if ignore else {})
        assert response.status_code == 503
        assert bookmark.read() == before
        outcome = json.loads(response.headers["HX-Trigger"])["harmonist-status"]
        assert outcome["level"] == activity.Level.ERROR
        assert "tasks-changed" not in json.loads(response.headers["HX-Trigger"])
        assert any(e.level is activity.Level.ERROR for e in activity.recent(10))
    finally:
        conn.set_authorizer(None)


def test_accepted_file_write_can_clear_its_bookmark_after_stop(file_write, monkeypatch):
    jobs = file_write.jobs
    sync = jobs.sync

    def stopping(fn, **kwargs):
        if kwargs.get("completing"):
            jobs.stop()
        return sync(fn, **kwargs)

    monkeypatch.setattr(jobs, "sync", stopping)
    file_write.apply()
    assert jobs._stop.is_set()
    assert not file_write.read()
    assert not any(e.level is activity.Level.ERROR for e in activity.recent(50))


@pytest.mark.parametrize(
    ("bookmark", "stage"),
    [("album", "write"), ("artist", "write"), ("artist", "read")],
    indirect=["bookmark"],
)
def test_accepted_checkbox_owns_sql_outcome_and_shutdown_without_a_file_worker(
    bookmark, monkeypatch, stage
):
    """Hold SQLite itself, cancel HTTP, then stop the owners before releasing SQL."""

    async def run():
        app = bookmark.browser.app
        jobs = app.state.scan_runner.jobs
        jobs.attach_loop()
        work = artist_work.ArtistWork()
        app.state.artist_work = work
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()

        def authorize(action, table, column, database, trigger):
            if (action, table) == (
                (sqlite3.SQLITE_READ, "mb_artist_cache")
                if stage == "read"
                else (sqlite3.SQLITE_INSERT, bookmark.table)
            ):
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(10), "test did not release the accepted SQL write"
            return sqlite3.SQLITE_OK

        async def arm(conn):
            await conn.set_authorizer(authorize)

        store = work.store if stage == "read" else jobs.store
        await store._db.run(arm, write=False)
        endpoint = next(
            r.endpoint
            for r in app.routes
            if getattr(r, "path", "")
            == (
                "/library/{album_id}/ignore-update"
                if bookmark.table == "gardener_ignores"
                else "/artist/{artist_key}/ignore-update"
            )
        )
        request = Request(
            {
                "type": "http",
                "app": app,
                "headers": [],
                "query_string": b"",
                "path": bookmark.url,
                "scheme": "http",
                "server": ("testserver", 80),
            }
        )
        with activity_store.action():
            call = asyncio.create_task(endpoint(request, bookmark.key, True))
        closing = None
        queued = None
        try:
            await asyncio.wait_for(entered.wait(), 5)
            # Both the route's prep worker and its completion worker remain
            # available while SQLite is occupied. A worker-bridged whole route
            # would exhaust one of these bounded pools.
            pool = jobs.write_io if bookmark.table == "gardener_ignores" else work.write_io
            assert not pool._running
            assert await asyncio.wait_for(pool.run(lambda: True), 2)
            if bookmark.table == "artist_ignores":
                assert not work.io._running
                assert await asyncio.wait_for(work.io.run(lambda: True), 2)
                arrived = asyncio.Event()
                lock = next(iter(work._paths.values()))
                acquire = lock.acquire

                async def waiting():
                    arrived.set()
                    return await acquire()

                monkeypatch.setattr(lock, "acquire", waiting)
                queued = asyncio.create_task(endpoint(request, bookmark.key, False))
                await asyncio.wait_for(arrived.wait(), 2)
                assert not queued.done(), "Unignore overtook the accepted Ignore"
                queued.cancel()
            else:
                # Album admission rejects overlap; its reservation must cover
                # the SQLite wait as well as the finishing worker.
                refused = await asyncio.wait_for(endpoint(request, bookmark.key, False), 2)
                assert refused.status_code == 409
            call.cancel()
            jobs.stop()
            work.stop()

            closing_started = asyncio.Event()

            async def close():
                closing_started.set()
                await work.close()
                await jobs.close()

            closing = asyncio.create_task(close())
            await asyncio.wait_for(closing_started.wait(), 2)
            # Reaching SQLite proves acceptance. No outcome can be recorded or
            # resource closed while that accepted action is still held there.
            assert not closing.done()
            assert not any(e.message.startswith("Ignored") for e in activity.recent(20))
        finally:
            release.set()
            await asyncio.wait_for(asyncio.gather(call, return_exceptions=True), 5)
            if queued is not None:
                await asyncio.wait_for(asyncio.gather(queued, return_exceptions=True), 5)
            if closing is not None:
                await asyncio.wait_for(closing, 5)
            else:
                await work.close()
                await jobs.close()
            del app.state.artist_work
        assert bookmark.key in bookmark.read()
        recorded = [e for e in activity.recent(20) if e.message.startswith("Ignored")]
        assert len(recorded) == 1
        assert recorded[0].action_id is not None

    asyncio.run(run())


@pytest.mark.parametrize("memory", [False, True])
def test_bookmark_writes_share_rows_replace_versions_and_distinguish_noop(tmp_path, memory):
    if memory:
        activity_store.init_memory()
    else:
        activity_store.init(tmp_path / "bookmarks.db")

    async def run():
        store = JobStore()
        try:
            await store.ignore_update("old", release_version="one")
            await store.ignore_update("old", release_version="two")
            activity_store.ignore_update("new", release_version="three")
            assert await store.ignored_updates() == activity_store.ignored_updates()
            assert activity_store.ignored_updates()["old"].release_version == "two"
            assert await store.unignore_update("new", "old")
            assert not await store.unignore_update("new", "old")
            assert activity_store.ignored_updates() == {}
            await store.ignore_artist_update("artist", answer_version="one")
            await store.ignore_artist_update("artist", answer_version="two")
            assert await store.ignored_artist_updates() == activity_store.ignored_artist_updates()
            assert activity_store.ignored_artist_updates()["artist"].answer_version == "two"
            assert await store.unignore_artist_update("artist")
            assert not await store.unignore_artist_update("artist")
            assert activity_store.ignored_artist_updates() == {}
        finally:
            await store.close()

    asyncio.run(run())
