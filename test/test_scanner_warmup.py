"""Scanner cache preparation and its storage lifetime, using real files and SQL."""

import asyncio
import threading
from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock

import pytest

from harmonist import activity_store, contributions, mb_cache, mb_lookup, scanner, sidecar
from harmonist.web import main
from harmonist.web.scan_runner import ScanRunner
from test.test_gardener import _release, _tagged
from test.test_scan_runner import _await_scan
from test.test_web import cfg

__all__ = ["cfg"]


def _download(root):
    release = _release()
    album = _tagged(root, release)
    assert album.sidecar is not None
    sidecar.write(album.path, replace(album.sidecar, bandcamp_downloaded=True))
    activity_store.store_release(release["id"], mb_cache._key(mb_lookup.RELEASE_INCLUDES), release)
    activity_store.store_release(
        "rg-aaa", mb_cache._group_key(), {"release-list": [release], "release-count": 1}
    )
    return album.path


def _note(path, text):
    current = sidecar.read(path)
    assert current is not None
    sidecar.write(path, replace(current, notes=text))


@pytest.mark.parametrize("targeted", [False, True])
def test_scans_await_contribution_reads_and_reuse_unchanged_directories(
    tmp_path, monkeypatch, targeted
):
    activity_store.init(tmp_path / "activity.db")
    path = _download(tmp_path / "music")
    runner = ScanRunner(tmp_path / "music")
    if targeted:
        runner.refresh_now()
    forbidden = Mock(side_effect=AssertionError("scanner warm-up used synchronous cache SQL"))
    network = Mock(side_effect=AssertionError("scanner warm-up must stay offline"))
    monkeypatch.setattr(activity_store, "cached_release", forbidden)
    monkeypatch.setattr(mb_lookup, "fetch_release", network)
    monkeypatch.setattr(mb_lookup, "fetch_release_async", network)
    monkeypatch.setattr(mb_lookup, "browse_release_group_releases", network)
    mb_cache.configure(timedelta(0))

    async def run():
        runner.jobs.attach_loop()
        runner.attach_loop()
        try:
            await _await_scan(runner)
            if targeted:
                _note(path, "Changed")
                runner.request_refresh({path / ".harmonist.json"})
                started = asyncio.Event()
                asyncio.get_running_loop().call_soon(started.set)
                await started.wait()
                await _await_scan(runner)
            assert len(runner.albums()) == 1
            album = runner.albums()[0]
            observed = contributions.assess(album).observation
            assert observed is not None and observed.mbid == "rel-aaa"
            assert observed.group is not None
            assert observed.group_total == 1 and len(observed.group) == 1
            seq = runner.seq
            read = Mock(side_effect=AssertionError("unchanged directory reread SQL"))
            monkeypatch.setattr(runner.jobs.store, "cached_release", read)
            runner._kick_quiet()
            await _await_scan(runner)
            assert runner.albums()[0] is album and runner.seq == seq
            forbidden.assert_not_called()
            network.assert_not_called()
        finally:
            await runner.close()
            await runner.jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize("queued", [False, True])
def test_stopped_scan_cancels_sql_without_holding_the_file_worker(tmp_path, monkeypatch, queued):
    activity_store.init(tmp_path / "activity.db")
    _download(tmp_path / "music")
    runner = ScanRunner(tmp_path / "music")

    async def run():
        loop = asyncio.get_running_loop()
        entered, warming = asyncio.Event(), asyncio.Event()
        release = threading.Event()
        queries = []
        connect = activity_store.open_async_connection

        def traced():
            conn = connect()

            def trace(sql):
                if "SELECT payload, fetched_at FROM mb_release_cache" in sql:
                    queries.append(sql)
                    if len(queries) == 1:
                        loop.call_soon_threadsafe(entered.set)
                        assert release.wait(5)

            conn.set_trace_callback(trace)
            return conn

        monkeypatch.setattr(activity_store, "open_async_connection", traced)
        read = runner.jobs.store.cached_release

        async def reading(mbid, inc):
            if mbid == "rel-aaa":
                warming.set()
            return await read(mbid, inc)

        monkeypatch.setattr(runner.jobs.store, "cached_release", reading)
        runner.jobs.attach_loop()
        blocker = closing = None
        try:
            if queued:
                blocker = asyncio.create_task(read("blocker", "includes"))
                await asyncio.wait_for(entered.wait(), 5)
            runner.attach_loop()
            await asyncio.wait_for(warming.wait(), 5)
            await asyncio.wait_for(entered.wait(), 5)
            assert await asyncio.wait_for(runner._io.run(lambda: "free"), 1) == "free"
            runner.jobs.stop()
            await asyncio.wait_for(runner.close(), 5)
            assert runner.cache_size() == 0 and not runner.has_completed()
            closing = asyncio.create_task(runner.jobs.close())
            started = asyncio.Event()
            loop.call_soon(started.set)
            await started.wait()
            assert not closing.done(), "executing SQL was abandoned"
        finally:
            release.set()
            if blocker is not None:
                await asyncio.wait_for(blocker, 5)
            await runner.close()
            await asyncio.wait_for(closing if closing else runner.jobs.close(), 5)
        assert len(queries) == 1  # queued warm-up never ran; executing warm-up drained
        assert runner.jobs.store._db._connection is None

    asyncio.run(run())


