"""History/alias/provenance SQL joins the accepted writer's owned completion.

The storage rung can hold the database and inspect exact Undo evidence, worker
admission and shutdown; browser output alone cannot prove those guarantees.
"""

import asyncio
import logging
import sqlite3
import threading
from functools import partial

import aiosqlite
import pytest

from harmonist import activity, activity_store, audit, background, derived, nfo_history, sidecar
from harmonist.models import Sidecar
from harmonist.web.artist_work import ArtistWork
from test.helpers import start_file_write
from test.test_activity_store import THUMB
from test.test_async_shutdown import checkpoint


@pytest.fixture(autouse=True)
def reset_provenance():
    derived.reset()
    yield
    derived.reset()


def _record(kind, row):
    if kind == "derived":
        return derived.record("copy", original="original")
    if kind == "tag":
        return activity_store.record_tag_changes(
            row,
            file="01. Déjà vu.flac",
            changes={"title": ["Before", "Déjà vu"], "artists": [["Old"], ["One", "Two"]]},
            track_ref="release-track",
            rec_ref="recording",
            position="2.1",
        )
    if kind == "nfo":
        return activity_store.record_nfo_changes(
            row,
            file="Artist/artist.nfo",
            key_before="path-hash",
            changes={"biography": [None, "A biography"]},
            sources={
                "biography": {"url": "https://example.org/article", "revision": "7", "item": "Q1"}
            },
            picture={"file": "folder.jpg", "digest": "image", "added": True},
        )
    if kind == "address":
        return activity_store.record_nfo_changes(
            row, file="Artist/artist.nfo", key_before="art-1", changes={}, thumb=THUMB
        )
    return activity_store.record_alias("old", "new")


def _assert_recorded(kind, row):
    if kind == "derived":
        assert activity_store.derived_images() == {"copy": "original"}
    elif kind == "tag":
        detail = activity_store.tag_changes_for([row])[row]
        assert detail.file == "01. Déjà vu.flac"
        assert detail.changes == {
            "title": ["Before", "Déjà vu"],
            "artists": [["Old"], ["One", "Two"]],
        }
        assert (detail.track_ref, detail.rec_ref, detail.position) == (
            "release-track",
            "recording",
            "2.1",
        )
    elif kind == "nfo":
        nfo = activity_store.nfo_changes_for([row])[row]
        assert (nfo.file, nfo.key_before) == ("Artist/artist.nfo", "path-hash")
        assert nfo.changes == {"biography": [None, "A biography"]}
        assert nfo.sources == {
            "biography": {"url": "https://example.org/article", "revision": "7", "item": "Q1"}
        }
        assert nfo.picture == {"file": "folder.jpg", "digest": "image", "added": True}
    elif kind == "address":
        nfo = activity_store.nfo_changes_for([row])[row]
        assert (nfo.changes, nfo.picture, nfo.thumb) == ({}, None, THUMB)
    else:
        assert activity_store.resolve_alias("old") == "new"
        assert [event.id for event in activity_store.album_history("new")] == [row]


@pytest.mark.parametrize("kind", ["tag", "nfo", "address", "alias", "derived"])
@pytest.mark.parametrize("memory", [False, True])
def test_application_history_writers_use_owned_sql_and_keep_exact_evidence(
    tmp_path, monkeypatch, kind, memory
):
    if memory:
        activity_store.init_memory()
    else:
        activity_store.init(tmp_path / "activity.db")

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        try:
            with activity_store.action() as action:
                row = await audit.record_async(jobs.store.events, "write.detail", album_id="old")
                assert row is not None

                def forbidden():
                    pytest.fail("history writer entered synchronous SQLite")

                # The connection has opened. Subsequent recording must use it,
                # without returning to the standalone synchronous SQL path.
                with monkeypatch.context() as patch, background.using(jobs):
                    patch.setattr(activity_store, "_ensure", forbidden)
                    result = await jobs.write_io.run(partial(_record, kind, row))
                    if kind == "derived":
                        await jobs.write_io.run(partial(_record, kind, row))
                assert result is (True if kind in ("nfo", "address", "tag") else None)
            _assert_recorded(kind, row)
            assert activity_store.recent(1)[0].action_id == action
        finally:
            await jobs.close()

    asyncio.run(run())


