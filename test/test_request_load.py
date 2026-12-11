"""Background request pacing waits on the loop, leaving file workers available."""

import asyncio
import threading
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

from harmonist import background, gardener, mb_cache, request_load
from harmonist.models import Album


@pytest.mark.parametrize("stop", [False, True])
def test_cached_recheck_waits_without_occupying_a_file_worker(tmp_path, monkeypatch, stop):
    from test.test_gardener import _release, _store, _tagged

    album = _tagged(tmp_path, _release(title="Before"))
    assert album.sidecar is not None
    album = replace(album, sidecar=replace(album.sidecar, bandcamp_downloaded=True))
    _store(_release(title="After"))
    published: list[Album] = []

    def publish(old, value, **kwargs):
        published.append(value)
        return value

    monkeypatch.setattr(
        gardener,
        "_owner",
        SimpleNamespace(
            current=lambda old: album,
            recheck=lambda old: pytest.fail("unexpected stale assessment"),
            publish_assessment=publish,
        ),
    )

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        cache_read = asyncio.Event()
        stored = mb_cache.stored_release_snapshot_async

        async def snapshot(*args, **kwargs):
            result = await stored(*args, **kwargs)
            cache_read.set()
            return result

        monkeypatch.setattr(mb_cache, "stored_release_snapshot_async", snapshot)
        try:
            with request_load.serving():
                assert jobs.start_async(
                    "recheck", lambda: gardener.recheck_rebuilt_async([album], jobs)
                )
                await asyncio.wait_for(cache_read.wait(), 2)
                if stop:
                    # Shutdown must not depend on the request finishing or on
                    # the ten-second pacing timeout expiring.
                    await asyncio.wait_for(jobs.close(), 1)
                else:
                    assert await asyncio.wait_for(jobs.io.run(lambda: "free"), 1) == "free"
                assert published == []
            await asyncio.wait_for(jobs.wait_idle(), 2)
            if not stop:
                assert len(published) == 1
                assert published[0].update_available
        finally:
            await jobs.close()

    asyncio.run(run())


def test_async_idle_wait_wakes_when_the_last_request_finishes_in_a_thread():
    async def run():
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        waiting = asyncio.Event()
        release = threading.Event()

        def request():
            with request_load.serving():
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(5), "request was never released"

        async def wait():
            loop.call_soon(waiting.set)
            return await request_load.wait_for_idle_async(timedelta(seconds=5))

        worker = threading.Thread(target=request)
        worker.start()
        try:
            await asyncio.wait_for(entered.wait(), 2)
            with request_load.serving():
                waiter = asyncio.create_task(wait())
                await asyncio.wait_for(waiting.wait(), 2)
                release.set()
                await asyncio.to_thread(worker.join, 2)
                assert not worker.is_alive()
                assert not waiter.done(), "another request is still being served"
            assert await asyncio.wait_for(waiter, 2)
        finally:
            release.set()
            await asyncio.to_thread(worker.join, 2)

    asyncio.run(run())


@pytest.mark.parametrize("cancel", [False, True])
def test_retired_idle_wait_does_not_disrupt_the_next_wait(cancel):
    async def run():
        loop = asyncio.get_running_loop()
        waiting = asyncio.Event()
        callback_errors = []
        loop.set_exception_handler(lambda _, context: callback_errors.append(context))

        async def wait(limit):
            loop.call_soon(waiting.set)
            return await request_load.wait_for_idle_async(limit)

        assert await request_load.wait_for_idle_async(timedelta(0))
        with request_load.serving():
            retired = asyncio.create_task(wait(timedelta(seconds=5) if cancel else timedelta(0)))
            await asyncio.wait_for(waiting.wait(), 2)
            if cancel:
                retired.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await retired
            else:
                assert not await asyncio.wait_for(retired, 2)
            waiting.clear()
            current = asyncio.create_task(wait(timedelta(seconds=5)))
            await asyncio.wait_for(waiting.wait(), 2)
        assert await asyncio.wait_for(current, 2)
        assert callback_errors == []

    asyncio.run(run())
