"""Equivalent passive misses share their provider work through publication."""

import asyncio
import threading
from datetime import timedelta
from functools import partial
from unittest.mock import AsyncMock

import aiosqlite
import httpx
import pytest

from harmonist import (
    activity_store,
    background,
    caa_async,
    caa_cache,
    demo,
    mb_cache,
    mb_client,
    mb_lookup,
)
from harmonist.job_store import JobStore
from test.test_mb_client import USER_AGENT, running


@pytest.fixture(autouse=True)
def freshness(monkeypatch):
    monkeypatch.setattr(mb_cache, "_ttl", timedelta(hours=1))
    monkeypatch.setattr(caa_cache, "_ttl", timedelta(days=7))


@pytest.mark.parametrize("provider", ["release", "listing"])
def test_equivalent_passive_misses_fetch_once_and_publish_once(tmp_path, monkeypatch, provider):
    activity_store.init(tmp_path / "activity.db")

    async def run():
        jobs = background.Jobs()
        jobs.attach_loop()
        archive = caa_async.Archive(jobs)
        entered, release, joined = asyncio.Event(), asyncio.Event(), asyncio.Event()
        calls, writes = [], []
        share = jobs.store.refreshes.run
        store = jobs.store.store_release

        async def sharing(key, fn, **kwargs):
            if key in jobs.store.refreshes._tasks:
                joined.set()
            return await share(key, fn, **kwargs)

        async def record(mbid, inc, payload, **kwargs):
            writes.append((mbid, inc))
            await store(mbid, inc, payload, **kwargs)

        async def fetch(*args):
            calls.append(args)
            entered.set()
            await asyncio.wait_for(release.wait(), 5)
            return {"id": "release"} if provider == "release" else []

        monkeypatch.setattr(jobs.store.refreshes, "run", sharing)
        # Hold both observations at a miss; a fast first publication must not
        # make broken sharing look correct by warming the second reader's row.
        monkeypatch.setattr(jobs.store, "cached_release", AsyncMock(return_value=None))
        monkeypatch.setattr(jobs.store, "store_release", record)
        monkeypatch.setattr(mb_lookup, "fetch_release_async", fetch)
        monkeypatch.setattr(archive, "fetch_listing", fetch)

        async def get():
            if provider == "release":
                return await mb_cache.fetch_release_async("release", jobs.store)
            return await archive.listing("release", "release")

        first = asyncio.create_task(get())
        second = None
        try:
            await asyncio.wait_for(entered.wait(), 5)
            second = asyncio.create_task(get())
            await asyncio.wait_for(joined.wait(), 5)
        finally:
            release.set()
            answers = await asyncio.wait_for(
                asyncio.gather(first, *([second] if second else [])), 5
            )
            await jobs.close()
            await archive.close()
        assert answers[0] == answers[1]
        assert len(calls) == 1, "equivalent readers spent duplicate provider requests"
        assert len(writes) == 1, "one shared answer was published more than once"
        inc = (
            mb_cache._key(mb_lookup.RELEASE_INCLUDES)
            if provider == "release"
            else caa_cache._listing_key("release")
        )
        assert activity_store.cached_release("release", inc) is not None

    asyncio.run(run())