class HeldHistory:
    def __init__(self, monkeypatch, kind):
        self.entered, self.release = asyncio.Event(), asyncio.Event()
        self.actions: list[str | None] = []
        wanted = {
            "tag": activity_store.TAG_CHANGE_INSERT,
            "nfo": activity_store.NFO_CHANGE_INSERT,
            "alias": activity_store.ALIAS_INSERT,
            "derived": "INSERT OR REPLACE INTO derived_images (digest, original) VALUES (?, ?)",
        }[kind]
        execute = aiosqlite.Connection._execute

        async def held(conn, fn, *args, **kwargs):
            if args and args[0] == wanted:
                self.actions.append(activity_store.current_action())
                self.entered.set()
                await asyncio.wait_for(self.release.wait(), 5)
            return await execute(conn, fn, *args, **kwargs)

        monkeypatch.setattr(aiosqlite.Connection, "_execute", held)

    async def reached(self):
        await asyncio.wait_for(self.entered.wait(), 5)


@pytest.mark.parametrize("kind", ["tag", "alias"])
def test_pending_history_keeps_album_ownership_through_cancelled_shutdown(
    tmp_path, monkeypatch, kind
):
    activity_store.init(tmp_path / "activity.db")
    folder = tmp_path / "Album"
    folder.mkdir()
    sidecar.write(folder, Sidecar(temp_uid="old"))

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        held = HeldHistory(monkeypatch, kind)
        rows, actions, published = [], [], []

        def write():
            with activity_store.action() as action:
                actions.append(action)
                row = audit.record("write.intent", album_id="old")
                assert row is not None
                rows.append(row)
                if kind == "alias":
                    sidecar.write(folder, Sidecar(mb_release_id="new"))
                else:
                    (folder / "track").write_text("changed")
                    _record(kind, rows[0])
                activity.info("Written", album_id="new" if kind == "alias" else "old")
                published.append(True)

        closing = None
        try:
            assert await start_file_write(jobs, [folder], write) is None
            await held.reached()
            assert jobs.writes.writing([folder])
            assert await start_file_write(
                jobs, [folder], lambda: pytest.fail("overlapping writer ran")
            )
            assert not published
            assert await asyncio.wait_for(jobs.io.run(lambda: "files free"), 1) == "files free"
            if kind == "alias":
                assert sidecar.read(folder).mb_release_id == "new"
                assert activity_store.resolve_alias("old") is None
            else:
                assert (folder / "track").read_text() == "changed"
                assert activity_store.tag_changes_for(rows) == {}
            closing = asyncio.create_task(jobs.close())
            await checkpoint()
            assert not closing.done()
            closing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await closing
            assert jobs.writes.writing([folder])
            assert not published
            held.release.set()
            await asyncio.wait_for(jobs.close(), 5)
        finally:
            held.release.set()
            await jobs.close()
        assert published == [True]
        assert held.actions == actions
        assert activity_store.recent(1)[0].action_id == actions[0]
        assert not jobs.writes.any_writing()
        if kind == "tag":
            _assert_recorded(kind, rows[0])
        else:
            assert activity_store.resolve_alias("old") == "new"
            assert rows[0] in {event.id for event in activity_store.album_history("new")}

    asyncio.run(run())


def test_artist_write_keeps_undo_detail_and_outcome_after_its_request_is_cancelled(
    tmp_path, monkeypatch
):
    activity_store.init(tmp_path / "activity.db")
    path = tmp_path / "artist.nfo"
    before = b"<artist><name>Before</name></artist>"
    path.write_bytes(before)

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        work = ArtistWork()
        held = HeldHistory(monkeypatch, "nfo")
        written = []

        def write():
            result = nfo_history.write(
                path, root=tmp_path, expected=before, wanted={"name": "After"}
            )
            written.append(result)
            activity.record("Artist written", artist_id=result.key)
            return result

        async def close():
            jobs.stop()
            work.stop()
            await work.close()
            await jobs.close()

        with background.using(jobs), activity_store.action() as action:
            writer = asyncio.create_task(work.write(path, write))
        closing = None
        try:
            await held.reached()
            assert b"After" in path.read_bytes()
            assert not written
            assert work._paths[path.resolve()].locked()
            writer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await writer
            closing = asyncio.create_task(close())
            await checkpoint()
            assert not closing.done(), "shutdown abandoned pending artist History"
            held.release.set()
            await asyncio.wait_for(closing, 5)
        finally:
            held.release.set()
            await asyncio.gather(writer, return_exceptions=True)
            await close()
        assert len(written) == 1 and written[0].history_error is None
        events = activity_store.artist_history(written[0].key)
        event = next(e for e in events if e.message.startswith("nfo.write"))
        assert activity_store.nfo_changes_for([event.id])[event.id].changes == {
            "name": ["Before", "After"]
        }
        assert held.actions == [action]
        assert events[0].message == "Artist written" and events[0].action_id == action

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["tag", "nfo", "alias", "derived"])
def test_async_history_failure_is_loud_and_does_not_erase_its_audit(
    tmp_path, monkeypatch, caplog, kind
):
    activity_store.init(tmp_path / "activity.db")
    activity.install_log_handler()
    if kind == "derived":
        assert derived.originals() == {}

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        row = await audit.record_async(jobs.store.events, "write.intent", album_id="old")
        assert row is not None

        async def unavailable(*args, **kwargs):
            raise sqlite3.OperationalError("disk full")

        try:
            with monkeypatch.context() as patch, background.using(jobs):
                patch.setattr(jobs.store._db, "run", unavailable)
                result = await jobs.write_io.run(partial(_record, kind, row))
            assert result is (False if kind in ("nfo", "tag") else None)
            assert [e.id for e in activity_store.recent(20)] == [row]
            if kind == "derived":
                assert derived.originals() == {"copy": "original"}
                assert activity_store.derived_images() == {}
        finally:
            await jobs.close()

    asyncio.run(run())
    errors = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert len(errors) == 1 and errors[0].exc_info
    assert "disk full" in str(errors[0].exc_info[1])
    assert "record_" in errors[0].message
    if kind == "alias":
        assert "old -> new" in errors[0].message and "history" in errors[0].message
    elif kind == "derived":
        assert "copy squished from original" in errors[0].message
        assert "copy will read as an image of its own" in errors[0].message