@pytest.mark.parametrize("targeted", [False, True])
def test_delayed_scan_cannot_replace_newer_targeted_files_or_cache(tmp_path, monkeypatch, targeted):
    activity_store.init(tmp_path / "activity.db")
    path = _download(tmp_path / "music")
    runner = ScanRunner(tmp_path / "music")

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        runner.jobs.attach_loop()
        runner.attach_loop()
        try:
            await _await_scan(runner)
            read = runner.jobs.store.cached_release
            held = False

            async def reading(mbid, inc):
                nonlocal held
                cached = await read(mbid, inc)
                if mbid == "rel-aaa" and not held:
                    held = True
                    entered.set()
                    await release.wait()
                return cached

            monkeypatch.setattr(runner.jobs.store, "cached_release", reading)
            _note(path, "Earlier files")
            delayed: asyncio.Task[bool] | asyncio.Task[None] | None
            if targeted:
                delayed = asyncio.create_task(runner.refresh_album_async([path], notify=True))
            else:
                runner._kick_quiet()
                delayed = runner._task
                assert delayed is not None
            await asyncio.wait_for(entered.wait(), 5)
            _note(path, "Newer files")
            await runner.jobs.store.store_release(
                "rel-aaa",
                mb_cache._key(mb_lookup.RELEASE_INCLUDES),
                {**_release(), "barcode": "99"},
            )
            assert await runner.refresh_album_async([path], notify=True)
            newer = runner.albums()[0]
            release.set()
            await asyncio.wait_for(delayed, 5)
            assert runner.albums()[0] is newer
            assert newer.sidecar.notes == "Newer files"
            assert newer.contribution_observation.barcode == "99"
            assert runner._cache[path][1].sidecar.notes == "Newer files"
        finally:
            release.set()
            await runner.close()
            await runner.jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize("async_refresh", [False, True])
@pytest.mark.parametrize("changed_scan", [False, True])
def test_completed_refresh_survives_a_scan_publishing_during_its_read(
    tmp_path, monkeypatch, async_refresh, changed_scan
):
    """A scan's later publication need not contain the latest files (#1048)."""
    activity_store.init(tmp_path / "activity.db")
    path = _download(tmp_path / "music")
    runner = ScanRunner(tmp_path / "music")

    async def run():
        runner.jobs.attach_loop()
        runner.attach_loop()
        try:
            await _await_scan(runner)
            if changed_scan:
                _note(path, "Scan read before the write finished")
            contents = scanner.read_dir(path)
            assert contents is not None
            earlier = scanner.resolve_dir(
                path, contents.files, contents.videos, contents.signature, runner._cache
            )
            assert earlier is not None
            _note(path, "Completed write")
            publish = runner._publish_refresh
            reads = []

            def overtaken(fresh, baseline, *, notify):
                reads.append(set(fresh))
                if len(reads) == 1:
                    # Finish the scan after the refresh read the final files,
                    # but before it can publish them. The scan read earlier.
                    assert runner._try_publish(runner._baseline(), [earlier], notify=True)
                return publish(fresh, baseline, notify=notify)

            monkeypatch.setattr(runner, "_publish_refresh", overtaken)
            if async_refresh:
                complete = await runner.refresh_album_async([path], notify=True)
            else:
                complete = await runner.jobs.io.run(
                    lambda: runner.refresh_album([path], notify=True)
                )
            assert complete
            assert runner.albums()[0].sidecar.notes == "Completed write"
            assert reads == [{path}] * (2 if changed_scan else 1)
        finally:
            await runner.close()
            await runner.jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize("async_refresh", [False, True])
