"""Stored release evidence must use the live owner's connection, without HTTP."""

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import httpx
import pytest
from starlette.requests import Request

from harmonist import activity_store, album_writes, background, mb_cache, mb_lookup, retag
from harmonist.job_store import JobStore
from harmonist.models import Album
from harmonist.web import main
from test.test_web import _make_tagged_album, _release_for_match, cfg, client

__all__ = ["cfg", "client"]


@pytest.mark.parametrize("reader", ["payload", "snapshot", "time", "urls", "group"])
def test_worker_cache_reads_use_the_owned_connection(monkeypatch, reader):
    activity_store.init_memory()
    payload = {"id": "release", "title": "Stored answer"}
    activity_store.store_release("release", mb_cache._key(mb_lookup.RELEASE_INCLUDES), payload)
    activity_store.store_release(
        "release",
        mb_cache._key(mb_lookup.RELEASE_URL_INCLUDES),
        {"url-relation-list": [{"target": "https://band.test/album/music"}]},
    )
    activity_store.store_release(
        "group", mb_cache._group_key(), {"release-list": [payload], "release-count": 2}
    )
    mb_cache.configure(timedelta(hours=1))
    readers = {
        "payload": lambda: mb_cache.stored_release("release"),
        "snapshot": lambda: mb_cache.stored_release_snapshot("release"),
        "time": lambda: mb_cache.fetched_at("release"),
        "urls": lambda: mb_cache.stored_release_urls("release"),
        "group": lambda: mb_cache.stored_release_group_editions("group"),
    }

    def forbidden(*args, **kwargs):
        pytest.fail("runtime cache read used synchronous SQL or made a provider request")

    monkeypatch.setattr(activity_store, "cached_release", forbidden)
    monkeypatch.setattr(mb_lookup, "fetch_release", forbidden)
    monkeypatch.setattr(mb_lookup, "fetch_release_async", forbidden)

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        try:
            with background.using(jobs):
                result = await jobs.io.run(readers[reader])
            match reader:
                case "payload":
                    assert result == payload
                case "snapshot":
                    assert result.payload == payload
                    assert result.fetched_at is not None
                case "time":
                    assert result is not None
                case "urls":
                    assert result == ["https://band.test/album/music"]
                case "group":
                    assert result == ([payload], 2)
        finally:
            await jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize("memory", [False, True])
def test_selected_batches_preserve_keys_timestamps_and_reset(tmp_path, monkeypatch, memory):
    activity_store.init_memory() if memory else activity_store.init(tmp_path / "activity.db")
    inc = mb_cache._key(mb_lookup.RELEASE_INCLUDES)
    payload = _release_for_match("wanted", n_tracks=1)
    activity_store.store_release("wanted", inc, payload)
    activity_store.store_release("unwanted", inc, {"id": "unwanted"})
    activity_store.store_release("different-includes", "other", {"id": "different-includes"})
    stamp = datetime(2020, 1, 1, tzinfo=UTC)
    activity_store._ensure().execute(
        "UPDATE mb_release_cache SET fetched_at = ? WHERE mbid = 'wanted'", (stamp.isoformat(),)
    )
    queries: list[str] = []
    connect = activity_store.open_async_connection

    def traced():
        conn = connect()
        conn.set_trace_callback(queries.append)
        return conn

    monkeypatch.setattr(activity_store, "open_async_connection", traced)

    async def run():
        store = JobStore()
        try:
            assert await mb_cache.stored_releases_async([], store) == {}
            assert not queries
            found = await mb_cache.stored_releases_async(
                ["wanted", "wanted", "different-includes", *(f"missing-{i}" for i in range(500))],
                store,
            )
            assert set(found) == {"wanted"}
            assert found["wanted"].payload == payload
            assert found["wanted"].fetched_at == stamp
            assert mb_cache.release_answer_due(found["wanted"])
            selects = [sql for sql in queries if "SELECT mbid, payload" in sql]
            assert len(selects) == 2
            assert all("'unwanted'" not in sql for sql in selects)
            assert sum(sql.count("'wanted'") for sql in selects) == 1
            activity_store.init_memory()
            assert await mb_cache.stored_releases_async(["wanted"], store) == {}
            await store.store_release("wanted", inc, {**payload, "title": "After reset"})
            assert (await mb_cache.stored_releases_async(["wanted"], store))["wanted"].payload[
                "title"
            ] == "After reset"
        finally:
            await store.close()

    asyncio.run(run())


