"""Cold provenance reads share owned SQL through publication, not worker locks.

Storage/worker tests hold actual reads or publication; HTTP tests cover the
request boundary. Browser timing cannot observe these ownership guarantees.
"""

import asyncio
import logging
import sqlite3
import threading
from contextvars import copy_context
from functools import partial

import aiosqlite
import pytest

from harmonist import activity_store, album_writes, artwork_updates, background, derived, scanner
from test import test_web
from test.helpers import start_file_write
from test.test_artwork_routing import MBID, _album
from test.test_async_shutdown import checkpoint

cfg = test_web.cfg
client = test_web.client


@pytest.fixture(autouse=True)
def store(tmp_path):
    activity_store.init(tmp_path / "activity.db")
    derived.reset()
    yield
    derived.reset()


def _provenance_sql(args):
    return args and isinstance(args[0], str) and args[0].startswith("SELECT digest, original")


@pytest.mark.parametrize("memory", [False, True])
def test_cold_worker_uses_owned_sql_and_warm_map_stays_live(monkeypatch, memory):
    if memory:
        activity_store.init_memory()
    activity_store.record_derived_image("copy", original="source")

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        reads = []
        execute = aiosqlite.Connection._execute

        async def observed(conn, fn, *args, **kwargs):
            if _provenance_sql(args):
                reads.append(True)
            return await execute(conn, fn, *args, **kwargs)

        def forbidden():
            pytest.fail("cold provenance entered synchronous SQLite")

        try:
            with monkeypatch.context() as patch, background.using(jobs):
                patch.setattr(activity_store, "derived_images", forbidden)
                patch.setattr(aiosqlite.Connection, "_execute", observed)
                known = await jobs.io.run(derived.originals)
                assert known == {"copy": "source"}
                assert derived.originals() is known
                await jobs.write_io.run(partial(derived.record, "next", original="other"))
                assert known == {"copy": "source", "next": "other"}
                assert await derived.originals_async(jobs.store) is known
                assert len(reads) == 1
        finally:
            await jobs.close()

    asyncio.run(run())


def test_shared_load_survives_cancelled_waiter_and_retries_read_failure(monkeypatch, caplog):
    activity_store.record_derived_image("copy", original="source")

    async def run():
        jobs = background.Jobs(workers=1)
        entered, release = asyncio.Event(), asyncio.Event()
        execute = aiosqlite.Connection._execute
        reads = []
        fail = True

        async def held(conn, fn, *args, **kwargs):
            if _provenance_sql(args):
                reads.append(True)
                entered.set()
                await asyncio.wait_for(release.wait(), 5)
                if fail:
                    raise sqlite3.OperationalError("provenance unavailable")
            return await execute(conn, fn, *args, **kwargs)

        monkeypatch.setattr(aiosqlite.Connection, "_execute", held)
        first = asyncio.create_task(derived.originals_async(jobs.store))
        second = None
        try:
            await asyncio.wait_for(entered.wait(), 5)
            second = asyncio.create_task(derived.originals_async(jobs.store))
            await checkpoint()
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            release.set()
            assert await asyncio.wait_for(second, 5) == {}
            assert len(reads) == 1
            errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
            assert len(errors) == 1 and errors[0].exc_info
            fail = False
            assert await derived.originals_async(jobs.store) == {"copy": "source"}
            assert len(reads) == 2
        finally:
            release.set()
            await asyncio.gather(first, *([second] if second else []), return_exceptions=True)
            await jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["record", "reset", "database"])
def test_delayed_publication_cannot_erase_new_record_or_repopulate_reset(monkeypatch, change):
    activity_store.record_derived_image("copy", original="old")

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        entered, release = asyncio.Event(), asyncio.Event()
        read = jobs.store.derived_images
        reads = []

        async def held():
            rows = await read()
            reads.append(rows.copy())
            if len(reads) == 1:
                entered.set()
                await asyncio.wait_for(release.wait(), 5)
            return rows

        monkeypatch.setattr(jobs.store, "derived_images", held)
        pending = asyncio.create_task(derived.originals_async(jobs.store))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            if change == "record":
                with background.using(jobs):
                    await jobs.write_io.run(partial(derived.record, "copy", original="new"))
            else:
                if change == "database":
                    activity_store.init_memory()
                else:
                    derived.reset()
                activity_store.record_derived_image("copy", original="new")
            release.set()
            assert await asyncio.wait_for(pending, 5) == {"copy": "new"}
            assert derived.originals() == {"copy": "new"}
            assert len(reads) == 2
        finally:
            release.set()
            await asyncio.gather(pending, return_exceptions=True)
            await jobs.close()

    asyncio.run(run())


def test_accepted_writer_can_load_cold_provenance_after_stop(tmp_path, monkeypatch):
    activity_store.record_derived_image("copy", original="source")

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        loop = asyncio.get_running_loop()
        entered, allow = asyncio.Event(), threading.Event()
        outcomes = []

        def forbidden():
            pytest.fail("accepted writer entered synchronous SQLite")

        monkeypatch.setattr(activity_store, "derived_images", forbidden)

        def write():
            loop.call_soon_threadsafe(entered.set)
            assert allow.wait(5), "test did not release accepted writer"
            outcomes.append(derived.carried({"copy"}))

        try:
            # A request that could not read provenance must not lend that
            # degraded answer to the accepted write it schedules.
            with derived.using({}):
                assert await start_file_write(jobs, [tmp_path / "Album"], write) is None
                await asyncio.wait_for(entered.wait(), 5)
                jobs.stop()
                closing = asyncio.create_task(jobs.close())
                await checkpoint()
                assert not closing.done()
                closing.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await closing
                allow.set()
                await asyncio.wait_for(jobs.close(), 5)
            assert outcomes == [{"copy", "source"}]
            assert not jobs.writes.any_writing()
        finally:
            allow.set()
            await jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize("reset_before_commit", [False, True])
