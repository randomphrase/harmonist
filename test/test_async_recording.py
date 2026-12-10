"""Runtime recording and fallback I/O must leave the application loop free."""

from __future__ import annotations

import asyncio
import logging
import shutil
import threading
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import aiosqlite
import httpx
import pytest
from starlette.requests import Request

from harmonist import activity, activity_store, auto_apply, cover_art, derived, mb_lookup
from harmonist.tagger import PicardCompatibleTagger
from harmonist.web import dir_watcher, periodic
from harmonist.web import main as web_main
from harmonist.web.artist_work import ArtistWork
from harmonist.web.scan_runner import ScanRunner
from test.test_artwork_auto_apply import _archive, _art, _config, _library, _no_requests, _routing
from test.test_async_shutdown import checkpoint
from test.test_web import cfg

__all__ = ["cfg"]


class HeldIO:
    """Hold off-loop calls; let a broken on-loop call return and fail visibly."""

    def __init__(self, fn):
        self.fn = fn
        self.loop = asyncio.get_running_loop()
        self.loop_thread = threading.get_ident()
        self.entered = asyncio.Event()
        self.release = threading.Event()
        self.on_loop = []

    def __call__(self, *args, **kwargs):
        on_loop = threading.get_ident() == self.loop_thread
        self.on_loop.append(on_loop)
        self.loop.call_soon_threadsafe(self.entered.set)
        if not on_loop:
            assert self.release.wait(5), "test did not release held I/O"
        return self.fn(*args, **kwargs)

    async def reached(self):
        await asyncio.wait_for(self.entered.wait(), 5)
        assert not any(self.on_loop), "blocking I/O ran on the event loop"


class HeldSQL:
    """Pause a real SQL operation after the database owner has accepted it."""

    def __init__(self, monkeypatch, *, discovery_read=False):
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        execute = aiosqlite.Connection._execute

        async def observed(conn, fn, *args, **kwargs):
            sql = args[0] if args and isinstance(args[0], str) else ""
            wanted = (
                "SELECT DISTINCT album_id FROM events" if discovery_read else "INSERT INTO events"
            )
            if sql.startswith(wanted):
                self.entered.set()
                await asyncio.wait_for(self.release.wait(), 5)
            return await execute(conn, fn, *args, **kwargs)

        monkeypatch.setattr(aiosqlite.Connection, "_execute", observed)

    async def reached(self):
        await asyncio.wait_for(self.entered.wait(), 5)


@pytest.mark.parametrize("phase", ["discovery-read", "discovery-write", "nfo-error", "scan-error"])
def test_scan_recording_is_off_loop_and_drained(tmp_path, monkeypatch, phase):
    activity_store.init(tmp_path / "activity.db")
    activity.install_log_handler()
    music = tmp_path / "music"
    album = music / "Artist" / "Album"
    album.mkdir(parents=True)
    shutil.copy(Path(__file__).parent / "fixtures" / "sine.m4a", album / "track.m4a")
    if phase == "nfo-error":
        (album.parent / "artist.nfo").write_text("<artist>broken")
    runner = ScanRunner(music)

    async def run():
        if phase == "scan-error":

            async def broken(**kwargs):
                raise OSError("scan failed")

            monkeypatch.setattr(runner, "_scan_once", broken)
        held = HeldSQL(monkeypatch, discovery_read=phase == "discovery-read")
        with activity_store.action() as request_action:
            runner.attach_loop()
        try:
            await held.reached()
            assert not runner._task.done()
            assert await asyncio.wait_for(runner._io.run(lambda: "free"), 1) == "free"
            closing = asyncio.create_task(runner.close())
            await checkpoint()
            assert not closing.done(), "shutdown abandoned scan recording"
            held.release.set()
            await asyncio.wait_for(closing, 5)
        finally:
            held.release.set()
            await runner.close()
            await runner.jobs.close()
        events = activity_store.recent(20)
        if phase == "scan-error":
            assert any("library scan failed" in e.message for e in events)
        else:
            discovery = [e for e in events if e.message.startswith("album.discovered")]
            tracking = [e for e in events if e.message == "Started tracking"]
            assert len(discovery) == len(tracking) == 1
            assert discovery[0].action_id == tracking[0].action_id is not None
            assert discovery[0].action_id != request_action
            if phase == "nfo-error":
                assert any("Could not read artist NFO" in e.message for e in events)

    asyncio.run(run())


