"""Owned native event writes: contention, correlation, logging and completion.

The async/storage rung can hold SQL and inspect worker capacity and real rows;
HTML or a browser cannot establish these ordering and shutdown guarantees.
"""

import asyncio
import logging
import sqlite3
import threading
from functools import partial

import aiosqlite
import pytest

from harmonist import activity, activity_store, audit, background
from harmonist.artist_store import ArtistStore
from harmonist.job_store import JobStore
from test.test_async_recording import HeldSQL
from test.test_async_shutdown import checkpoint


@pytest.mark.parametrize("owner", [JobStore, ArtistStore])
@pytest.mark.parametrize("memory", [False, True])
def test_async_events_share_identity_detail_and_reset_with_sync_writers(tmp_path, owner, memory):
    def reset():
        if memory:
            activity_store.init_memory()
        else:
            activity_store.init(tmp_path / "activity.db")

    reset()

    async def run():
        store = owner()
        try:
            with activity_store.action() as action:
                row = await audit.record_async(
                    store.events, "tag.track", album_id="new", file="01.flac"
                )
                assert row is not None
                await asyncio.to_thread(
                    activity_store.record_tag_changes,
                    row,
                    file="01.flac",
                    changes={"TITLE": ["before", "after"]},
                )
                await activity.record_async(
                    store.events,
                    " Tagged ",
                    album_id="new",
                    album_label="Album",
                    artist_id="artist",
                    artist_label="Artist",
                )
                await asyncio.to_thread(activity.info, "legacy")
            events = activity_store.recent(20)
            assert [event.message for event in events] == [
                "legacy",
                "Tagged",
                "tag.track file=01.flac",
            ]
            assert {event.action_id for event in events} == {action}
            assert events[1].album_label == "Album"
            assert events[1].artist_id == "artist"
            assert events[1].artist_label == "Artist"
            assert activity_store.tag_changes_for([row])[row].file == "01.flac"
            await activity.record_async(store.events, "  ")
            assert len(activity_store.recent(20)) == 3
            # A new in-memory generation must be visible to an already opened
            # owner too; the old database must not receive the next event.
            await asyncio.to_thread(activity_store.init_memory)
            await activity.record_async(store.events, "after reset")
            assert [e.message for e in activity_store.recent(20)] == ["after reset"]
        finally:
            await store.close()

    asyncio.run(run())


def test_sqlite_contention_does_not_take_file_capacity_and_cancelled_record_drains(
    tmp_path, monkeypatch
):
    path = tmp_path / "activity.db"
    activity_store.init(path)

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        entered = asyncio.Event()
        execute = aiosqlite.Connection.execute

        def observed(conn, sql, parameters=None):
            if sql == activity_store.EVENT_INSERT:
                entered.set()
            return execute(conn, sql, parameters)

        monkeypatch.setattr(aiosqlite.Connection, "execute", observed)
        with sqlite3.connect(path, isolation_level=None) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            with activity_store.action() as action:
                recording = asyncio.create_task(
                    activity.record_async(jobs.store.events, "accepted")
                )
            closing = None
            try:
                await asyncio.wait_for(entered.wait(), 5)
                assert await asyncio.wait_for(jobs.io.run(lambda: "files free"), 1) == "files free"
                assert not recording.done()
                recording.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await recording
                closing = asyncio.create_task(jobs.close())
                await checkpoint()
                assert not closing.done(), "close abandoned accepted SQL"
                blocker.execute("ROLLBACK")
                await asyncio.wait_for(closing, 5)
            finally:
                if blocker.in_transaction:
                    blocker.execute("ROLLBACK")
                await asyncio.gather(recording, return_exceptions=True)
                await jobs.close()
            events = activity_store.recent(20)
            assert [(e.message, e.action_id) for e in events] == [("accepted", action)]

    asyncio.run(run())