@pytest.mark.parametrize("provider", ["release", "listing", "urls"])
def test_sync_and_async_readers_share_until_cache_publication(tmp_path, monkeypatch, provider):
    activity_store.init(tmp_path / "activity.db")

    async def run():
        jobs = background.Jobs()
        jobs.attach_loop()
        archive = caa_async.Archive(jobs)
        publishing, release, joined = asyncio.Event(), asyncio.Event(), asyncio.Event()
        writes = []
        store, share = jobs.store.store_release, jobs.store.refreshes.run

        async def record(*args, **kwargs):
            writes.append(args)
            publishing.set()
            await asyncio.wait_for(release.wait(), 5)
            await store(*args, **kwargs)

        async def sharing(key, fn, **kwargs):
            if key in jobs.store.refreshes._tasks:
                joined.set()
            return await share(key, fn, **kwargs)

        # Publication is held, so every reader still sees a cache miss. This
        # also makes a second inner freshness check unable to hide duplication.
        monkeypatch.setattr(jobs.store, "cached_release", AsyncMock(return_value=None))
        monkeypatch.setattr(jobs.store, "store_release", record)
        monkeypatch.setattr(jobs.store.refreshes, "run", sharing)
        payload = {"id": "release", "nested": {"title": "original"}}
        fetch = AsyncMock(return_value=payload if provider == "release" else [])
        monkeypatch.setattr(mb_lookup, "fetch_release_async", fetch)
        monkeypatch.setattr(mb_lookup, "fetch_release_urls_async", fetch)
        monkeypatch.setattr(archive, "fetch_listing", fetch)

        async def get():
            if provider == "release":
                return await mb_cache.fetch_release_async("release", jobs.store)
            if provider == "urls":
                return await asyncio.to_thread(mb_cache.fetch_release_urls, "release")
            return await archive.listing("release", "release")

        sync = (
            mb_cache.fetch_release
            if provider == "release"
            else mb_cache.fetch_release_urls
            if provider == "urls"
            else partial(caa_cache.listing, "release")
        )
        with background.using(jobs):
            first = asyncio.create_task(get())
            second = None
            try:
                await asyncio.wait_for(publishing.wait(), 5)
                second = asyncio.create_task(asyncio.to_thread(sync, "release"))
                await asyncio.wait_for(joined.wait(), 5)
                assert not first.done() and not second.done()
            finally:
                release.set()
                answers = await asyncio.wait_for(
                    asyncio.gather(first, *([second] if second else [])), 5
                )
                await jobs.close()
                await archive.close()
        assert fetch.await_count == len(writes) == 1
        first_answer, second_answer = answers
        assert first_answer == second_answer
        if provider == "release":
            assert isinstance(first_answer, dict) and isinstance(second_answer, dict)
            first_answer["nested"]["title"] = "changed"
            assert second_answer["nested"]["title"] == "original"

    asyncio.run(run())


@pytest.mark.parametrize("cancel_all", [False, True])
def test_abandoned_readers_leave_one_owned_fetch_and_cache_write(tmp_path, monkeypatch, cancel_all):
    activity_store.init(tmp_path / "activity.db")

    async def run():
        jobs = background.Jobs()
        jobs.attach_loop()
        entered, release, joined = asyncio.Event(), asyncio.Event(), asyncio.Event()
        calls = []

        async def fetch(mbid):
            calls.append(mbid)
            entered.set()
            await asyncio.wait_for(release.wait(), 5)
            return {"id": mbid}

        monkeypatch.setattr(mb_lookup, "fetch_release_async", fetch)
        monkeypatch.setattr(jobs.store, "cached_release", AsyncMock(return_value=None))

        async def another():
            joined.set()
            return await mb_cache.fetch_release_async("release", jobs.store)

        first = asyncio.create_task(mb_cache.fetch_release_async("release", jobs.store))
        second = None
        try:
            await asyncio.wait_for(entered.wait(), 5)
            second = asyncio.create_task(another())
            await asyncio.wait_for(joined.wait(), 5)
            readers = (first, second) if cancel_all else (first,)
            for reader in readers:
                reader.cancel()
            for reader in readers:
                with pytest.raises(asyncio.CancelledError):
                    await reader
            owned = tuple(jobs.store.refreshes._tasks.values())
            assert len(owned) == 1 and not owned[0].done()
            release.set()
            await asyncio.wait_for(asyncio.gather(*owned), 5)
            if not cancel_all:
                assert await second == {"id": "release"}
        finally:
            release.set()
            await jobs.close()
            await asyncio.gather(first, *([second] if second else []), return_exceptions=True)
        assert calls == ["release"]
        assert activity_store.cached_release("release", mb_cache._key(mb_lookup.RELEASE_INCLUDES))

    asyncio.run(run())