def test_reset_during_record_reloads_the_database_that_received_it(
    monkeypatch, reset_before_commit
):
    assert derived.originals() == {}

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), threading.Event()
        record = activity_store.record_derived_image

        def held(digest, *, original):
            if not reset_before_commit:
                record(digest, original=original)
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5), "test did not release completed record"
            if reset_before_commit:
                record(digest, original=original)

        monkeypatch.setattr(activity_store, "record_derived_image", held)
        with background.using(jobs):
            pending = asyncio.create_task(
                jobs.write_io.run(partial(derived.record, "copy", original="old"))
            )
        try:
            await asyncio.wait_for(entered.wait(), 5)
            activity_store.init_memory()
            assert await derived.originals_async(jobs.store) == {}
            release.set()
            await asyncio.wait_for(pending, 5)
            assert await derived.originals_async(jobs.store) == (
                {"copy": "old"} if reset_before_commit else {}
            )
        finally:
            release.set()
            await asyncio.gather(pending, return_exceptions=True)
            await jobs.close()

    asyncio.run(run())


def test_prepared_answer_expires_in_inherited_context():
    activity_store.record_derived_image("copy", original="source")
    assert derived.originals() == {"copy": "source"}
    with derived.using({}):
        inherited = copy_context()
        assert inherited.run(derived.originals) == {}
    assert inherited.run(derived.originals) == {"copy": "source"}


def test_in_request_write_ignores_prepared_answer(tmp_path):
    activity_store.record_derived_image("copy", original="source")
    assert derived.originals() == {"copy": "source"}
    owner = album_writes.Owner()
    with derived.using({}):
        assert derived.originals() == {}
        reservation = owner.reserve([tmp_path / "Album"])
        assert reservation.run(derived.originals) == {"copy": "source"}


def test_shared_read_shutdown_drains_sql_and_never_publishes_abandoned_result(monkeypatch):
    activity_store.record_derived_image("copy", original="source")

    async def run():
        jobs = background.Jobs(workers=1)
        entered, release = asyncio.Event(), asyncio.Event()
        execute = aiosqlite.Connection._execute

        async def held(conn, fn, *args, **kwargs):
            if _provenance_sql(args):
                entered.set()
                await asyncio.wait_for(release.wait(), 5)
            return await execute(conn, fn, *args, **kwargs)

        monkeypatch.setattr(aiosqlite.Connection, "_execute", held)
        reader = asyncio.create_task(derived.originals_async(jobs.store))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            closing = asyncio.create_task(jobs.close())
            # The shared load is cancelled, but its executing SQL still owns
            # the cursor and connection until it finishes.
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(reader, 5)
            assert not closing.done()
            closing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await closing
            release.set()
            await asyncio.wait_for(jobs.close(), 5)
            assert jobs.store._db._connection is None
            assert derived._known is None
            assert jobs.store.provenance_reads._tasks == {}
        finally:
            release.set()
            await asyncio.gather(reader, return_exceptions=True)
            await jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize("fail", [False, True])
def test_native_artwork_planning_prepares_even_a_failed_read(tmp_path, monkeypatch, fail):
    album = _album(tmp_path / "music", "Album")
    derived.reset()
    activity_store.record_derived_image("copy", original="source")

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        reads = []
        execute = aiosqlite.Connection._execute

        async def observed(conn, fn, *args, **kwargs):
            if _provenance_sql(args):
                reads.append(True)
                if fail:
                    raise sqlite3.OperationalError("provenance unavailable")
            return await execute(conn, fn, *args, **kwargs)

        def forbidden(*args, **kwargs):
            pytest.fail("native planning tried to join a synchronous provenance read")

        monkeypatch.setattr(jobs, "sync", forbidden)
        monkeypatch.setattr(aiosqlite.Connection, "_execute", observed)
        try:
            with background.using(jobs):
                async with artwork_updates.recording_async(MBID, [album], jobs):
                    assert len(reads) == 1
                assert len(reads) == 1
        finally:
            await jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "path", ["/library", "/tasks", "/status", "/settings", "/album/{album_id}/artwork"]
)
@pytest.mark.parametrize("fail", [False, True])
def test_routing_prepares_provenance_before_render_worker(client, cfg, monkeypatch, path, fail):
    album = _album(cfg.paths.music_dir, "Album")
    monkeypatch.setattr(scanner, "scan", lambda *args, **kwargs: [album])
    derived.reset()
    jobs = client.app.state.scan_runner.jobs
    join = jobs.sync
    reads = []
    execute = aiosqlite.Connection._execute

    async def observed(conn, fn, *args, **kwargs):
        if _provenance_sql(args):
            reads.append(True)
            if fail:
                raise sqlite3.OperationalError("provenance unavailable")
        return await execute(conn, fn, *args, **kwargs)

    def bridge(fn, **kwargs):
        assert "originals" not in fn.__qualname__, "routing held a worker for provenance SQL"
        return join(fn, **kwargs)

    monkeypatch.setattr(jobs, "sync", bridge)
    monkeypatch.setattr(aiosqlite.Connection, "_execute", observed)
    response = client.get(path.format(album_id=album.id))
    assert response.status_code == 200
    assert len(reads) == 1
    assert client.get(path.format(album_id=album.id)).status_code == 200
    assert len(reads) == (2 if fail else 1)
