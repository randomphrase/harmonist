"""Listing/routing bookmarks use owned async reads and one snapshot per response."""

import asyncio
import logging
import sqlite3
import threading
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI, Request

from harmonist import activity, activity_store, artist_updates, background, live_counts
from harmonist.formats.owned import Significance
from harmonist.job_store import JobStore
from harmonist.web import main
from test.test_artist_identify import CAROL, identify
from test.test_artist_update_inbox import CAROLINE, route
from test.test_artist_update_page import carol
from test.test_artist_web import artist_client
from test.test_update_routing import _flagged_library, cfg, client

__all__ = ["artist_client", "carol", "cfg", "client", "identify"]


def deny_legacy_bookmarks():
    """Only the legacy connection is unavailable; the shared database is healthy."""
    conn = activity_store._ensure()

    def authorize(action, table, column, database, trigger):
        if action == sqlite3.SQLITE_READ and table in {"gardener_ignores", "artist_ignores"}:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    conn.set_authorizer(authorize)
    return conn


@pytest.mark.parametrize("path", ["/", "/tasks", "/library", "/status", "/settings"])
def test_album_listing_uses_bookmarks_without_the_legacy_connection(client, cfg, monkeypatch, path):
    albums = _flagged_library(cfg, monkeypatch, {"Muted": Significance.STRUCTURE})
    # The fixture bypasses ScanRunner, which normally publishes these counts.
    live_counts.reset_from(albums)
    activity_store.ignore_update(albums[0].id, release_version="v1")
    conn = deny_legacy_bookmarks()
    try:
        response = client.get(path, params={"filter": "update-structure"})
        assert response.status_code == 200
        if path == "/status":
            assert response.json()["counts"]["inbox"] == 0
        elif path == "/settings":
            assert not any(response.context["waiting_by_level"].values())
        else:
            if path in {"/", "/tasks"}:
                assert response.context["updates"] == []
            if path in {"/", "/library"}:
                assert response.context["rows"] == []
    finally:
        conn.set_authorizer(None)


@pytest.mark.parametrize("path", ["/", "/tasks", "/artists", f"/artist/{CAROL}", "/status"])
def test_artist_listing_uses_bookmarks_without_the_legacy_connection(carol, monkeypatch, path):
    browser, _file, _key, lookup = carol
    monkeypatch.setattr(browser.app.state.reconcile_runner, "start", Mock(return_value=False))
    route(browser, Significance.IDENTITY)
    activity_store.store_artist(CAROL, CAROLINE)
    stored = activity_store.cached_artist(CAROL)
    assert stored is not None
    version = artist_updates.answer_version(stored)
    assert version is not None
    activity_store.ignore_artist_update(CAROL, answer_version=version)
    expected_count = browser.get("/status").json()["counts"]["inbox"]
    conn = deny_legacy_bookmarks()
    try:
        response = browser.get(path, params={"updates": "any"})
        assert response.status_code == 200
        if path in {"/", "/tasks"}:
            assert response.context["artist_update_cards"] == []
        elif path == "/artists":
            assert response.context["artists_view"]["rows"] == []
        elif path == "/status":
            assert response.json()["counts"]["inbox"] == expected_count
        else:
            assert response.context["artist_ignore"] is True
        lookup.assert_not_called()
    finally:
        conn.set_authorizer(None)


def test_index_reuses_bookmark_snapshots_for_cards_filters_and_counts(carol, monkeypatch):
    browser, _file, _key, _lookup = carol
    reads = []

    def traced(sql):
        if sql.startswith("SELECT") and any(
            name in sql for name in ("gardener_ignores", "artist_ignores")
        ):
            reads.append(sql)

    opened = activity_store.open_async_connection

    def connect():
        conn = opened()
        conn.set_trace_callback(traced)
        return conn

    monkeypatch.setattr(activity_store, "open_async_connection", connect)
    conn = activity_store._ensure()
    conn.set_trace_callback(traced)
    try:
        assert browser.get("/").status_code == 200
        assert sum("gardener_ignores" in sql for sql in reads) == 1
        assert sum("artist_ignores" in sql for sql in reads) == 1
    finally:
        conn.set_trace_callback(None)