def test_failed_batch_discards_partial_answers_and_does_not_mirror(monkeypatch, caplog):
    activity_store.init_memory()
    inc = mb_cache._key(mb_lookup.RELEASE_INCLUDES)
    activity_store.store_release("a", inc, {"id": "a"})
    original = activity_store.release_from_row

    def fail_after_first(mbid, row):
        answer = original(mbid, row)
        # The first batch succeeds, then the next batch hits a real SQL error.
        activity_store._ensure().execute("DROP TABLE mb_release_cache")
        return answer

    monkeypatch.setattr(activity_store, "release_from_row", fail_after_first)
    forbidden = Mock(
        side_effect=AssertionError("async diagnostics reentered synchronous recording")
    )
    monkeypatch.setattr(activity_store, "append", forbidden)

    async def run():
        store = JobStore()
        try:
            assert await store.cached_releases(["a", *(f"z-{i}" for i in range(500))], inc) == {}
        finally:
            await store.close()

    asyncio.run(run())
    assert any("cached_releases failed" in r.message for r in caplog.records)
    forbidden.assert_not_called()


@pytest.mark.parametrize("change", ["none", "changed", "missing"])
def test_final_review_reads_current_store_instead_of_page_snapshot(client, monkeypatch, change):
    payload = _release_for_match("reviewed", n_tracks=1)
    inc = mb_cache._key(mb_lookup.RELEASE_INCLUDES)
    activity_store.store_release("reviewed", inc, payload)
    fingerprint = retag.release_fingerprint(payload, "reviewed")
    network = Mock(side_effect=AssertionError("a reviewed write must not fetch"))
    monkeypatch.setattr(mb_lookup, "fetch_release", network)
    monkeypatch.setattr(mb_lookup, "fetch_release_async", network)

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        monkeypatch.setattr(client.app.state.scan_runner, "jobs", jobs)
        request = Request({"type": "http", "app": client.app})
        try:
            await main._prepare_page_releases(request, ["reviewed"])
            assert main._page_release(request, "reviewed") == payload
            if change == "changed":
                await jobs.store.store_release("reviewed", inc, {**payload, "title": "Changed"})
            elif change == "missing":
                activity_store.init_memory()
            else:
                # Expiry never makes explicit confirmation spend a request.
                mb_cache.configure(timedelta(0))
            forbidden = Mock(side_effect=AssertionError("final check used synchronous SQL"))
            monkeypatch.setattr(activity_store, "cached_release", forbidden)
            with background.using(jobs):
                if change == "none":
                    assert (
                        await jobs.io.run(lambda: retag.reviewed_release("reviewed", fingerprint))
                        == payload
                    )
                else:
                    with pytest.raises(retag.ConfirmationChanged):
                        await jobs.io.run(lambda: retag.reviewed_release("reviewed", fingerprint))
            # Page labels retain their own evidence, never the write's contract.
            assert main._page_release(request, "reviewed") == payload
            forbidden.assert_not_called()
            network.assert_not_called()
        finally:
            await jobs.close()

    asyncio.run(run())