def test_scan_discovery_waits_for_real_database_contention_off_loop(tmp_path, monkeypatch):
    activity_store.init(tmp_path / "activity.db")
    music = tmp_path / "music"
    album = music / "Album"
    album.mkdir(parents=True)
    shutil.copy(Path(__file__).parent / "fixtures" / "sine.m4a", album / "track.m4a")
    runner = ScanRunner(music)

    async def run():
        loop = asyncio.get_running_loop()
        locked, entered = asyncio.Event(), asyncio.Event()
        release = threading.Event()
        released = []
        read = activity_store.open_async_connection

        def contend():
            with activity_store._LOCK:
                loop.call_soon_threadsafe(locked.set)
                released.append(release.wait(5))

        def observed():
            loop.call_soon_threadsafe(entered.set)
            return read()

        thread = threading.Thread(target=contend)
        thread.start()
        try:
            await asyncio.wait_for(locked.wait(), 5)
            monkeypatch.setattr(activity_store, "open_async_connection", observed)
            runner.attach_loop()
            await asyncio.wait_for(entered.wait(), 10)
            assert not released, "loop could not respond until database contention ended"
            assert not runner._task.done()
            release.set()
            await asyncio.wait_for(runner.close(), 5)
        finally:
            release.set()
            await runner.close()
            await asyncio.to_thread(thread.join, 5)
        assert released == [True]
        assert len(activity_store.already_discovered([runner.albums()[0].id])) == 1

    asyncio.run(run())


def test_automatic_artwork_plan_cold_reads_off_loop(tmp_path, monkeypatch, io_workers):
    activity_store.init(tmp_path / "activity.db")
    cover_art.configure_cache(tmp_path / "caa")
    _archive()
    routing = _routing()
    album = _library(tmp_path / "music", routing, Bare=None)["Bare"]
    _no_requests(monkeypatch)
    derived.reset()

    async def run():
        held = HeldIO(activity_store.derived_images)
        monkeypatch.setattr(activity_store, "derived_images", held)
        applying = asyncio.create_task(
            auto_apply.apply_due(
                [album],
                _config(tmp_path / "music", routing),
                PicardCompatibleTagger(),
                {},
                io=io_workers,
                write_io=io_workers,
            )
        )
        try:
            await held.reached()
            assert not applying.done()
            held.release.set()
            result = await asyncio.wait_for(applying, 5)
            assert result.artwork == 1
            assert _art(album) is not None
        finally:
            held.release.set()
            await asyncio.gather(applying, return_exceptions=True)
            await io_workers.close()

    try:
        asyncio.run(run())
    finally:
        cover_art.configure_cache(None)
        derived.reset()


@pytest.mark.parametrize("kind", ["timer", "missing-directory", "watcher-error"])
def test_background_failure_recording_is_off_loop(
    tmp_path, monkeypatch, kind, io_workers, event_writer
):
    activity_store.init(tmp_path / "activity.db")
    activity.install_log_handler()

    async def run():
        held = HeldSQL(monkeypatch)

        def broken():
            raise OSError("background failure")

        async def events(*args, **kwargs):
            broken()
            yield set()

        monkeypatch.setattr(dir_watcher, "awatch", events)
        stop = asyncio.Event()
        if kind == "timer":
            task = asyncio.create_task(
                periodic.run_periodically(
                    timedelta(milliseconds=1),
                    broken,
                    name="test",
                    stop_event=stop,
                    events=event_writer,
                )
            )
        else:
            path = tmp_path / "missing" if kind == "missing-directory" else tmp_path
            task = asyncio.create_task(
                dir_watcher.watch_music_dir(
                    path, lambda paths: None, io=io_workers, events=event_writer
                )
            )
        try:
            await held.reached()
            stop.set()
            held.release.set()
            await asyncio.wait_for(task, 5)
        finally:
            stop.set()
            held.release.set()
            await asyncio.wait_for(task, 5)
        assert len(activity_store.recent(10)) == 1

    asyncio.run(run())


@pytest.mark.parametrize("flag", ["_activity", "_diagnostic"])
def test_log_only_diagnostics_do_not_acquire_the_activity_store_handler_lock(monkeypatch, flag):
    activity.install_log_handler()
    handler = next(
        h
        for h in logging.getLogger("harmonist").handlers
        if isinstance(h, activity._ActivityLogHandler)
    )
    lock = handler.lock
    loop_thread = threading.get_ident()

    class Guard:
        def __enter__(self):
            assert threading.get_ident() != loop_thread, (
                "log-only message waited for the store handler"
            )
            return lock.__enter__()

        def __exit__(self, *args):
            return lock.__exit__(*args)

    monkeypatch.setattr(handler, "lock", Guard())

    async def run():
        logging.getLogger("harmonist.test").error("diagnostic only", extra={flag: True})

    asyncio.run(run())


