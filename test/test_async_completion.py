"""Async accepted actions retain ownership across every completion phase."""

import asyncio
import threading
from pathlib import Path

import pytest

from harmonist import activity, activity_store, album_writes, background
from harmonist.async_workers import Workers
from test.test_async_shutdown import checkpoint


@pytest.mark.parametrize("stage", ["job", "completion"])
@pytest.mark.parametrize("failure", ["cancel", "submission"])
def test_album_write_interrupted_before_entry_releases_admission(
    tmp_path, monkeypatch, stage, failure
):
    """Force teardown at either task handoff, before its first instruction (#1234)."""

    async def run():
        jobs = background.Jobs()
        jobs.attach_loop()
        phases = []
        jobs.writes.on_completed = lambda paths: phases.append("published")

        async def write():
            phases.append("written")

        create = asyncio.create_task
        interrupted = []

        def interrupt(coro, **kwargs):
            name = kwargs.get("name", "")
            target = (
                name.startswith("album-write:")
                if stage == "job"
                else coro.__qualname__ == "Reservation._complete"
            )
            if target:
                interrupted.append(coro)
                if failure == "submission":
                    raise RuntimeError("cannot create write task")
            task = create(coro, **kwargs)
            if target:
                task.cancel()
            return task

        try:
            with monkeypatch.context() as patch:
                patch.setattr(asyncio, "create_task", interrupt)
                assert await jobs.start_write_async([tmp_path], write) is None
                await asyncio.wait_for(jobs.wait_idle(), 2)
            assert len(interrupted) == 1
            assert interrupted[0].cr_frame is None
            assert phases == []
            assert not jobs.writes.writing([tmp_path])
            assert jobs.writes.ended() == 1
            assert not jobs._active
            await asyncio.wait_for(jobs.close(), 2)
        finally:
            # Even the broken implementation must not hang pytest's owner drain.
            for held in list(jobs.writes._reservations):
                held.release()
            for future in list(jobs._running):
                future.cancel()
            for coro in interrupted:
                coro.close()
            await jobs.close()

    asyncio.run(run())


def test_reserved_async_completion_keeps_claim_context_and_publication(tmp_path):
    async def run():
        owner = album_writes.Owner(capacity=1)
        io = Workers(1, "completion-test")
        entered, release = asyncio.Event(), asyncio.Event()
        phases = []
        loop_thread = threading.get_ident()

        def publish(paths):
            assert threading.get_ident() != loop_thread
            assert paths == frozenset([tmp_path])
            phases.append("published")

        owner.on_completed = publish
        reservation = await owner.reserve_async([tmp_path], io)

        def start_replacement():
            assert not owner.writing([tmp_path])
            phases.append("replacement")

        async def complete():
            assert album_writes.executing()
            assert album_writes.current() is owner
            entered.set()
            await asyncio.wait_for(release.wait(), 5)
            await io.run(lambda: album_writes.run([tmp_path], lambda: phases.append("written")))
            assert owner.writing([tmp_path])
            phases.append("recorded")
            album_writes.after_release(start_replacement)

        task = asyncio.create_task(reservation.run_complete_async(complete, io))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            assert await asyncio.wait_for(io.run(lambda: "available"), 1) == "available"
            task.cancel()
            await checkpoint()
            assert not task.done()
            assert owner.writing([tmp_path])
            with pytest.raises(album_writes.Busy):
                owner.reserve([tmp_path])
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 5)
            assert phases == ["written", "recorded", "published", "replacement"]
            assert not owner.writing([tmp_path])
            assert owner.ended() == 1
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            await io.close()

    asyncio.run(run())


def test_async_preparation_failure_releases_without_publication(tmp_path):
    async def run():
        owner, io = album_writes.Owner(), Workers(1, "completion-test")
        published: list[frozenset[Path]] = []
        owner.on_completed = published.append
        reservation = await owner.reserve_async([tmp_path], io)

        async def prepare():
            raise ValueError("stale review")

        async def complete():
            pytest.fail("refused review reached the file write")

        try:
            with pytest.raises(ValueError, match="stale review"):
                await reservation.run_complete_async(complete, io, prepare=prepare)
            assert published == []
            assert not owner.writing([tmp_path])
        finally:
            await io.close()

    asyncio.run(run())


def test_accepted_action_finishes_recording_through_request_cancel_and_shutdown():
    activity_store.init_memory()

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        entered, release = asyncio.Event(), asyncio.Event()

        async def complete():
            assert background.current() is jobs
            assert jobs.owns_current_job()
            entered.set()
            await asyncio.wait_for(release.wait(), 5)
            await activity.record_async(jobs.store.events, "Settings updated")

        with activity_store.action() as action:
            task = asyncio.create_task(jobs.complete(complete))
        closing = None
        try:
            await asyncio.wait_for(entered.wait(), 5)
            task.cancel()
            await checkpoint()
            closing = asyncio.create_task(jobs.close())
            await checkpoint()
            assert not closing.done()
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            await asyncio.wait_for(closing, 5)
            entries = activity_store.recent()
            assert len(entries) == 1
            assert entries[0].message == "Settings updated"
            assert entries[0].action_id == action
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            await jobs.close()

    asyncio.run(run())


def test_accepted_action_shares_job_bound_and_shutdown_refuses_new_work():
    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        entered, release = asyncio.Event(), asyncio.Event()
        started = 0

        async def hold():
            nonlocal started
            started += 1
            if started == 24:
                entered.set()
            await asyncio.wait_for(release.wait(), 5)

        tasks = [asyncio.create_task(jobs.complete(hold)) for _ in range(24)]
        try:
            await asyncio.wait_for(entered.wait(), 5)
            with pytest.raises(album_writes.Busy):
                await jobs.complete(hold)
            jobs.stop()
            with pytest.raises(background.Stopped):
                await jobs.complete(hold)
            assert started == 24
        finally:
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            await jobs.close()

    asyncio.run(run())


def test_accepted_album_keeps_native_reads_through_shutdown(tmp_path):
    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        entered, release = asyncio.Event(), asyncio.Event()
        completed = []

        async def first_read():
            entered.set()
            await asyncio.wait_for(release.wait(), 5)
            return "first"

        async def last_read():
            return "last"

        async def complete():
            completed.append(await jobs.read(first_read))
            completed.append(await jobs.read(last_read))
            await jobs.write_io.run(lambda: (tmp_path / "written").write_text("finished"))

        closing = None
        try:
            assert await jobs.start_write_async([tmp_path], complete) is None
            await asyncio.wait_for(entered.wait(), 5)
            closing = asyncio.create_task(jobs.close())
            await checkpoint()
            assert not closing.done()
            release.set()
            await asyncio.wait_for(closing, 5)
            assert completed == ["first", "last"]
            assert (tmp_path / "written").read_text() == "finished"
        finally:
            release.set()
            await jobs.close()

    asyncio.run(run())


def test_read_response_cancellation_abandons_unfinished_render():
    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        entered, cancelled = asyncio.Event(), asyncio.Event()

        async def respond():
            entered.set()
            try:
                await asyncio.wait_for(asyncio.Event().wait(), 5)
            except asyncio.CancelledError:
                cancelled.set()
                raise
            pytest.fail("cancelled response reached rendering")

        task = asyncio.create_task(jobs.respond(respond))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert cancelled.is_set()
            await asyncio.wait_for(jobs.close(), 5)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await jobs.close()

    asyncio.run(run())
