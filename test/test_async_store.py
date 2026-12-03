"""Bounded database ownership and cancellation at the SQLite boundary (#1115)."""

import asyncio
import threading

import pytest

from harmonist import activity_store, async_store
from harmonist.artist_store import ArtistStore
from harmonist.job_store import JobStore


@pytest.mark.parametrize("store_type", [JobStore, ArtistStore])
@pytest.mark.parametrize("check", ["bound", "cancel"])
def test_queued_reads_are_bounded_and_discarded_when_cancelled(tmp_path, store_type, check):
    activity_store.init(tmp_path / "activity.db")

    async def run():
        store = store_type()
        entered, release, queued = asyncio.Event(), asyncio.Event(), asyncio.Event()
        queries: list[str] = []
        arriving = 0

        async def hold(conn):
            await conn.set_trace_callback(queries.append)
            entered.set()
            await asyncio.wait_for(release.wait(), 5)

        async def read(index):
            nonlocal arriving
            arriving += 1
            if arriving == 24:
                queued.set()
            if store_type is ArtistStore:
                return await store.cached_artist(f"obsolete-{index}")
            return await store.cached_release(f"obsolete-{index}", "inc")

        first = asyncio.create_task(store._db.run(hold, write=False))
        readers = []
        try:
            await asyncio.wait_for(entered.wait(), 5)
            readers = [asyncio.create_task(read(index)) for index in range(24)]
            await asyncio.wait_for(queued.wait(), 5)
            if check == "bound":
                assert len(store._db._pending) == 17, "database admission exceeded its bound"
        finally:
            for reader in readers:
                reader.cancel()
            await asyncio.gather(*readers, return_exceptions=True)
            release.set()
            await asyncio.wait_for(store.close(), 5)
            await first
        if check == "cancel":
            assert queries == [], "cancelled queued readers still executed SQL"

    asyncio.run(run())


@pytest.mark.parametrize("store_type", [JobStore, ArtistStore])
def test_saturated_writes_survive_cancellation_only_after_acceptance(tmp_path, store_type):
    activity_store.init(tmp_path / "activity.db")

    async def run():
        store = store_type()
        entered, release, queued, closing_started = (asyncio.Event() for _ in range(4))
        arriving = 0

        async def hold(conn):
            entered.set()
            await asyncio.wait_for(release.wait(), 5)

        async def write(index):
            nonlocal arriving
            arriving += 1
            if arriving == 18:
                queued.set()
            if store_type is ArtistStore:
                await store.store_artist(str(index), {"version": index})
            else:
                await store.store_release(str(index), "inc", {"version": index})

        async def close():
            closing_started.set()
            await store.close()

        first = asyncio.create_task(store._db.run(hold, write=False))
        writers = []
        closing = None
        try:
            await asyncio.wait_for(entered.wait(), 5)
            writers = [asyncio.create_task(write(index)) for index in range(18)]
            await asyncio.wait_for(queued.wait(), 5)
            assert len(store._db._pending) == 17
            # Sixteen accepted writes, one cancelled admission waiter, and one
            # remaining admission waiter overtaken by shutdown.
            for writer in writers[:-1]:
                writer.cancel()
            outcomes = await asyncio.gather(*writers[:-1], return_exceptions=True)
            assert all(isinstance(outcome, asyncio.CancelledError) for outcome in outcomes)
            closing = asyncio.create_task(close())
            await asyncio.wait_for(closing_started.wait(), 5)
            assert not closing.done()
        finally:
            release.set()
            await asyncio.wait_for(closing if closing is not None else store.close(), 5)
            await first
            outcomes = await asyncio.gather(*writers, return_exceptions=True)
        assert isinstance(outcomes[-1], RuntimeError) and "closed" in str(outcomes[-1])
        for index in range(18):
            row = (
                activity_store.cached_artist(str(index))
                if store_type is ArtistStore
                else activity_store.cached_release(str(index), "inc")
            )
            if index < 16:
                assert row is not None and row.payload == {"version": index}
            else:
                assert row is None, "write without admission changed the database"

    asyncio.run(run())