def test_repeated_refresh_conflicts_report_incomplete_for_scan_recovery(
    tmp_path, monkeypatch, async_refresh
):
    activity_store.init(tmp_path / "activity.db")
    path = _download(tmp_path / "music")
    runner = ScanRunner(tmp_path / "music")

    async def run():
        runner.jobs.attach_loop()
        runner.attach_loop()
        try:
            await _await_scan(runner)
            publish = runner._publish_refresh
            attempts = []

            def overtaken(fresh, baseline, *, notify):
                attempts.append(set(fresh))
                assert len(attempts) <= 2, "a busy folder must not cause unlimited rereads"
                # A distinct reading arrives during every attempt.
                current = runner._baseline()
                assert runner._try_publish(
                    current,
                    [entry._replace(album=replace(entry.album)) for entry in current.scanned],
                    notify=True,
                )
                return publish(fresh, baseline, notify=notify)

            monkeypatch.setattr(runner, "_publish_refresh", overtaken)
            if async_refresh:
                complete = await runner.refresh_album_async([path], notify=True)
            else:
                complete = await runner.jobs.io.run(
                    lambda: runner.refresh_album([path], notify=True)
                )
            assert not complete, "a discarded refresh must trigger the caller's recovery"
            assert attempts == [{path}, {path}]
        finally:
            await runner.close()
            await runner.jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize("missing", ["release", "group"])
def test_missing_scan_evidence_does_not_trigger_a_fetch(tmp_path, monkeypatch, missing):
    activity_store.init(tmp_path / "activity.db")
    _download(tmp_path / "music")
    inc = (
        mb_cache._key(mb_lookup.RELEASE_INCLUDES) if missing == "release" else mb_cache._group_key()
    )
    activity_store._ensure().execute("DELETE FROM mb_release_cache WHERE inc = ?", (inc,))
    forbidden = Mock(side_effect=AssertionError("scan must only await stored answers"))
    for module, name in (
        (activity_store, "cached_release"),
        (mb_lookup, "fetch_release_async"),
        (mb_lookup, "fetch_release"),
        (mb_lookup, "browse_release_group_releases"),
    ):
        monkeypatch.setattr(module, name, forbidden)
    runner = ScanRunner(tmp_path / "music")

    async def run():
        runner.jobs.attach_loop()
        runner.attach_loop()
        try:
            await _await_scan(runner)
            assert len(runner.albums()) == 1
            observation = runner.albums()[0].contribution_observation
            if missing == "release":
                assert observation is None
            else:
                assert observation is not None and observation.group is None
            forbidden.assert_not_called()
        finally:
            await runner.close()
            await runner.jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize("cancel_waiter", [False, True])
def test_lifespan_keeps_storage_through_the_final_scan_owed_by_a_job(
    cfg, monkeypatch, cancel_waiter
):
    cfg.paths.music_dir.mkdir(parents=True)
    cfg.paths.config_dir.mkdir(parents=True)
    app = main.create_app(cfg)
    runner = app.state.scan_runner
    runner.set_on_first_complete(lambda: None)
    _download(cfg.paths.music_dir)

    async def run():
        loop = asyncio.get_running_loop()
        entered, draining, done = asyncio.Event(), asyncio.Event(), asyncio.Event()
        finished = asyncio.Event()
        release = threading.Event()
        final_scans = []
        scan = runner._scan_once
        wait_idle = runner.jobs.wait_idle

        async def waiting():
            draining.set()
            await wait_idle()

        async def scanning(*, visible, finishing=False):
            if finishing:
                assert runner.jobs.store._db._shutdown._task is None, "storage closed before scan"
                final_scans.append(True)
            await scan(visible=visible, finishing=finishing)

        close_store = runner.jobs.store.close

        async def store_closed():
            await close_store()
            done.set()

        def accepted():
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            _download(cfg.paths.music_dir / "Arrived")
            runner.request_scan()

        lifespan = app.router.lifespan_context(app)
        await lifespan.__aenter__()
        close_provider = app.state.musicbrainz.close

        async def providers_closed():
            try:
                await close_provider()
            finally:
                finished.set()

        monkeypatch.setattr(app.state.musicbrainz, "close", providers_closed)
        closing = None
        try:
            await asyncio.wait_for(runner._task, 5)
            monkeypatch.setattr(runner.jobs, "wait_idle", waiting)
            monkeypatch.setattr(runner, "_scan_once", scanning)
            monkeypatch.setattr(runner.jobs.store, "close", store_closed)
            assert runner.jobs.start_async("completion", lambda: runner.jobs.io.run(accepted))
            await asyncio.wait_for(entered.wait(), 5)
            closing = asyncio.create_task(lifespan.__aexit__(None, None, None))
            await asyncio.wait_for(draining.wait(), 5)
            assert not closing.done() and not done.is_set()
            if cancel_waiter:
                closing.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await closing
        finally:
            release.set()
            if closing is None:
                closing = asyncio.create_task(lifespan.__aexit__(None, None, None))
            if not closing.cancelled():
                await asyncio.wait_for(closing, 5)
            await asyncio.wait_for(done.wait(), 5)
            # The application owns teardown even when its original waiter leaves.
            await asyncio.wait_for(finished.wait(), 5)
            await runner.close()
        assert final_scans == [True]
        assert len(runner.albums()) == 2
        assert all(a.contribution_observation is not None for a in runner.albums())

    asyncio.run(run())