def test_worker_joins_intent_before_mutation_and_keeps_storage_during_shutdown(
    tmp_path, monkeypatch
):
    activity_store.init(tmp_path / "activity.db")

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        entered, release = asyncio.Event(), asyncio.Event()
        append = jobs.store.events.append

        async def held(event):
            if event.message == "write.intent":
                entered.set()
                await asyncio.wait_for(release.wait(), 5)
            return await append(event)

        monkeypatch.setattr(jobs.store.events, "append", held)
        target = tmp_path / "written"

        def write():
            row = audit.record("write.intent")
            assert row is not None
            assert activity_store.recent(1)[0].message == "write.intent"
            target.write_text("done")
            activity.info("Written")

        with background.using(jobs), activity_store.action() as action:
            worker = asyncio.create_task(jobs.io.run(write))
        closing = None
        try:
            await asyncio.wait_for(entered.wait(), 5)
            assert not target.exists(), "file mutated before its intent was recorded"
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker
            closing = asyncio.create_task(jobs.close())
            await checkpoint()
            assert not closing.done(), "storage closed while a worker still needed it"
            release.set()
            await asyncio.wait_for(closing, 5)
        finally:
            release.set()
            await asyncio.gather(worker, return_exceptions=True)
            await jobs.close()
        assert target.read_text() == "done"
        events = activity_store.recent(20)
        assert [(e.message, e.action_id) for e in events] == [
            ("Written", action),
            ("write.intent", action),
        ]

    asyncio.run(run())


def test_log_mirror_filters_correlates_and_never_waits_on_the_sync_handler_lock(
    tmp_path, monkeypatch
):
    activity_store.init(tmp_path / "activity.db")
    activity.install_log_handler()
    logger = logging.getLogger("harmonist.test.events")
    handler = next(
        h
        for h in logging.getLogger("harmonist").handlers
        if isinstance(h, activity._ActivityLogHandler)
    )
    loop_thread = threading.get_ident()
    lock = handler.lock

    class Guard:
        def __enter__(self):
            assert threading.get_ident() != loop_thread, (
                "async mirror acquired a synchronous I/O lock"
            )
            return lock.__enter__()

        def __exit__(self, *args):
            return lock.__exit__(*args)

    monkeypatch.setattr(handler, "lock", Guard())

    def forbidden(**kwargs):
        pytest.fail("async recording entered synchronous SQLite")

    monkeypatch.setattr(activity_store, "append", forbidden)

    async def run():
        store = JobStore()
        try:
            with activity_store.action() as action:
                await activity.log_async(
                    store.events,
                    partial(
                        logger.warning,
                        "Problem %s",
                        "one",
                        extra={"album_id": "album", "album_label": "Album"},
                    ),
                )
                await activity.log_async(
                    store.events, partial(logger.error, "not news", extra={"_diagnostic": True})
                )
                await activity.log_async(
                    store.events, partial(logger.error, "already stored", extra={"_activity": True})
                )
                await activity.log_async(store.events, partial(activity.info, "Outcome"))
            with activity_store.outside_action():
                await activity.log_async(store.events, partial(activity.info, "Unrelated news"))
            events = activity_store.recent(20)
            assert [e.message for e in events] == ["Unrelated news", "Outcome", "Problem one"]
            assert events[0].action_id is None
            assert [e.action_id for e in events[1:]] == [action, action]
            assert events[2].album_id == "album"
            assert events[2].level is activity_store.Level.WARNING
        finally:
            await store.close()

    asyncio.run(run())


def test_recording_failure_is_loud_nonrecursive_and_does_not_claim_a_row(
    tmp_path, monkeypatch, caplog
):
    activity_store.init(tmp_path / "activity.db")
    activity.install_log_handler()

    async def run():
        store = JobStore()

        async def unavailable(*args, **kwargs):
            raise sqlite3.OperationalError("database unavailable")

        monkeypatch.setattr(store._db, "run", unavailable)
        try:
            assert await audit.record_async(store.events, "write.intent") is None
            await activity.record_async(store.events, "Written")
        finally:
            await store.close()

    asyncio.run(run())
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 2
    assert all("event_store append failed" in r.message and r.exc_info for r in errors)
    assert activity_store.recent(20) == []


