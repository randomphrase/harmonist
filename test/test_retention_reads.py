"""Retention SQL is owned; policy and JSON work stay in the file worker.

Storage/file tests can hold the read before eviction, inspect which backups
survive and prove shutdown ownership. Browser output cannot see this boundary.
"""

import asyncio
import logging
import os
import sqlite3
import threading
from functools import partial

import aiosqlite
import pytest

from harmonist import activity, activity_store, artwork_store, audit, background, nfo_history
from harmonist.web.artist_work import ArtistWork
from test.helpers import start_file_write
from test.test_artwork_store import _album_action, _image, _replaced, _replaced_artists
from test.test_async_shutdown import checkpoint


@pytest.fixture(autouse=True)
def store(tmp_path):
    activity_store.init(tmp_path / "activity.db")
    artwork_store.configure(tmp_path / "artwork", keep_per_album=1)
    yield
    artwork_store.configure(None)


@pytest.mark.parametrize("memory", [False, True])
def test_retention_reads_owned_sql_and_groups_current_history_off_loop(monkeypatch, memory):
    if memory:
        activity_store.init_memory()
    _replaced("album-a", _image(0))
    _album_action("album-a", [_image(1), _image(2)])
    _replaced("album-b", _image(3))
    _replaced_artists("artist", _image(5))
    expected = activity_store.artwork_backups()

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        await audit.record_async(jobs.store.events, "test.open")
        loop_thread = threading.get_ident()
        loads = activity_store.json.loads
        parsed = []

        def decode(payload, *args, **kwargs):
            assert threading.get_ident() != loop_thread, "History JSON parsed on the event loop"
            parsed.append(payload)
            return loads(payload, *args, **kwargs)

        def forbidden():
            pytest.fail("retention entered synchronous SQLite")

        try:
            with monkeypatch.context() as patch, background.using(jobs):
                patch.setattr(activity_store, "_ensure", forbidden)
                patch.setattr(activity_store.json, "loads", decode)
                assert await jobs.io.run(activity_store.artwork_backups) == expected
                assert await jobs.io.run(artwork_store.protected_digests) == frozenset(
                    artwork_store.digest(_image(i)) for i in (1, 2, 3, 5)
                )
                await jobs.write_io.run(partial(_album_action, "album-a", [_image(4)]))
                assert await jobs.io.run(artwork_store.protected_digests) == frozenset(
                    artwork_store.digest(_image(i)) for i in (3, 4, 5)
                )
            assert parsed
            # The same owner must reconnect after a demo database replacement.
            activity_store.init_memory()
            with background.using(jobs):
                assert await jobs.io.run(artwork_store.protected_digests) == frozenset()
        finally:
            await jobs.close()

    asyncio.run(run())


def _retention_sql(args):
    return args and isinstance(args[0], str) and "FROM tag_changes c JOIN events e" in args[0]


class HeldRetention:
    def __init__(self, monkeypatch, *, fail=False):
        self.entered, self.release = asyncio.Event(), asyncio.Event()
        execute = aiosqlite.Connection._execute

        async def held(conn, fn, *args, **kwargs):
            if _retention_sql(args):
                self.entered.set()
                await asyncio.wait_for(self.release.wait(), 5)
                if fail:
                    raise sqlite3.OperationalError("retention read unavailable")
            return await execute(conn, fn, *args, **kwargs)

        monkeypatch.setattr(aiosqlite.Connection, "_execute", held)


@pytest.mark.parametrize("stop_before_read", [False, True])
@pytest.mark.parametrize("fail", [False, True])
def test_cap_eviction_keeps_accepted_ownership_and_audit_through_shutdown(
    tmp_path, monkeypatch, caplog, stop_before_read, fail
):
    old, spare, pending = (_image(i) for i in (1, 2, 3))
    artwork_store.keep_all([(old, "image/jpeg"), (spare, "image/jpeg")])
    old_key, spare_key, pending_key = (artwork_store.digest(i) for i in (old, spare, pending))
    old_path, spare_path = artwork_store.path_for(old_key), artwork_store.path_for(spare_key)
    assert old_path and spare_path
    os.utime(old_path, (100, 100))
    os.utime(spare_path, (200, 200))
    _replaced("album-a", old)
    artwork_store.configure(tmp_path / "artwork", max_bytes=2 * len(old), keep_per_album=1)
    folder = tmp_path / "Album"

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        loop = asyncio.get_running_loop()
        entered, allow = asyncio.Event(), threading.Event()
        held = HeldRetention(monkeypatch, fail=fail)
        outcomes, actions = [], []

        def write():
            with activity_store.action() as action:
                actions.append(action)
                audit.record("write.intent", album_id="album-a")
                loop.call_soon_threadsafe(entered.set)
                assert allow.wait(5), "test did not release the accepted writer"
                outcomes.append(artwork_store.keep_all([(pending, "image/jpeg")]))
                activity.info("Backups kept", album_id="album-a")

        try:
            assert await start_file_write(jobs, [folder], write) is None
            await asyncio.wait_for(entered.wait(), 5)
            if stop_before_read:
                jobs.stop()
            allow.set()
            await asyncio.wait_for(held.entered.wait(), 5)
            assert old_path.exists() and spare_path.exists()
            assert outcomes == [] and jobs.writes.writing([folder])
            assert await start_file_write(
                jobs, [folder], lambda: pytest.fail("overlapping writer ran")
            )
            assert await asyncio.wait_for(jobs.io.run(lambda: "free"), 1) == "free"
            closing = asyncio.create_task(jobs.close())
            await checkpoint()
            assert not closing.done()
            closing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await closing
            assert jobs.writes.writing([folder])
            held.release.set()
            await asyncio.wait_for(jobs.close(), 5)
        finally:
            allow.set()
            held.release.set()
            await jobs.close()

        assert outcomes == [frozenset({pending_key})]
        assert not jobs.writes.any_writing()
        assert artwork_store.path_for(pending_key) is not None
        # Existing failure policy: the hard cap wins, with oldest-first eviction.
        assert old_path.exists() is not fail
        assert spare_path.exists() is fail
        evicted = old_key if fail else spare_key
        events = [e for e in activity_store.recent(50) if e.action_id == actions[0]]
        assert any(
            e.message.startswith("artwork.evict") and evicted[:12] in e.message for e in events
        )
        assert any(e.message == "Backups kept" for e in events)

    asyncio.run(run())
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == int(fail)
    if fail:
        assert errors[0].exc_info and "retention read unavailable" in str(errors[0].exc_info[1])