def test_nfo_history_failure_remains_a_partial_file_write(tmp_path, monkeypatch):
    activity_store.init(tmp_path / "activity.db")
    path = tmp_path / "artist.nfo"
    before = b"<artist><name>Before</name></artist>"
    path.write_bytes(before)
    execute = aiosqlite.Connection.execute

    def fail_detail(conn, sql, parameters=None):
        if sql == activity_store.NFO_CHANGE_INSERT:
            raise sqlite3.OperationalError("disk full")
        return execute(conn, sql, parameters)

    monkeypatch.setattr(aiosqlite.Connection, "execute", fail_detail)

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        try:
            with background.using(jobs), activity_store.action():
                result = await jobs.write_io.run(
                    partial(
                        nfo_history.write,
                        path,
                        root=tmp_path,
                        expected=before,
                        wanted={"name": "After"},
                    )
                )
            assert result.history_error == "couldn't save Undo history for the changed files"
            assert b"After" in path.read_bytes()
            events = activity_store.artist_history(result.key)
            assert any(e.message.startswith("nfo.write") for e in events)
            assert activity_store.nfo_changes_for([e.id for e in events]) == {}
        finally:
            await jobs.close()

    asyncio.run(run())


def test_empty_history_and_unchanged_aliases_do_not_enter_database_admission(tmp_path, monkeypatch):
    activity_store.init(tmp_path / "activity.db")

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()

        async def forbidden(*args, **kwargs):
            pytest.fail("no-op recording entered database admission")

        monkeypatch.setattr(jobs.store._db, "run", forbidden)

        def write():
            activity_store.record_tag_changes(1, file="track", changes={})
            assert activity_store.record_nfo_changes(
                1, file="artist.nfo", key_before="key", changes={}
            )
            activity_store.record_alias("same", "same")
            activity_store.record_alias("", "new")
            activity_store.record_alias("old", "")
            activity_store.record_derived_image("same", original="same")
            activity_store.record_derived_image("", original="original")
            activity_store.record_derived_image("copy", original="")

        try:
            with background.using(jobs):
                await jobs.write_io.run(write)
            assert activity_store.recent(20) == []
        finally:
            await jobs.close()

    asyncio.run(run())


def _native(events, kind, row):
    if kind == "derived":
        return events.record_derived_image("copy", original="original")
    if kind == "tag":
        return events.record_tag_changes(
            activity_store.TagChangeWrite(
                row, "track", '{"title":["Before","After"]}', "release-track", "recording", "2.1"
            )
        )
    if kind == "nfo":
        return events.record_nfo_changes(
            activity_store.NfoChangeWrite(
                row, "artist.nfo", "old", '{"name":["Before","After"]}', None, None
            )
        )
    return events.record_alias(activity_store.AliasWrite("old", "new"))