def test_mixed_reads_and_writes_keep_fifo_order_across_full_admission(tmp_path):
    activity_store.init(tmp_path / "activity.db")

    async def run():
        store = JobStore()
        entered, release, queued = asyncio.Event(), asyncio.Event(), asyncio.Event()
        arriving = 0

        async def hold(conn):
            entered.set()
            await asyncio.wait_for(release.wait(), 5)

        async def operation(index):
            nonlocal arriving
            arriving += 1
            if arriving == 24:
                queued.set()
            if index % 2 == 0:
                await store.store_release("release", "inc", {"version": index})
                return None
            row = await store.cached_release("release", "inc")
            assert row is not None
            return row.payload["version"]

        first = asyncio.create_task(store._db.run(hold, write=False))
        tasks = []
        try:
            await asyncio.wait_for(entered.wait(), 5)
            tasks = [asyncio.create_task(operation(index)) for index in range(24)]
            await asyncio.wait_for(queued.wait(), 5)
            release.set()
            answers = await asyncio.wait_for(asyncio.gather(*tasks), 5)
            assert answers[1::2] == list(range(0, 24, 2))
        finally:
            release.set()
            await asyncio.wait_for(store.close(), 5)
            await asyncio.gather(first, *tasks, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize("eager", [False, True])
def test_executing_read_keeps_cursor_until_reset_and_shutdown_can_drain(tmp_path, eager):
    activity_store.init(tmp_path / "old.db")

    async def run():
        loop = asyncio.get_running_loop()
        if eager:
            loop.set_task_factory(asyncio.eager_task_factory)
        db = async_store.Connection()
        entered, finished, submitted = asyncio.Event(), asyncio.Event(), asyncio.Event()
        release = threading.Event()

        def hold_sqlite():
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return 42

        async def read(conn):
            await conn.create_function("hold_read", 0, hold_sqlite)
            async with conn.execute("SELECT hold_read()") as cursor:
                assert await cursor.fetchone() == (42,)
            finished.set()

        async def write(conn):
            assert finished.is_set(), "reset closed an executing read's connection"
            async with conn.execute("CREATE TABLE after_reset (value INTEGER)"):
                pass

        async def submit():
            submitted.set()
            await db.run(write, write=True)

        first = asyncio.create_task(db.run(read, write=False))
        second = None
        try:
            await asyncio.wait_for(entered.wait(), 5)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            activity_store.init(tmp_path / "new.db")
            second = asyncio.create_task(submit())
            await asyncio.wait_for(submitted.wait(), 5)
        finally:
            release.set()
            await asyncio.wait_for(db.close(), 5)
            if second is not None:
                await second
        assert finished.is_set(), "cancelled caller abandoned a live SQLite cursor"
        assert db.generation == activity_store.generation()

    asyncio.run(run())


@pytest.mark.parametrize("nested", ["same", "child", "other_then_same", "close"])
def test_nested_connection_use_fails_instead_of_deadlocking(tmp_path, nested):
    activity_store.init(tmp_path / "activity.db")

    async def run():
        db, other = async_store.Connection(), async_store.Connection()

        async def read(conn):
            async with conn.execute("SELECT 42") as cursor:
                return await cursor.fetchone()

        async def recurse(conn):
            if nested == "close":
                await db.close()
            elif nested == "child":
                await asyncio.create_task(db.run(read, write=False))
            elif nested == "other_then_same":

                async def return_to_first(other_conn):
                    return await db.run(read, write=False)

                await other.run(return_to_first, write=False)
            else:
                await db.run(read, write=False)

        try:
            with pytest.raises(RuntimeError, match="re-enter"):
                await asyncio.wait_for(db.run(recurse, write=False), 1)
            assert await db.run(read, write=False) == (42,)
        finally:
            # A guard regression would otherwise leave owned tasks deadlocked
            # and make failure cleanup wait forever for the very bug under test.
            for owner in (db, other):
                for task in tuple(owner._pending):
                    task.cancel()
            await asyncio.wait_for(asyncio.gather(db.close(), other.close()), 5)

    asyncio.run(run())
