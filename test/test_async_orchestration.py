"""Async passes own completion without parking general or filesystem workers."""

import asyncio
import gc
import threading
import weakref
from functools import partial

import httpx
import pytest

from harmonist import activity_store, background, demo, gardener, mb_cache, mb_client, mb_lookup
from harmonist.web import main
from test.test_artist_identify import CAROL, CAROL_MB, identify
from test.test_artist_update_inbox import token_of
from test.test_artist_update_page import carol
from test.test_artist_web import artist_client
from test.test_gardener import _forget_what_was_asked, _release, _tagged
from test.test_mb_client import USER_AGENT, running
from test.test_web import cfg

__all__ = ["_forget_what_was_asked", "artist_client", "carol", "cfg", "identify"]


@pytest.mark.parametrize("stop", [False, True])
def test_update_check_awaits_native_http_without_holding_a_worker(cfg, monkeypatch, stop):
    cfg.paths.music_dir.mkdir(parents=True)
    cfg.paths.config_dir.mkdir(parents=True)
    cfg.gardener.level = "review"
    app = main.create_app(cfg)
    _tagged(cfg.paths.music_dir, _release())
    runner = app.state.scan_runner
    runner.jobs = background.Jobs(workers=1)
    runner.set_on_first_complete(lambda: None)
    create_client = mb_client.Client

    async def run():
        loop = asyncio.get_running_loop()
        busy, requested, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
        worker_release, network_release = threading.Event(), asyncio.Event()
        calls = []

        async def respond(request):
            calls.append(request.url.path)
            requested.set()
            try:
                await network_release.wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return httpx.Response(200, json={"id": "rel-aaa", "title": "A release"})

        def held_worker():
            loop.call_soon_threadsafe(busy.set)
            assert worker_release.wait(10)

        monkeypatch.setattr(
            mb_client,
            "Client",
            lambda agent: create_client(agent, transport=httpx.MockTransport(respond)),
        )
        async with app.router.lifespan_context(app):
            await asyncio.wait_for(runner._task, 5)
            assert runner.jobs.start("busy", held_worker)
            await asyncio.wait_for(busy.wait(), 5)
            try:
                assert (
                    main._update_check_if_idle(
                        app, app.state.sync_runner, app.state.reconcile_runner, runner
                    )
                    is None
                )
                await asyncio.wait_for(requested.wait(), 5)
                # A live provider wait holds neither the general worker nor
                # the single file-worker slot. Real cache work still progresses.
                assert await asyncio.wait_for(runner.jobs.io.run(lambda: 42), 5) == 42
                if stop:
                    runner.jobs.stop()
                    await asyncio.wait_for(cancelled.wait(), 5)
                else:
                    network_release.set()
            finally:
                network_release.set()
                worker_release.set()
                await asyncio.wait_for(runner.jobs.wait_idle(), 5)
            assert calls == ["/ws/2/release/rel-aaa"]
            cached = await runner.jobs.io.run(partial(mb_cache.stored_release, "rel-aaa"))
            assert (cached is None) == stop
            assert gardener._consecutive_failures == 0

    asyncio.run(run())


def test_async_jobs_coalesce_exclude_sync_duplicates_and_keep_action_scopes():
    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        entered, release = asyncio.Event(), asyncio.Event()
        completed, actions = [], []

        async def first():
            with activity_store.action() as action:
                actions.append(action)
                entered.set()
                await release.wait()
                completed.append("first")

        async def again(value):
            with activity_store.action() as action:
                actions.append(action)
                completed.append(value)

        with activity_store.action() as request:
            assert await asyncio.to_thread(jobs.start_async, "pass", first)
        await asyncio.wait_for(entered.wait(), 5)
        try:
            for value in range(20):
                assert jobs.start_async("pass", partial(again, value), repeat=True)
            assert not jobs.start("pass", lambda: completed.append("sync"), repeat=True)
            assert not jobs.start_async("pass", first)
            waiting = asyncio.Event()

            async def wait():
                waiting.set()
                await jobs.wait_idle()

            waiter = asyncio.create_task(wait())
            await asyncio.wait_for(waiting.wait(), 5)
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)
            waiting_again = asyncio.Event()

            async def wait_again():
                waiting_again.set()
                await jobs.wait_idle()

            next_waiter = asyncio.create_task(wait_again())
            await asyncio.wait_for(waiting_again.wait(), 5)
            assert not next_waiter.done(), "abandoning a waiter must not retire the job"
        finally:
            release.set()
            await asyncio.wait_for(jobs.wait_idle(), 5)
            await jobs.close()
        assert completed == ["first", 19]
        assert len(set(actions)) == 2 and request not in actions

    asyncio.run(run())


def test_job_owner_retains_a_suspended_task_until_it_finishes():
    async def run():
        jobs = background.Jobs()
        jobs.attach_loop()
        entered = asyncio.Event()
        reference = []

        async def suspended():
            reference.append(weakref.ref(asyncio.current_task()))
            entered.set()
            await asyncio.Future()

        assert jobs.start_async("suspended", suspended)
        await asyncio.wait_for(entered.wait(), 5)
        try:
            gc.collect()
            assert reference[0]() is not None, "the application must retain suspended jobs"
        finally:
            if task := reference[0]():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            else:
                # A broken owner lost the task; avoid stranding test teardown.
                for future in tuple(jobs._running):
                    future.cancel()
            await asyncio.wait_for(jobs.close(), 5)

    asyncio.run(run())