def test_formatted_batch_keeps_every_event_and_its_own_action_after_cancellation(
    tmp_path, monkeypatch
):
    activity_store.init(tmp_path / "activity.db")

    async def run():
        store = JobStore()
        held = HeldSQL(monkeypatch)

        def report():
            activity.info("First")
            with activity_store.outside_action():
                activity.info("Unrelated")
            activity.info("Last")

        with activity_store.action() as action:
            task = asyncio.create_task(activity.log_async(store.events, report))
        try:
            await held.reached()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            closing = asyncio.create_task(store.close())
            await checkpoint()
            assert not closing.done()
            held.release.set()
            await asyncio.wait_for(closing, 5)
        finally:
            held.release.set()
            await asyncio.gather(task, return_exceptions=True)
            await store.close()
        assert [(e.message, e.action_id) for e in activity_store.recent(20)] == [
            ("Last", action),
            ("Unrelated", None),
            ("First", action),
        ]

    asyncio.run(run())


def test_background_failure_records_without_a_file_worker(tmp_path, monkeypatch):
    activity_store.init(tmp_path / "activity.db")
    activity.install_log_handler()

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()

        async def forbidden(fn):
            pytest.fail("error reporting occupied a file worker")

        monkeypatch.setattr(jobs.io, "run", forbidden)

        async def broken():
            raise ValueError("failed job")

        try:
            assert jobs.start_async("test", broken)
            await asyncio.wait_for(jobs.wait_idle(), 5)
            assert [e.message for e in activity_store.recent(20)] == ["background test failed"]
        finally:
            await jobs.close()

    asyncio.run(run())


def test_one_failed_row_does_not_drop_later_outcomes_in_a_batch(tmp_path, monkeypatch, caplog):
    activity_store.init(tmp_path / "activity.db")
    execute = aiosqlite.Connection.execute

    def fail_one(conn, sql, parameters=None):
        if sql == activity_store.EVENT_INSERT and parameters[3] == "Broken":
            raise sqlite3.OperationalError("one row failed")
        return execute(conn, sql, parameters)

    monkeypatch.setattr(aiosqlite.Connection, "execute", fail_one)

    def report():
        activity.info("First")
        activity.info("Broken")
        activity.info("Last")

    async def run():
        store = JobStore()
        try:
            await activity.log_async(store.events, report)
        finally:
            await store.close()

    asyncio.run(run())
    assert [e.message for e in activity_store.recent(20)] == ["Last", "First"]
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert "1 event(s)" in errors[0].message
    assert errors[0].exc_info


def test_accepted_queued_event_survives_cancellation_before_it_starts_sql(tmp_path):
    activity_store.init(tmp_path / "activity.db")

    async def run():
        store = JobStore()
        entered, release = asyncio.Event(), asyncio.Event()

        async def hold(conn):
            entered.set()
            await asyncio.wait_for(release.wait(), 5)

        blocker = asyncio.create_task(store._db.run(hold, write=False))
        record = None
        try:
            await asyncio.wait_for(entered.wait(), 5)
            record = asyncio.create_task(activity.record_async(store.events, "queued outcome"))
            await checkpoint()
            assert len(store._db._pending) == 2, (
                "the event was not accepted behind the held operation"
            )
            record.cancel()
            with pytest.raises(asyncio.CancelledError):
                await record
            closing = asyncio.create_task(store.close())
            await checkpoint()
            assert not closing.done()
            release.set()
            await asyncio.wait_for(closing, 5)
        finally:
            release.set()
            await asyncio.gather(blocker, *([record] if record else []), return_exceptions=True)
            await store.close()
        assert [e.message for e in activity_store.recent(20)] == ["queued outcome"]

    asyncio.run(run())