def test_an_accepted_artists_image_still_keeps_the_old_one_through_shutdown(tmp_path):
    """The app stops its jobs before it drains the artist writes it accepted
    (#1400), and with no copy kept one of those would replace nothing. The store
    is over its cap, so what to keep has to be read to make room."""
    old, new, spare = (_image(i) for i in (1, 2, 3))
    folder = tmp_path / "Artist"
    folder.mkdir()
    (folder / "artist.nfo").write_text("<artist><name>Artist</name></artist>")
    (folder / "artist.jpg").write_bytes(old)
    artwork_store.keep_all([(spare, "image/jpeg")])
    artwork_store.configure(tmp_path / "artwork", max_bytes=len(old) + 100, keep_per_album=1)
    replace = partial(
        nfo_history.write,
        folder / "artist.nfo",
        root=tmp_path,
        expected=(folder / "artist.nfo").read_bytes(),
        wanted={},
        picture=nfo_history.NewPicture(new, nfo_history.PictureCredit("fanart.tv", "")),
        replacing=nfo_history.Shown(folder / "artist.jpg", artwork_store.digest(old)),
    )

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        with background.using(jobs):
            work = ArtistWork()
        loop = asyncio.get_running_loop()
        entered, allow = asyncio.Event(), threading.Event()

        def write():
            loop.call_soon_threadsafe(entered.set)
            assert allow.wait(5), "test did not release the accepted writer"
            return replace()

        try:
            with background.using(jobs):
                writing = asyncio.create_task(work.write(folder / "artist.nfo", write))
            await asyncio.wait_for(entered.wait(), 5)
            jobs.stop()
            work.stop()
            allow.set()
            written = await asyncio.wait_for(writing, 5)
            assert written is not None and written.picture == "artist.jpg"
        finally:
            allow.set()
            await work.close()
            await jobs.close()

    asyncio.run(run())
    assert (folder / "artist.jpg").read_bytes() == new
    copy = artwork_store.path_for(artwork_store.digest(old))
    assert copy is not None and copy.read_bytes() == old
    assert artwork_store.path_for(artwork_store.digest(spare)) is None


def test_queued_retention_read_cancels_without_executing_sql(monkeypatch):
    async def run():
        jobs = background.Jobs(workers=1)
        entered, release = asyncio.Event(), asyncio.Event()
        executed = []
        execute = aiosqlite.Connection._execute

        async def observed(conn, fn, *args, **kwargs):
            if _retention_sql(args):
                executed.append(True)
            return await execute(conn, fn, *args, **kwargs)

        monkeypatch.setattr(aiosqlite.Connection, "_execute", observed)

        async def hold(conn):
            entered.set()
            await asyncio.wait_for(release.wait(), 5)

        blocker = asyncio.create_task(jobs.store._db.run(hold, write=False))
        reader = None
        try:
            await asyncio.wait_for(entered.wait(), 5)
            reader = asyncio.create_task(jobs.store.artwork_backup_rows())
            await checkpoint()
            assert len(jobs.store._db._pending) == 2
            reader.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reader
            release.set()
            await asyncio.wait_for(jobs.close(), 5)
            assert executed == []
        finally:
            release.set()
            await asyncio.gather(blocker, *([reader] if reader else []), return_exceptions=True)
            await jobs.close()

    asyncio.run(run())


def test_malformed_retention_detail_is_reported_and_valid_backups_survive(monkeypatch, caplog):
    bad = _replaced("album-a", _image(1))
    _replaced("album-b", _image(2))
    bad_artists = _replaced_artists("artist", _image(3))
    activity_store._ensure().execute(
        "UPDATE tag_changes SET changes = '{bad' WHERE event_id = ?", (bad,)
    )
    activity_store._ensure().execute(
        "UPDATE nfo_changes SET picture = '{bad \"replaced\"' WHERE event_id = ?", (bad_artists,)
    )
    activity_store._ensure().commit()
    activity.install_log_handler()

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        try:
            with background.using(jobs):
                assert await jobs.io.run(artwork_store.protected_digests) == frozenset(
                    {artwork_store.digest(_image(2))}
                )
        finally:
            await jobs.close()

    asyncio.run(run())
    assert "unreadable JSON" in caplog.text