def test_accepted_write_reads_after_stop_and_cancellation_before_store_closes(
    tmp_path, monkeypatch
):
    activity_store.init_memory()
    payload = _release_for_match("accepted", n_tracks=1)
    activity_store.store_release("accepted", mb_cache._key(mb_lookup.RELEASE_INCLUDES), payload)
    fingerprint = retag.release_fingerprint(payload, "accepted")
    monkeypatch.setattr(
        activity_store, "cached_release", Mock(side_effect=AssertionError("sync SQL"))
    )

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()
        completed = []

        def write():
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            completed.append(retag.reviewed_release("accepted", fingerprint))

        with background.using(jobs), album_writes.using(jobs.writes):
            reservation = jobs.writes.reserve([tmp_path])
            task = asyncio.create_task(reservation.run_async(write, jobs.write_io))
            closing = None
            try:
                await asyncio.wait_for(entered.wait(), 5)
                task.cancel()
                jobs.stop()
                closing = asyncio.create_task(jobs.close())
                assert not task.done() and not closing.done()
            finally:
                release.set()
                try:
                    with pytest.raises(asyncio.CancelledError):
                        await task
                finally:
                    await asyncio.wait_for(closing if closing is not None else jobs.close(), 5)
        assert completed == [payload]
        assert jobs.store._db._connection is None
        assert not jobs.writes.any_writing()

    asyncio.run(run())


@pytest.mark.parametrize("surface", ["album", "comparison"])
def test_page_cache_wait_leaves_file_worker_free_and_cancellation_drains(
    client, cfg, monkeypatch, surface
):
    _make_tagged_album(cfg, "OwnedRead", mbid="page-release", tagged_at=datetime.now(UTC))
    payload = _release_for_match("page-release", n_tracks=1)
    activity_store.store_release("page-release", mb_cache._key(mb_lookup.RELEASE_INCLUDES), payload)
    url = "/album/page-release" if surface == "album" else "/library/page-release/compare"

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        monkeypatch.setattr(client.app.state.scan_runner, "jobs", jobs)
        # Use the runtime bridge context without starting scanners or HTTP providers.
        monkeypatch.setattr(client.app.state, "musicbrainz", None, raising=False)
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        released = threading.Event()
        connect = activity_store.open_async_connection

        def traced():
            conn = connect()

            def trace(sql):
                if "SELECT payload, fetched_at FROM mb_release_cache" in sql:
                    loop.call_soon_threadsafe(entered.set)
                    assert released.wait(5)

            conn.set_trace_callback(trace)
            return conn

        monkeypatch.setattr(activity_store, "open_async_connection", traced)
        reading = closing = None
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=client.app), base_url="http://testserver"
            ) as browser:
                reading = asyncio.create_task(browser.get(url))
                await asyncio.wait_for(entered.wait(), 5)
                assert await asyncio.wait_for(jobs.io.run(lambda: "free"), 1) == "free"
                reading.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await reading
                closing = asyncio.create_task(jobs.close())
                assert not closing.done()
        finally:
            released.set()
            if reading is not None:
                reading.cancel()
                await asyncio.gather(reading, return_exceptions=True)
            await asyncio.wait_for(closing if closing is not None else jobs.close(), 5)
        assert jobs.store._db._connection is None and not jobs.store._db._pending

    asyncio.run(run())


def test_album_page_keeps_payload_and_timestamp_together_without_sync_cache(
    client, cfg, monkeypatch
):
    _make_tagged_album(cfg, "Snapshot", mbid="snapshot", tagged_at=datetime.now(UTC))
    payload = {**_release_for_match("snapshot", n_tracks=1), "title": "Original stored title"}
    inc = mb_cache._key(mb_lookup.RELEASE_INCLUDES)
    activity_store.store_release("snapshot", inc, payload)
    original_read = client.app.state.scan_runner.jobs.store.cached_release
    observed = []

    async def read(mbid, includes):
        cached = await original_read(mbid, includes)
        if mbid == "snapshot" and includes == inc:
            observed.append(cached)
            # A background refresh can finish while History/the files are read.
            await client.app.state.scan_runner.jobs.store.store_release(
                "snapshot", inc, {**payload, "title": "Later title"}
            )
        return cached

    monkeypatch.setattr(client.app.state.scan_runner.jobs.store, "cached_release", read)
    forbidden = Mock(side_effect=AssertionError("page presentation must await cache evidence"))
    for name in ("stored_release", "stored_release_snapshot", "fetched_at"):
        monkeypatch.setattr(mb_cache, name, forbidden)
    network = Mock(side_effect=AssertionError("drawing an album page must not fetch"))
    monkeypatch.setattr(mb_lookup, "fetch_release", network)
    monkeypatch.setattr(mb_lookup, "fetch_release_async", network)
    response = client.get("/album/snapshot")
    assert response.status_code == 200
    assert "Original stored title" in response.text and "Later title" not in response.text
    assert len(observed) == 1
    assert response.context["mb_read_at"] == observed[0].fetched_at
    forbidden.assert_not_called()
    network.assert_not_called()