def test_listing_bookmarks_finish_while_file_worker_and_legacy_database_are_busy():
    activity_store.ignore_update("album", release_version="release")
    activity_store.ignore_artist_update("artist", answer_version="answer")
    expected = (activity_store.ignored_updates(), activity_store.ignored_artist_updates())

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        app = FastAPI()
        app.state.scan_runner = SimpleNamespace(jobs=jobs)
        request = Request({"type": "http", "app": app})
        await jobs.store.ignored_updates()  # Connection setup precedes lock contention.
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()

        def occupy():
            with activity_store._LOCK:
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(15), "test did not release the file worker"

        worker = asyncio.create_task(jobs.io.run(occupy))
        reads = None
        try:
            await asyncio.wait_for(entered.wait(), 5)
            reads = asyncio.gather(main._album_bookmarks(request), main._artist_bookmarks(request))
            done, _ = await asyncio.wait({reads}, timeout=2)
            assert reads in done, "listing bookmarks waited for file workers or legacy SQLite"
            assert tuple(reads.result()) == expected
            assert not worker.done()
        finally:
            release.set()
            await asyncio.wait_for(worker, 5)
            if reads is not None:
                await asyncio.wait_for(reads, 5)
            await jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize("failed_table", ["gardener_ignores", "artist_ignores"])
def test_failed_listing_read_only_exposes_its_own_family_and_recovers(monkeypatch, failed_table):
    activity.install_log_handler()
    activity_store.ignore_update("album", release_version="release")
    activity_store.ignore_artist_update("artist", answer_version="answer")
    expected = (activity_store.ignored_updates(), activity_store.ignored_artist_updates())
    unavailable = threading.Event()
    unavailable.set()
    opened = activity_store.open_async_connection

    def connect():
        conn = opened()

        def authorize(action, table, column, database, trigger):
            if unavailable.is_set() and action == sqlite3.SQLITE_READ and table == failed_table:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        conn.set_authorizer(authorize)
        return conn

    monkeypatch.setattr(activity_store, "open_async_connection", connect)

    async def run():
        jobs = background.Jobs()
        jobs.attach_loop()
        try:
            albums = await main._ignored_updates(jobs)
            artists = await main._ignored_artist_updates(jobs)
            assert albums == ({} if failed_table == "gardener_ignores" else expected[0])
            assert artists == ({} if failed_table == "artist_ignores" else expected[1])
            message = (
                "could not read which artist updates are ignored"
                if failed_table == "artist_ignores"
                else "could not read which updates are ignored"
            )
            assert any(
                message in entry.message and entry.level is activity.Level.ERROR
                for entry in activity.recent(20)
            )
            unavailable.clear()
            assert await main._ignored_updates(jobs) == expected[0]
            assert await main._ignored_artist_updates(jobs) == expected[1]
        finally:
            unavailable.clear()
            await jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize("memory", [False, True])
def test_artist_bookmarks_share_sync_writes_preserve_bad_dates_and_follow_reset(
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
    activity_store.ignore_artist_update("artist", answer_version="first")
    activity_store._ensure().execute("UPDATE artist_ignores SET ignored_at = 'broken'")

    async def run():
        store = JobStore()
        try:
            rows = await store.ignored_artist_updates()
            assert rows == activity_store.ignored_artist_updates()
            assert rows == {
                "artist": activity_store.IgnoredArtistUpdate(
                    "artist", "first", datetime.fromtimestamp(0, UTC)
                )
            }
            activity_store.ignore_artist_update("artist", answer_version="newer")
            activity_store.ignore_artist_update("second", answer_version="second")
            assert await store.ignored_artist_updates() == activity_store.ignored_artist_updates()
            assert activity_store.unignore_artist_update("artist")
            assert set(await store.ignored_artist_updates()) == {"second"}
            reset()
            assert await store.ignored_artist_updates() == {}
            activity_store.ignore_artist_update("replacement", answer_version="after-reset")
            assert await store.ignored_artist_updates() == activity_store.ignored_artist_updates()
        finally:
            await store.close()

    asyncio.run(run())
    warnings = [r for r in caplog.records if "artist_ignores row artist" in r.message]
    assert len(warnings) == 2
    assert all(r.levelno == logging.WARNING and getattr(r, "_activity", False) for r in warnings)