@pytest.mark.parametrize(
    "policy", ["explicit", "zero", "negative", "different_age", "different_id"]
)
def test_distinct_freshness_policies_and_keys_fetch_independently(tmp_path, monkeypatch, policy):
    activity_store.init(tmp_path / "activity.db")

    async def run():
        jobs = background.Jobs()
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def fetch(mbid):
            calls.append(mbid)
            if len(calls) == 2:
                entered.set()
            await asyncio.wait_for(release.wait(), 5)
            return {"id": mbid}

        monkeypatch.setattr(mb_lookup, "fetch_release_async", fetch)
        if policy in ("zero", "negative"):
            monkeypatch.setattr(mb_cache, "_ttl", timedelta(seconds=0 if policy == "zero" else -1))
        ages = (
            (None, mb_cache.FRESH)
            if policy == "explicit"
            else (timedelta(hours=1), timedelta(hours=2))
            if policy == "different_age"
            else (None, None)
        )
        tasks = [
            asyncio.create_task(
                mb_cache.fetch_release_async(
                    "other" if policy == "different_id" and index else "release",
                    jobs.store,
                    max_age=age,
                )
            )
            for index, age in enumerate(ages)
        ]
        try:
            await asyncio.wait_for(entered.wait(), 5)
        finally:
            release.set()
            await asyncio.gather(*tasks)
            await jobs.close()
        assert len(calls) == 2

    asyncio.run(run())


@pytest.mark.parametrize("error_type", [mb_lookup.MBError, mb_lookup.ReleaseGoneError])
def test_shared_failure_reaches_readers_and_a_later_call_retries(
    tmp_path, monkeypatch, caplog, error_type
):
    activity_store.init(tmp_path / "activity.db")

    async def run():
        jobs = background.Jobs()
        entered, release, joined = asyncio.Event(), asyncio.Event(), asyncio.Event()
        calls = []
        failure = error_type("provider answer")

        async def fetch(mbid):
            calls.append(mbid)
            if len(calls) == 1:
                entered.set()
                await asyncio.wait_for(release.wait(), 5)
                raise failure
            return {"id": mbid}

        monkeypatch.setattr(mb_lookup, "fetch_release_async", fetch)
        monkeypatch.setattr(jobs.store, "cached_release", AsyncMock(return_value=None))

        async def another():
            joined.set()
            return await mb_cache.fetch_release_async("release", jobs.store)

        first = asyncio.create_task(mb_cache.fetch_release_async("release", jobs.store))
        second = None
        try:
            await asyncio.wait_for(entered.wait(), 5)
            second = asyncio.create_task(another())
            await asyncio.wait_for(joined.wait(), 5)
            release.set()
            outcomes = await asyncio.gather(first, second, return_exceptions=True)
            assert all(outcome is failure for outcome in outcomes)
            assert (
                activity_store.cached_release("release", mb_cache._key(mb_lookup.RELEASE_INCLUDES))
                is None
            )
            assert await mb_cache.fetch_release_async("release", jobs.store) == {"id": "release"}
            assert calls == ["release", "release"]
        finally:
            release.set()
            await jobs.close()
            await asyncio.gather(first, *([second] if second else []), return_exceptions=True)

    asyncio.run(run())
    errors = [record for record in caplog.records if record.name == "harmonist.async_shared"]
    if error_type is mb_lookup.ReleaseGoneError:
        assert not errors, "a deleted release is an answer, not a background failure"
    else:
        assert len(errors) == 1 and errors[0].exc_info and errors[0]._activity


def test_demo_sync_bridges_share_offline_native_paths(tmp_path):
    activity_store.init(tmp_path / "activity.db")
    demo.install()

    async def run():
        jobs = background.Jobs()
        jobs.attach_loop()
        archive = caa_async.create(jobs)
        try:
            # No native MB client: accidentally reaching the network fails.
            with background.using(jobs):
                release, urls, images = await asyncio.gather(
                    asyncio.to_thread(mb_cache.fetch_release, "demo-rel-thamesmen"),
                    asyncio.to_thread(mb_cache.fetch_release_urls, "demo-rel-thamesmen"),
                    asyncio.to_thread(caa_cache.listing, "release", "demo-rel-thamesmen"),
                )
            assert release["title"] == "Gimme Some Money"
            assert urls == demo.fetch_release_urls("demo-rel-thamesmen")
            assert images == demo.fetch_listing("release", "demo-rel-thamesmen")
        finally:
            await jobs.close()
            await archive.close()

    asyncio.run(run())


