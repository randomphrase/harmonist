"""Accepted album completions retain shared cache evidence through shutdown."""

import asyncio
from datetime import timedelta
from functools import partial

import pytest

from harmonist import activity, activity_store, background, mb_cache, mb_lookup
from test.test_async_shutdown import checkpoint


def _cache(provider, jobs):
    if provider == "release":
        return partial(mb_cache.fetch_release_async, "release", jobs.store)
    return partial(mb_cache.fetch_release_urls_async, "release", jobs.store)


def _answer(provider):
    return (
        {"id": "release"} if provider == "release" else ["https://artist.bandcamp.com/album/title"]
    )


@pytest.mark.parametrize("provider", ["release", "urls"])
@pytest.mark.parametrize("phase", ["fetching", "before-fetch"])
def test_accepted_cache_evidence_finishes_recording_and_publication_after_stop(
    tmp_path, monkeypatch, provider, phase
):
    activity_store.init(tmp_path / "activity.db")
    monkeypatch.setattr(mb_cache, "_ttl", timedelta(hours=1))

    async def run():
        jobs = background.Jobs()
        jobs.attach_loop()
        accepted, fetching, proceed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        outcomes, calls = [], []
        get = _cache(provider, jobs)

        async def fetch(mbid):
            calls.append(mbid)
            fetching.set()
            await asyncio.wait_for(proceed.wait(), 5)
            return _answer(provider)

        async def publish(paths):
            outcomes.append("published")

        async def complete():
            accepted.set()
            if phase == "before-fetch":
                await asyncio.wait_for(proceed.wait(), 5)
            assert await get() == _answer(provider)
            # A following read still uses the populated cache after stop.
            assert await get() == _answer(provider)
            await activity.record_async(jobs.store.events, "Accepted album completed")
            outcomes.append("recorded")

        jobs.writes.on_completed_async = publish
        method = "fetch_release_async" if provider == "release" else "fetch_release_urls_async"
        monkeypatch.setattr(mb_lookup, method, fetch)
        try:
            assert await jobs.start_write_async([tmp_path], complete) is None
            await asyncio.wait_for((fetching if phase == "fetching" else accepted).wait(), 5)
            jobs.stop()
            await checkpoint()
            proceed.set()
            await asyncio.wait_for(jobs.close(), 5)
            assert outcomes == ["recorded", "published"], "shutdown abandoned accepted evidence"
            assert calls == ["release"], "completion bypassed the populated cache"
            assert [event.message for event in activity_store.recent()] == [
                "Accepted album completed"
            ]
        finally:
            proceed.set()
            await jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize("provider", ["release", "urls"])
@pytest.mark.parametrize("first", ["passive", "accepted"])
def test_passive_and_accepted_readers_keep_one_fetch_while_shutdown_cancels_passive_waiter(
    tmp_path, monkeypatch, provider, first
):
    activity_store.init(tmp_path / "activity.db")
    monkeypatch.setattr(mb_cache, "_ttl", timedelta(hours=1))

    async def run():
        jobs = background.Jobs()
        jobs.attach_loop()
        fetching, joined, proceed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        outcomes, calls, writes = [], [], []
        get = _cache(provider, jobs)
        share, store = jobs.store.refreshes.run, jobs.store.store_release

        async def sharing(key, fn, **kwargs):
            if key in jobs.store.refreshes._tasks:
                joined.set()
            return await share(key, fn, **kwargs)

        async def record(*args, **kwargs):
            writes.append(args)
            await store(*args, **kwargs)

        async def fetch(mbid):
            calls.append(mbid)
            fetching.set()
            await asyncio.wait_for(proceed.wait(), 5)
            return _answer(provider)

        async def complete():
            outcomes.append(await get())

        monkeypatch.setattr(jobs.store.refreshes, "run", sharing)
        monkeypatch.setattr(jobs.store, "store_release", record)
        method = "fetch_release_async" if provider == "release" else "fetch_release_urls_async"
        monkeypatch.setattr(mb_lookup, method, fetch)
        passive = None
        try:
            if first == "accepted":
                assert await jobs.start_write_async([tmp_path], complete) is None
            else:
                passive = asyncio.create_task(jobs.read(get))
            await asyncio.wait_for(fetching.wait(), 5)
            if first == "accepted":
                passive = asyncio.create_task(jobs.read(get))
            else:
                assert await jobs.start_write_async([tmp_path], complete) is None
            await asyncio.wait_for(joined.wait(), 5)
            jobs.stop()
            assert passive is not None
            with pytest.raises(background.Stopped):
                await asyncio.wait_for(passive, 5)
            proceed.set()
            await asyncio.wait_for(jobs.close(), 5)
            assert outcomes == [_answer(provider)], "passive cancellation abandoned the writer"
            assert len(calls) == len(writes) == 1, "sharing spent another provider request"
        finally:
            proceed.set()
            await jobs.close()
            if passive is not None:
                await asyncio.gather(passive, return_exceptions=True)

    asyncio.run(run())


def test_late_completion_replaces_cancelled_passive_fetch_but_drains_its_cleanup(
    tmp_path, monkeypatch
):
    activity_store.init(tmp_path / "activity.db")
    monkeypatch.setattr(mb_cache, "_ttl", timedelta(hours=1))

    async def run():
        jobs = background.Jobs()
        jobs.attach_loop()
        accepted, fetching, cleaning, cleaned, proceed, cleanup, completed, closing = (
            asyncio.Event() for _ in range(8)
        )
        calls = []
        close = jobs.store.refreshes._close

        async def fetch(mbid):
            calls.append(mbid)
            if len(calls) == 1:
                fetching.set()
                try:
                    await asyncio.wait_for(asyncio.Event().wait(), 5)
                finally:
                    cleaning.set()
                    await asyncio.wait_for(cleanup.wait(), 5)
                    cleaned.set()
            return _answer("urls")

        async def complete():
            accepted.set()
            await asyncio.wait_for(proceed.wait(), 5)
            assert await mb_cache.fetch_release_urls_async("release", jobs.store) == _answer("urls")
            completed.set()

        async def observed_close():
            closing.set()
            await close()

        monkeypatch.setattr(mb_lookup, "fetch_release_urls_async", fetch)
        monkeypatch.setattr(jobs.store.refreshes, "_close", observed_close)
        passive = asyncio.create_task(mb_cache.fetch_release_urls_async("release", jobs.store))
        shutdown = None
        try:
            await asyncio.wait_for(fetching.wait(), 5)
            assert await jobs.start_write_async([tmp_path], complete) is None
            await asyncio.wait_for(accepted.wait(), 5)
            jobs.stop()
            await asyncio.wait_for(cleaning.wait(), 5)
            proceed.set()
            await asyncio.wait_for(jobs.wait_idle(), 5)
            assert completed.is_set(), "shutdown refused a needed completion read"
            shutdown = asyncio.create_task(jobs.close())
            await asyncio.wait_for(closing.wait(), 5)
            await checkpoint()
            assert not shutdown.done(), "replacement forgot the cancelled fetch's cleanup"
            cleanup.set()
            await asyncio.wait_for(shutdown, 5)
            assert cleaned.is_set()
            assert calls == ["release", "release"]
        finally:
            proceed.set()
            cleanup.set()
            await jobs.close()
            await asyncio.gather(passive, *([shutdown] if shutdown else []), return_exceptions=True)

    asyncio.run(run())