@pytest.mark.parametrize("kind", ["tag", "nfo", "alias", "derived"])
def test_accepted_queued_history_survives_cancellation_before_sql(tmp_path, kind):
    activity_store.init(tmp_path / "activity.db")

    async def run():
        jobs = background.Jobs(workers=1)
        entered, release = asyncio.Event(), asyncio.Event()
        row = await audit.record_async(jobs.store.events, "write.detail", album_id="old")
        assert row is not None

        async def hold(conn):
            entered.set()
            await asyncio.wait_for(release.wait(), 5)

        blocker = asyncio.create_task(jobs.store._db.run(hold, write=False))
        recording = None
        try:
            await asyncio.wait_for(entered.wait(), 5)
            recording = asyncio.create_task(_native(jobs.store.events, kind, row))
            await checkpoint()
            assert len(jobs.store._db._pending) == 2
            recording.cancel()
            with pytest.raises(asyncio.CancelledError):
                await recording
            closing = asyncio.create_task(jobs.close())
            await checkpoint()
            assert not closing.done()
            release.set()
            await asyncio.wait_for(closing, 5)
        finally:
            release.set()
            await asyncio.gather(
                blocker, *([recording] if recording else []), return_exceptions=True
            )
            await jobs.close()
        if kind == "tag":
            assert activity_store.tag_changes_for([row])[row].changes == {
                "title": ["Before", "After"]
            }
        elif kind == "nfo":
            assert activity_store.nfo_changes_for([row])[row].changes == {
                "name": ["Before", "After"]
            }
        elif kind == "derived":
            _assert_recorded(kind, row)
        else:
            assert activity_store.resolve_alias("old") == "new"

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["tag", "nfo", "alias", "derived"])
def test_history_sqlite_contention_leaves_loop_and_file_capacity_free(tmp_path, monkeypatch, kind):
    path = tmp_path / "activity.db"
    activity_store.init(path)

    async def run():
        jobs = background.Jobs(workers=1)
        row = await audit.record_async(jobs.store.events, "write.detail", album_id="old")
        assert row is not None
        entered = asyncio.Event()
        execute = aiosqlite.Connection.execute

        def observed(conn, sql, parameters=None):
            entered.set()
            return execute(conn, sql, parameters)

        monkeypatch.setattr(aiosqlite.Connection, "execute", observed)
        with sqlite3.connect(path, isolation_level=None) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            recording = asyncio.create_task(_native(jobs.store.events, kind, row))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                assert await asyncio.wait_for(jobs.io.run(lambda: "files free"), 1) == "files free"
                assert not recording.done()
                blocker.execute("ROLLBACK")
                await asyncio.wait_for(recording, 5)
            finally:
                if blocker.in_transaction:
                    blocker.execute("ROLLBACK")
                await asyncio.gather(recording, return_exceptions=True)
                await jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["tag", "nfo"])
def test_history_payload_is_captured_before_waiting_for_admission(tmp_path, monkeypatch, kind):
    activity_store.init(tmp_path / "activity.db")

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        row = await audit.record_async(jobs.store.events, "write.detail")
        assert row is not None
        entered, release = asyncio.Event(), asyncio.Event()
        changes = {"field": ["Before", "After"]}
        sources = {"field": {"url": "original"}}
        picture = {"file": "artist.jpg", "digest": "original"}
        original = getattr(jobs.store.events, "record_" + kind + "_changes")

        async def held(detail):
            entered.set()
            await asyncio.wait_for(release.wait(), 5)
            return await original(detail)

        monkeypatch.setattr(jobs.store.events, "record_" + kind + "_changes", held)

        def write():
            if kind == "tag":
                activity_store.record_tag_changes(row, file="track", changes=changes)
            else:
                activity_store.record_nfo_changes(
                    row,
                    file="artist.nfo",
                    key_before="old",
                    changes=changes,
                    sources=sources,
                    picture=picture,
                )

        with background.using(jobs):
            writer = asyncio.create_task(jobs.write_io.run(write))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            changes["field"][1] = "Later"
            sources["field"]["url"] = "later"
            picture["digest"] = "later"
            release.set()
            await asyncio.wait_for(writer, 5)
            if kind == "tag":
                assert activity_store.tag_changes_for([row])[row].changes == {
                    "field": ["Before", "After"]
                }
            else:
                detail = activity_store.nfo_changes_for([row])[row]
                assert detail.changes == {"field": ["Before", "After"]}
                assert detail.sources == {"field": {"url": "original"}}
                assert detail.picture == {"file": "artist.jpg", "digest": "original"}
        finally:
            release.set()
            await asyncio.gather(writer, return_exceptions=True)
            await jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["tag", "nfo", "alias", "derived"])
def test_already_accepted_writer_can_begin_history_after_shutdown_stops_admission(tmp_path, kind):
    activity_store.init(tmp_path / "activity.db")

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), threading.Event()
        rows, outcomes = [], []

        def write():
            with activity_store.action():
                row = audit.record("write.intent", album_id="old")
                assert row is not None
                rows.append(row)
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(5), "test did not allow the accepted file write to finish"
                _record(kind, rows[0])
                outcomes.append("finished")

        try:
            assert await start_file_write(jobs, [tmp_path / "Album"], write) is None
            await asyncio.wait_for(entered.wait(), 5)
            jobs.stop()
            release.set()
            await asyncio.wait_for(jobs.close(), 5)
            assert outcomes == ["finished"]
            _assert_recorded(kind, rows[0])
        finally:
            release.set()
            await jobs.close()

    asyncio.run(run())