def test_cancelled_close_waiter_still_finishes_accepted_cache_write(tmp_path, monkeypatch):
    activity_store.init(tmp_path / "activity.db")

    async def run():
        store = JobStore()
        entered, closed, closing_started = asyncio.Event(), asyncio.Event(), asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        open_connection, close_connection = (
            activity_store.open_async_connection,
            aiosqlite.Connection.close,
        )

        def open_held():
            connection = open_connection()
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return connection

        async def close_observed(connection):
            await close_connection(connection)
            closed.set()

        async def close():
            closing_started.set()
            await store.close()

        monkeypatch.setattr(store, "cached_release", AsyncMock(return_value=None))
        monkeypatch.setattr(
            mb_lookup, "fetch_release_async", AsyncMock(return_value={"id": "release"})
        )
        monkeypatch.setattr(activity_store, "open_async_connection", open_held)
        monkeypatch.setattr(aiosqlite.Connection, "close", close_observed)
        reader = asyncio.create_task(mb_cache.fetch_release_async("release", store))
        closing = None
        try:
            await asyncio.wait_for(entered.wait(), 5)
            closing = asyncio.create_task(close())
            await asyncio.wait_for(closing_started.wait(), 5)
            closing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await closing
            release.set()
            await asyncio.wait_for(closed.wait(), 2)
            assert activity_store.cached_release(
                "release", mb_cache._key(mb_lookup.RELEASE_INCLUDES)
            )
        finally:
            release.set()
            await store.close()
            await asyncio.gather(reader, *([closing] if closing else []), return_exceptions=True)

    asyncio.run(run())


def test_shutdown_cancels_a_sync_cache_reader_without_reporting_job_failure(
    tmp_path, monkeypatch, caplog
):
    activity_store.init(tmp_path / "activity.db")

    async def run():
        jobs = background.Jobs()
        jobs.attach_loop()
        entered = asyncio.Event()

        async def fetch(mbid):
            entered.set()
            await asyncio.Future()

        monkeypatch.setattr(mb_lookup, "fetch_release_async", fetch)
        assert jobs.start_async(
            "passive", lambda: jobs.io.run(lambda: mb_cache.fetch_release("release"))
        )
        await asyncio.wait_for(entered.wait(), 5)
        await asyncio.wait_for(jobs.close(), 5)
        assert (
            activity_store.cached_release("release", mb_cache._key(mb_lookup.RELEASE_INCLUDES))
            is None
        )

    asyncio.run(run())
    assert not [record for record in caplog.records if record.levelname == "ERROR"]


def test_shutdown_refuses_a_late_passive_read_without_reporting_job_failure(
    tmp_path, monkeypatch, caplog
):
    activity_store.init(tmp_path / "activity.db")

    async def run():
        jobs = background.Jobs()
        jobs.attach_loop()
        entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
        fetch = AsyncMock(return_value={"id": "release"})
        monkeypatch.setattr(mb_lookup, "fetch_release_async", fetch)

        async def check():
            entered.set()
            await asyncio.wait_for(release.wait(), 5)
            try:
                await mb_cache.fetch_release_async("release", jobs.store)
            finally:
                finished.set()

        assert jobs.start_async("passive", check)
        try:
            await asyncio.wait_for(entered.wait(), 5)
            jobs.stop()
            release.set()
            await asyncio.wait_for(jobs.close(), 5)
            assert finished.is_set()
            fetch.assert_not_awaited()
        finally:
            release.set()
            await jobs.close()

    asyncio.run(run())
    assert not [record for record in caplog.records if record.levelname == "ERROR"]