@pytest.mark.parametrize("error", [TimeoutError(), mb_lookup.MBError("service failed")])
def test_artist_refresh_error_recording_leaves_health_responsive(cfg, monkeypatch, error):
    app = web_main.create_app(cfg)
    monkeypatch.setattr(web_main, "_artist_due", AsyncMock(return_value="artist"))
    monkeypatch.setattr(web_main, "_shared_artist_read", AsyncMock(side_effect=error))

    async def run():
        held = HeldSQL(monkeypatch)
        request = Request({"type": "http", "app": app})
        with activity_store.action() as action:
            checking = asyncio.create_task(web_main._check_artist(request, "artist"))
        try:
            await held.reached()
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
            ) as browser:
                assert (await asyncio.wait_for(browser.get("/healthz"), 5)).status_code == 200
            checking.cancel()
            held.release.set()
            with pytest.raises(asyncio.CancelledError):
                await checking
        finally:
            held.release.set()
            await asyncio.gather(checking, return_exceptions=True)
        events = activity_store.recent(20)
        assert any(
            e.action_id == action and e.level is activity_store.Level.WARNING for e in events
        )

    asyncio.run(run())


def test_accepted_artist_failure_records_off_loop_before_shutdown(tmp_path, monkeypatch):
    activity_store.init(tmp_path / "activity.db")
    activity.install_log_handler()

    async def run():
        work = ArtistWork()
        held = HeldSQL(monkeypatch)

        def broken():
            raise ValueError("write failed")

        writer = asyncio.create_task(work.write(tmp_path / "artist.nfo", broken))
        try:
            await held.reached()
            closing = asyncio.create_task(work.close())
            await checkpoint()
            assert not closing.done()
            held.release.set()
            await asyncio.wait_for(closing, 5)
            with pytest.raises(ValueError, match="write failed"):
                await writer
        finally:
            held.release.set()
            await work.close()
            await asyncio.gather(writer, return_exceptions=True)
        assert any("Accepted artist write failed" in e.message for e in activity_store.recent(20))

    asyncio.run(run())


def test_cookie_upload_leaves_health_responsive_and_drains_after_cancel(cfg, monkeypatch):
    app = web_main.create_app(cfg)
    content = "# Netscape HTTP Cookie File\n.bandcamp.com\tTRUE\t/\tTRUE\t0\tidentity\ttest\n"

    async def run():
        held = HeldIO(Path.write_text)
        monkeypatch.setattr(Path, "write_text", lambda path, *a, **kw: held(path, *a, **kw))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
            headers={"HX-Request": "true"},
        ) as browser:
            saving = asyncio.create_task(
                browser.post("/bandcamp/cookies", data={"cookies_text": content})
            )
            try:
                await held.reached()
                assert (await asyncio.wait_for(browser.get("/healthz"), 5)).status_code == 200
                saving.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await saving
                closing = asyncio.create_task(app.state.scan_runner.jobs.close())
                await checkpoint()
                assert not closing.done()
                held.release.set()
                await asyncio.wait_for(closing, 5)
            finally:
                held.release.set()
                await asyncio.gather(saving, return_exceptions=True)
                await app.state.scan_runner.jobs.close()
        assert cfg.cookies_file.read_text() == content

    asyncio.run(run())


def test_concurrent_cookie_uploads_finish_one_write_before_starting_the_next(cfg, monkeypatch):
    app = web_main.create_app(cfg)

    async def run():
        loop = asyncio.get_running_loop()
        first_entered, second_waiting = asyncio.Event(), asyncio.Event()
        release = threading.Event()
        lock = threading.Lock()
        write = Path.write_text

        class ObservedLock:
            def __enter__(self):
                if lock.locked():
                    loop.call_soon_threadsafe(second_waiting.set)
                lock.acquire()

            def __exit__(self, *args):
                lock.release()

        def held(path, content, **kwargs):
            if content == "first":
                loop.call_soon_threadsafe(first_entered.set)
                assert release.wait(5)
            else:
                assert release.is_set(), "cookie saves overlapped on the same file"
            return write(path, content, **kwargs)

        monkeypatch.setattr(web_main, "_cookie_write_lock", ObservedLock(), raising=False)
        monkeypatch.setattr(Path, "write_text", held)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
            headers={"HX-Request": "true"},
        ) as browser:
            first = asyncio.create_task(
                browser.post("/bandcamp/cookies", data={"cookies_text": "first"})
            )
            tasks: list[asyncio.Task[Any]] = [first]
            try:
                await asyncio.wait_for(first_entered.wait(), 5)
                second = asyncio.create_task(
                    browser.post("/bandcamp/cookies", data={"cookies_text": "second"})
                )
                blocked = asyncio.create_task(asyncio.wait_for(second_waiting.wait(), 5))
                tasks.extend([second, blocked])
                done, _ = await asyncio.wait({second, blocked}, return_when=asyncio.FIRST_COMPLETED)
                if second in done:
                    await second
                    pytest.fail("second save finished before the first write was released")
                await blocked
                release.set()
                assert (await asyncio.wait_for(first, 5)).status_code == 200
                assert (await asyncio.wait_for(second, 5)).status_code == 200
            finally:
                release.set()
                for task in tasks:
                    if task is not first:
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await app.state.scan_runner.jobs.close()
        assert cfg.cookies_file.read_text() == "second"

    asyncio.run(run())