@pytest.mark.parametrize("when", ["refused", "queued", "accepted"])
def test_bulk_artist_shutdown_releases_claim_and_finishes_accepted_history(
    carol, monkeypatch, when
):
    client, path, file_key, lookup = carol
    app = client.app
    runner = app.state.scan_runner
    runner.set_on_first_complete(lambda: None)
    activity_store.store_artist(CAROL, {**CAROL_MB, "name": "Caroline"})
    token = token_of(client, file_key)
    before_history = activity_store.artist_history(CAROL)

    async def run():
        loop = asyncio.get_running_loop()
        at_history, draining = asyncio.Event(), asyncio.Event()
        release = threading.Event()
        record = activity_store.record_nfo_changes

        def held_history(*args, **kwargs):
            loop.call_soon_threadsafe(at_history.set)
            assert release.wait(10)
            return record(*args, **kwargs)

        monkeypatch.setattr(activity_store, "record_nfo_changes", held_history)
        lifespan = app.router.lifespan_context(app)
        await lifespan.__aenter__()
        await asyncio.wait_for(runner._task, 5)
        close_artist = app.state.artist_work.close

        async def drain_artist():
            draining.set()
            await close_artist()

        monkeypatch.setattr(app.state.artist_work, "close", drain_artist)
        closing = None
        try:
            if when == "refused":
                runner.jobs.stop()
            reason = main._start_bulk_artist_apply(app, {file_key: token})
            if when == "refused":
                assert reason is not None
            else:
                assert reason is None
            if when == "accepted":
                await asyncio.wait_for(at_history.wait(), 5)
            # In the queued case stop happens before the scheduled task starts.
            runner.jobs.stop()
            app.state.artist_work.stop()
            closing = asyncio.create_task(lifespan.__aexit__(None, None, None))
            await asyncio.wait_for(draining.wait(), 5)
            if when == "accepted":
                assert not closing.done()
                assert "<name>Caroline</name>" in path.read_text()
            release.set()
            await asyncio.wait_for(closing, 5)
        finally:
            release.set()
            if closing is None:
                closing = asyncio.create_task(lifespan.__aexit__(None, None, None))
            await asyncio.wait_for(closing, 5)
        assert not runner.jobs.writes.artist_queue
        assert not runner.jobs.writes.pass_lock.locked()
        assert (activity_store.artist_history(CAROL) != before_history) == (when == "accepted")
        if when == "accepted":
            events = [e for e in activity_store.recent() if e.artist_id == CAROL]
            outcomes = [e for e in events if e.message.startswith("Updated")]
            assert len(outcomes) == 1
            action = outcomes[0].action_id
            assert action is not None
            assert any(
                e.action_id == action and e.source == activity_store.Source.AUDIT for e in events
            )
            details = activity_store.nfo_changes_for(
                [e.id for e in events if e.action_id == action]
            )
            assert len(details) == 1
            assert next(iter(details.values())).changes["name"] == ["Carol", "Caroline"]
            assert any(p.name == "Caroline" for p in runner.nfo_inventory().profiles)

    asyncio.run(run())
    assert lookup.call_count == 0


def test_async_release_cache_preserves_canonical_ids_freshness_and_browse_pages():
    async def run():
        calls = []

        async def respond(request):
            calls.append(request.url.path)
            if request.url.path.endswith("/gone"):
                return httpx.Response(404, json={"error": "Not Found"})
            if request.url.path.endswith("/release"):
                return httpx.Response(
                    200,
                    json={
                        "releases": [{"id": "edition", "title": "Edition"}],
                        "release-count": 3,
                    },
                )
            return httpx.Response(200, json={"id": "canonical", "title": "Title"})

        jobs = background.Jobs()
        client = mb_client.Client(USER_AGENT, transport=httpx.MockTransport(respond))
        try:
            async with running(client):
                fetched = await mb_cache.fetch_release_async(
                    "old", jobs.cache, max_age=mb_cache.FRESH
                )
                cached = await mb_cache.fetch_release_async("canonical", jobs.cache)
                assert fetched == cached and fetched["id"] == "canonical"
                assert await jobs.io.run(partial(mb_cache.stored_release, "old")) is None
                assert calls == ["/ws/2/release/old"]
                await mb_cache.fetch_release_async("canonical", jobs.cache, max_age=mb_cache.FRESH)
                page = await mb_cache.fetch_release_group_editions_async("group", jobs.cache)
                assert [r["id"] for r in page[0]] == ["edition"] and page[1] == 3
                assert (
                    await jobs.io.run(partial(mb_cache.stored_release_group_editions, "group"))
                    == page
                )
                with pytest.raises(mb_lookup.ReleaseGoneError):
                    await mb_cache.fetch_release_async("gone", jobs.cache)
                assert await jobs.io.run(partial(mb_cache.stored_release, "gone")) is None
                assert calls == [
                    "/ws/2/release/old",
                    "/ws/2/release/canonical",
                    "/ws/2/release",
                    "/ws/2/release/gone",
                ]
        finally:
            await jobs.close()

    asyncio.run(run())


def test_demo_async_release_and_browse_stay_offline():
    # No app client is installed: reaching native HTTP raises immediately.
    demo.install()

    async def run():
        jobs = background.Jobs()
        try:
            release = await mb_cache.fetch_release_async(
                "demo-rel-thamesmen", jobs.cache, max_age=mb_cache.FRESH
            )
            assert release["title"] == "Gimme Some Money"
            group = release["release-group"]["id"]
            editions, total = await mb_cache.fetch_release_group_editions_async(group, jobs.cache)
            assert any(r["id"] == release["id"] for r in editions)
            assert total >= len(editions) > 0
            assert await jobs.io.run(partial(mb_cache.stored_release, release["id"])) == release
        finally:
            await jobs.close()

    asyncio.run(run())