@pytest.mark.parametrize("offline", [False, True])
def test_listing_bridge_can_finish_with_its_callers_file_pool_full(tmp_path, monkeypatch, offline):
    activity_store.init(tmp_path / "activity.db")

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        archive: caa_async.Archive
        if offline:
            monkeypatch.setattr(demo, "_delay", lambda: 0)
            archive = demo.DemoArchive(jobs)
        else:
            archive = caa_async.Archive(
                jobs,
                http=httpx.AsyncClient(
                    transport=httpx.MockTransport(
                        lambda request: httpx.Response(200, json={"images": []})
                    )
                ),
            )
        with background.using(jobs):
            task = asyncio.create_task(jobs.io.run(partial(caa_cache.listing, "release", "absent")))
            try:
                assert await asyncio.wait_for(asyncio.shield(task), 2) == []
            finally:
                await jobs.close()
                await archive.close()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_request_keys_separate_native_mb_includes_and_archive_entity_kinds(tmp_path):
    activity_store.init(tmp_path / "activity.db")

    async def run():
        jobs = background.Jobs()
        jobs.attach_loop()
        mb_calls, caa_calls = [], []
        url = "https://artist.bandcamp.com/album/title"

        def musicbrainz(request):
            mb_calls.append(request)
            return httpx.Response(
                200,
                json={
                    "id": "release",
                    "title": "Release",
                    "relations": [
                        {
                            "type": "purchase for download",
                            "target-type": "url",
                            "url": {"id": "url", "resource": url},
                        }
                    ],
                },
            )

        def cover_archive(request):
            caa_calls.append(request.url.path)
            return httpx.Response(
                200,
                json={
                    "images": [
                        {
                            "id": request.url.path,
                            "front": True,
                            "image": "https://archive.example/image.png",
                        }
                    ]
                },
            )

        archive = caa_async.Archive(
            jobs, http=httpx.AsyncClient(transport=httpx.MockTransport(cover_archive))
        )
        client = mb_client.Client(USER_AGENT, transport=httpx.MockTransport(musicbrainz))
        async with running(client):
            with background.using(jobs):
                try:
                    release, urls, images, group = await asyncio.gather(
                        mb_cache.fetch_release_async("release", jobs.store),
                        asyncio.to_thread(mb_cache.fetch_release_urls, "release"),
                        archive.listing("release", "release"),
                        asyncio.to_thread(caa_cache.listing, "release-group", "release"),
                    )
                    assert release["title"] == "Release" and urls == [url]
                    assert images[0].image_id == "/release/release"
                    assert group[0].image_id == "/release-group/release"
                    includes = [set(request.url.params["inc"].split("+")) for request in mb_calls]
                    assert len(includes) == 2
                    assert set(mb_lookup.RELEASE_INCLUDES) in includes
                    assert set(mb_lookup.RELEASE_URL_INCLUDES) in includes
                    assert sorted(caa_calls) == ["/release-group/release", "/release/release"]
                finally:
                    await jobs.close()
                    await archive.close()

    asyncio.run(run())


def test_reset_rejects_an_old_publication_waiting_for_database_access(tmp_path, monkeypatch):
    activity_store.init(tmp_path / "old.db")

    async def run():
        store = JobStore()
        requested, reply, held, release, writing = (asyncio.Event() for _ in range(5))
        write = store.store_release

        async def fetch(mbid):
            requested.set()
            await asyncio.wait_for(reply.wait(), 5)
            return {"id": mbid}

        async def block(conn):
            held.set()
            await asyncio.wait_for(release.wait(), 5)

        async def record(*args, **kwargs):
            writing.set()
            await write(*args, **kwargs)

        monkeypatch.setattr(mb_lookup, "fetch_release_async", fetch)
        monkeypatch.setattr(store, "store_release", record)
        reader = asyncio.create_task(mb_cache.fetch_release_async("release", store))
        blocker = None
        try:
            await asyncio.wait_for(requested.wait(), 5)
            blocker = asyncio.create_task(store._db.run(block, write=False))
            await asyncio.wait_for(held.wait(), 5)
            reply.set()
            await asyncio.wait_for(writing.wait(), 5)
            activity_store.init(tmp_path / "new.db")
            release.set()
            await asyncio.wait_for(reader, 5)
            assert (
                activity_store.cached_release("release", mb_cache._key(mb_lookup.RELEASE_INCLUDES))
                is None
            )
        finally:
            release.set()
            reply.set()
            await store.close()
            await asyncio.gather(reader, *([blocker] if blocker else []), return_exceptions=True)

    asyncio.run(run())