@pytest.mark.parametrize("queued", [False, True])
def test_batch_cancellation_drops_queued_reads_and_drains_executing_reads(monkeypatch, queued):
    activity_store.init_memory()

    async def run():
        store = JobStore()
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()
        statements = []
        connect = activity_store.open_async_connection

        def traced():
            conn = connect()

            def trace(sql):
                statements.append(sql)
                if len(statements) == 1:
                    loop.call_soon_threadsafe(entered.set)
                    assert release.wait(5)

            conn.set_trace_callback(trace)
            return conn

        monkeypatch.setattr(activity_store, "open_async_connection", traced)
        blocker = reading = closing = None
        try:
            if queued:
                blocker = asyncio.create_task(store.cached_release("blocker", "inc"))
                await asyncio.wait_for(entered.wait(), 5)
            reading = asyncio.create_task(
                store.cached_releases([f"r-{i}" for i in range(501)], "inc")
            )
            # An event queued after the task guarantees it has entered admission.
            admitted = asyncio.Event()
            loop.call_soon(admitted.set)
            await admitted.wait()
            await asyncio.wait_for(entered.wait(), 5)
            reading.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reading
            closing = asyncio.create_task(store.close())
            assert not closing.done()
        finally:
            release.set()
            await asyncio.wait_for(closing if closing else store.close(), 5)
            await asyncio.gather(
                *(t for t in (blocker, reading) if t is not None), return_exceptions=True
            )
        assert sum("SELECT mbid, payload" in sql for sql in statements) == (0 if queued else 2)
        assert store._db._connection is None and not store._db._pending

    asyncio.run(run())


def test_gardener_rechecks_cache_after_file_assessment_before_publication(tmp_path, monkeypatch):
    from harmonist import gardener
    from harmonist.web.scan_runner import ScanRunner
    from test.test_gardener import _release, _store, _tagged

    baseline, older, newer = _release(), _release("Older change"), _release("Latest change")
    _tagged(tmp_path, baseline)
    _store(older)
    runner = ScanRunner(tmp_path)
    runner.refresh_now()
    gardener.configure(None, owner=runner)
    reading = runner.albums()[0]
    rechecks: list[Album] = []
    runner.set_on_rebuilt(rechecks.extend)
    plan_for = gardener.plan_for
    forbidden = Mock(side_effect=AssertionError("publication validation used synchronous SQL"))
    monkeypatch.setattr(activity_store, "cached_release", forbidden)

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()

        def plan(album, *args, **kwargs):
            result = plan_for(album, *args, **kwargs)
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return result

        monkeypatch.setattr(gardener, "plan_for", plan)
        with background.using(jobs):
            task = asyncio.create_task(jobs.io.run(lambda: gardener.refresh_flag(reading, older)))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                await jobs.store.store_release(
                    str(newer["id"]), mb_cache._key(mb_lookup.RELEASE_INCLUDES), newer
                )
            finally:
                release.set()
                result = await asyncio.wait_for(task, 5)
                await jobs.close()
        assert not result.accepted
        assert not runner.albums()[0].update_available
        assert rechecks
        forbidden.assert_not_called()

    asyncio.run(run())
