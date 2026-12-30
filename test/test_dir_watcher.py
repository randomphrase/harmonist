"""Tests for the music-dir file watcher (web/dir_watcher.py)."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import timedelta
from pathlib import Path

from harmonist import activity, activity_store
from harmonist.web.dir_watcher import watch_music_dir
from harmonist.web.scan_runner import ScanRunner
from test.test_artist_web import ALICE
from test.test_nfo_inventory import write_nfo


async def _wait(predicate, *, timeout_ticks: int = 400) -> None:
    for _ in range(timeout_ticks):
        if predicate():
            return
        await asyncio.sleep(0.01)


def test_watcher_rescans_after_change(tmp_path, io_workers, event_writer):
    music = tmp_path / "music"
    music.mkdir()
    calls: list[set[Path]] = []
    stop = asyncio.Event()

    async def go() -> None:
        task = asyncio.create_task(
            watch_music_dir(
                music,
                calls.append,
                settle=timedelta(seconds=0.2),
                stop_event=stop,
                io=io_workers,
                events=event_writer,
            )
        )
        await asyncio.sleep(0.3)  # let awatch start watching
        (music / "Artist").mkdir()
        (music / "Artist" / "track.flac").write_bytes(b"data")
        await _wait(lambda: bool(calls))
        stop.set()
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert calls, "a change should trigger a rescan after the settle delay"
    observed = {path for batch in calls for path in batch}
    assert {music, music / "Artist", music / "Artist" / "track.flac"} & observed


def test_watcher_coalesces_a_burst_into_one_rescan(tmp_path, io_workers, event_writer):
    """Several changes in quick succession settle into a single rescan."""
    music = tmp_path / "music"
    music.mkdir()
    calls: list[set[Path]] = []
    stop = asyncio.Event()

    async def go() -> None:
        task = asyncio.create_task(
            watch_music_dir(
                music,
                calls.append,
                settle=timedelta(seconds=0.4),
                stop_event=stop,
                io=io_workers,
                events=event_writer,
            )
        )
        await asyncio.sleep(0.3)
        # A burst of writes well within the settle window.
        for i in range(5):
            (music / f"track{i}.flac").write_bytes(b"data")
            await asyncio.sleep(0.03)
        await _wait(lambda: bool(calls))
        await asyncio.sleep(0.3)  # ensure no second (late) fire
        stop.set()
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert len(calls) == 1, f"a settled burst should rescan exactly once, got {len(calls)}"
    assert calls[0]


def test_a_link_to_an_ancestor_stops_a_polling_watcher_but_not_a_scan(
    tmp_path, monkeypatch, caplog, io_workers, event_writer
):
    """Polling follows the link round until the filesystem refuses (#1421). It
    says it has stopped, and a scan, which follows no folder link, finds what
    changed since."""
    monkeypatch.setenv("WATCHFILES_FORCE_POLLING", "true")
    activity_store.init(tmp_path / "activity.db")
    activity.install_log_handler()
    music = tmp_path / "music"
    nfo = write_nfo(music, "Artist", ALICE)
    (nfo.parent / "up").symlink_to("..", target_is_directory=True)
    runner = ScanRunner(music)
    runner.refresh_now()

    async def go() -> None:
        async with asyncio.timeout(5):
            await watch_music_dir(music, lambda paths: None, io=io_workers, events=event_writer)

    asyncio.run(go())
    assert "File system loop found" in caplog.text
    [event] = activity_store.recent(10)
    assert event.level is activity.Level.ERROR
    assert "File watcher stopped" in event.message

    write_nfo(music, "Artist", ALICE, "Edited")
    runner.refresh_now()
    assert runner.nfo_inventory().paths == (nfo,)
    result = runner.nfo_inventory().for_artist(ALICE)
    assert result.errors == ()
    assert result.profile is not None and result.profile.name == "Edited"


def test_watcher_no_op_when_dir_missing(tmp_path, io_workers, event_writer):
    calls: list[int] = []

    async def go() -> None:
        # Returns immediately (not a directory) without scheduling anything.
        await watch_music_dir(
            tmp_path / "does-not-exist",
            lambda paths: calls.append(1),
            io=io_workers,
            events=event_writer,
            settle=timedelta(seconds=0.1),
        )

    asyncio.run(go())
    assert calls == []
