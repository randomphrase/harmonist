"""Shutdown waiters may leave; the owner must still finish exactly one drain."""

from __future__ import annotations

import asyncio
import contextvars
import threading

import pytest

from harmonist import background
from harmonist.async_shutdown import Shutdown
from harmonist.async_workers import Workers
from harmonist.web.artist_work import ArtistWork, Stopping


async def checkpoint():
    """Let already-scheduled callers reach their first suspension."""
    loop = asyncio.get_running_loop()
    reached = loop.create_future()
    loop.call_soon(reached.set_result, None)
    await reached


async def cancel(task):
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)


def test_responses_cancelled_before_start_do_not_exhaust_job_admission():
    async def run():
        jobs = background.Jobs()
        jobs.attach_loop()
        reads = []
        release = asyncio.Event()

        async def read():
            reads.append("read")
            return "available"

        async def interrupted():
            current = asyncio.current_task()
            # Queue cancellation before respond queues its own task. The
            # response coroutine never starts, so its finally cannot clean up.
            asyncio.get_running_loop().call_soon(current.cancel)
            return await jobs.respond(read)

        async def held():
            await release.wait()

        try:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.create_task(interrupted())
            assert reads == [], "a response started after its requester had left"
            for index in range(24):
                assert jobs.start_async(f"held-{index}", held), (
                    "cancelled response leaked admission"
                )
            release.set()
            await asyncio.wait_for(jobs.wait_idle(), 5)
            assert await jobs.respond(read) == "available"
            assert reads == ["read"]
        finally:
            release.set()
            await jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize("fail", [False, True])
def test_shutdown_retains_one_outcome_after_all_waiters_leave(fail, caplog):
    shutdown = Shutdown("test owner")
    context = contextvars.ContextVar("shutdown context", default="outside")
    calls = []
    error = OSError("cannot close resource") if fail else None

    async def run():
        entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def close():
            calls.append(context.get())
            entered.set()
            await asyncio.wait_for(release.wait(), 5)
            finished.set()
            if error is not None:
                raise error

        token = context.set("owner")
        first = asyncio.create_task(shutdown.wait(close))
        context.reset(token)
        try:
            await asyncio.wait_for(entered.wait(), 5)
            second = asyncio.create_task(shutdown.wait(close))
            await checkpoint()
            await cancel(first)
            await cancel(second)
        finally:
            release.set()
        await asyncio.wait_for(finished.wait(), 5)
        await checkpoint()
        assert calls == ["owner"]
        records = [r for r in caplog.records if r.name == "harmonist.async_shutdown"]
        if fail:
            assert len(records) == 1
            assert records[0].exc_info[1] is error
            assert records[0]._activity, "shutdown failure must not re-enter SQLite logging"
        else:
            assert records == []

    asyncio.run(run())

    async def unexpected_retry():
        pytest.fail("shutdown retried teardown instead of retaining its outcome")

    # Repeated disposal after loop teardown is used by background-owner fixtures.
    for _ in range(2):
        if error is not None:
            with pytest.raises(OSError) as caught:
                asyncio.run(shutdown.wait(unexpected_retry))
            assert caught.value is error
        else:
            asyncio.run(shutdown.wait(unexpected_retry))
    assert calls == ["owner"]


def test_cancelled_worker_close_keeps_waiting_for_the_real_thread():
    async def run():
        loop = asyncio.get_running_loop()
        workers = Workers(1, "shutdown-test")
        entered, finished = asyncio.Event(), asyncio.Event()
        release = threading.Event()

        def held():
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5), "worker was not released"
            loop.call_soon_threadsafe(finished.set)
            return "completed"

        caller = asyncio.create_task(workers.run(held))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            closing = asyncio.create_task(workers.close())
            await checkpoint()
            await cancel(closing)
            assert not caller.done(), "cancelling close cancelled the running worker's future"
            closing = asyncio.create_task(workers.close())
            await checkpoint()
            assert not closing.done(), "a second close returned while its thread was running"
            await cancel(closing)
            closing = asyncio.create_task(workers.close())
            await checkpoint()
            assert not closing.done()
            release.set()
            await asyncio.wait_for(closing, 5)
            assert finished.is_set()
            assert await asyncio.wait_for(caller, 5) == "completed"
            with pytest.raises(RuntimeError, match="closed"):
                await workers.run(lambda: None)
        finally:
            release.set()
            await asyncio.wait_for(finished.wait(), 5)
            await workers.close()
            await asyncio.gather(caller, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["artist", "jobs"])
def test_concurrent_close_does_not_cancel_read_cleanup_again(kind):
    async def run():
        owner = ArtistWork() if kind == "artist" else background.Jobs()
        entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        cleaned = []

        async def read():
            entered.set()
            try:
                await asyncio.wait_for(asyncio.Event().wait(), 5)
            finally:
                cleaning.set()
                await asyncio.wait_for(release.wait(), 5)
                cleaned.append("closed response")

        reader = None
        if kind == "artist":
            reader = asyncio.create_task(owner.lookup(read))
        else:
            owner.attach_loop()
            assert owner.start_async("read", lambda: owner.read(read))
        await asyncio.wait_for(entered.wait(), 5)
        first = asyncio.create_task(owner.close())
        try:
            await asyncio.wait_for(cleaning.wait(), 5)
            second = asyncio.create_task(owner.close())
            await checkpoint()
            release.set()
            await asyncio.wait_for(asyncio.gather(first, second), 5)
            assert cleaned == ["closed response"], "repeated stop cancelled read cleanup"
        finally:
            release.set()
            await owner.close()
            if reader is not None:
                await asyncio.gather(reader, return_exceptions=True)

    asyncio.run(run())


def test_cancelled_artist_close_keeps_accepted_preparation_and_write(tmp_path):
    async def run():
        work = ArtistWork()
        entered, release = asyncio.Event(), asyncio.Event()
        path = tmp_path / "artist.nfo"

        async def prepare():
            entered.set()
            await asyncio.wait_for(release.wait(), 5)

        caller = asyncio.create_task(
            work.write(path, lambda: path.write_text("completed"), prepare=prepare)
        )
        try:
            await asyncio.wait_for(entered.wait(), 5)
            for _ in range(2):
                closing = asyncio.create_task(work.close())
                await checkpoint()
                assert not closing.done()
                with pytest.raises(Stopping):
                    await work.write(path, lambda: pytest.fail("admitted after shutdown"))
                await cancel(closing)
                assert not caller.done(), "close cancellation abandoned an accepted write"
            first = asyncio.create_task(work.close())
            second = asyncio.create_task(work.close())
            await checkpoint()
            assert not first.done() and not second.done()
            release.set()
            await asyncio.wait_for(asyncio.gather(first, second, caller), 5)
            await work.close()
            assert path.read_text() == "completed"
            assert work.http.is_closed
        finally:
            release.set()
            await work.close()
            await asyncio.gather(caller, return_exceptions=True)

    asyncio.run(run())
