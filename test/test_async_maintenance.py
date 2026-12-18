"""Maintenance requests retain accepted changes through cancellation and shutdown."""

import asyncio
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from harmonist import (
    activity_store,
    background,
    config,
    mb_lookup,
    pending_downloads,
    provenance,
    sidecar,
)
from harmonist.web import main
from test.test_async_recording import HeldIO, HeldSQL
from test.test_async_shutdown import checkpoint
from test.test_gardener import _release, _tagged
from test.test_web import _make_album, _post_settings, cfg

__all__ = ["cfg"]


@pytest.mark.parametrize("sampled", [True, False])
def test_slow_mount_cannot_hold_liveness_or_local_diagnostics(cfg, monkeypatch, sampled):
    cfg.paths.music_dir.mkdir(parents=True)
    app = main.create_app(cfg)
    jobs = app.state.scan_runner.jobs

    async def run():
        jobs.attach_loop()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as browser:
            if sampled:
                healthy = (await browser.get("/healthz")).json()
                assert healthy["music_dir_exists"] and healthy["music_dir_writable"]
            held = HeldIO(main._is_writable)
            monkeypatch.setattr(main, "_is_writable", held)
            first = asyncio.create_task(browser.get("/healthz"))
            try:
                await held.reached()
                first.cancel()
                await asyncio.gather(first, return_exceptions=True)
                # Cancellation must not release a probe that's still in the kernel.
                health, memory = await asyncio.wait_for(
                    asyncio.gather(browser.get("/healthz"), browser.get("/debug/memory")), 2
                )
                assert memory.status_code == 200
                assert health.status_code == 200
                if sampled:
                    assert health.json() == healthy
                    assert health.headers["X-Harmonist-Music-Probe"] == "cached"
                else:
                    assert health.json()["status"] == "ok"
                    assert health.json()["music_dir_exists"] is None
                    assert health.json()["music_dir_writable"] is None
                    assert health.headers["X-Harmonist-Music-Probe"] == "unknown"
                assert held.on_loop == [False]
                held.release.set()
                cfg.paths.music_dir.rmdir()
                refreshed = await asyncio.wait_for(browser.get("/healthz"), 2)
                assert refreshed.json()["music_dir_exists"] is False
                assert refreshed.json()["music_dir_writable"] is False
            finally:
                held.release.set()
                await jobs.close()

    asyncio.run(run())


def test_late_probe_refreshes_the_next_slow_health_check(cfg, monkeypatch):
    cfg.paths.music_dir.mkdir(parents=True)
    app = main.create_app(cfg)
    jobs = app.state.scan_runner.jobs

    async def run():
        jobs.attach_loop()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as browser:
            assert (await browser.get("/healthz")).json()["music_dir_exists"]
            cfg.paths.music_dir.rmdir()
            first = HeldIO(main._is_writable)
            second = HeldIO(main._is_writable)
            try:
                monkeypatch.setattr(main, "_is_writable", first)
                cached = await asyncio.wait_for(browser.get("/healthz"), 2)
                await first.reached()
                assert cached.json()["music_dir_exists"]
                first.release.set()
                # The single probe worker must publish its late answer
                # before the next probe can start.
                monkeypatch.setattr(main, "_is_writable", second)
                updated = await asyncio.wait_for(browser.get("/healthz"), 2)
                await second.reached()
                assert updated.json()["music_dir_exists"] is False
                assert updated.headers["X-Harmonist-Music-Probe"] == "cached"
                assert int(updated.headers["X-Harmonist-Music-Probe-Age"]) >= 0
            finally:
                first.release.set()
                second.release.set()
                await jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize("content", ["", "temporary cookie fixture"])
def test_cookie_form_does_not_queue_behind_music_reads(cfg, content):
    app = main.create_app(cfg)
    jobs = app.state.scan_runner.jobs = background.Jobs(workers=1)

    async def run():
        jobs.attach_loop()
        held = HeldIO(lambda: None)
        read = asyncio.create_task(jobs.io.run(held))
        try:
            await held.reached()
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1",
                headers={"HX-Request": "true"},
            ) as browser:
                result = await asyncio.wait_for(
                    browser.post("/bandcamp/cookies", data={"cookies_text": content}), 2
                )
                assert result.status_code == 200
                if content:
                    assert result.headers["HX-Refresh"] == "true"
                    assert cfg.cookies_file.read_text() == content
                else:
                    assert "Paste your cookies.txt" in result.text
        finally:
            held.release.set()
            await read
            await jobs.close()

    asyncio.run(run())


def test_cancelled_cookie_save_finishes_before_shutdown(cfg, monkeypatch):
    app = main.create_app(cfg)
    jobs = app.state.scan_runner.jobs

    async def run():
        jobs.attach_loop()
        held = HeldIO(Path.write_text)
        monkeypatch.setattr(Path, "write_text", lambda path, *a, **kw: held(path, *a, **kw))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
            headers={"HX-Request": "true"},
        ) as browser:
            save = asyncio.create_task(
                browser.post("/bandcamp/cookies", data={"cookies_text": "fixture"})
            )
            try:
                await held.reached()
                save.cancel()
                await asyncio.gather(save, return_exceptions=True)
                assert len(jobs.local_io._running) == 1
                closing = asyncio.create_task(jobs.close())
                await checkpoint()
                assert not closing.done()
                held.release.set()
                await asyncio.wait_for(closing, 5)
                assert cfg.cookies_file.read_text() == "fixture"
            finally:
                held.release.set()
                await jobs.close()

    asyncio.run(run())


def test_settings_save_owns_file_live_config_and_activity_after_cancellation(cfg, monkeypatch):
    app = main.create_app(cfg)
    jobs = app.state.scan_runner.jobs

    async def run():
        jobs.attach_loop()
        held = HeldIO(config.write_settings)
        monkeypatch.setattr(config, "write_settings", held)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
            headers={"HX-Request": "true"},
        ) as browser:
            saving = asyncio.create_task(_post_settings(browser, max_downloads_per_sync="7"))
            try:
                await held.reached()
                saving.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await saving
                closing = asyncio.create_task(jobs.close())
                await checkpoint()
                assert not closing.done(), "shutdown abandoned the accepted Settings save"
                held.release.set()
                await asyncio.wait_for(closing, 5)
            finally:
                held.release.set()
                await asyncio.gather(saving, return_exceptions=True)
                await jobs.close()
        assert app.state.cfg.bandcamp.max_downloads_per_sync == 7
        assert "max_downloads_per_sync = 7" in (cfg.paths.config_dir / "harmonist.toml").read_text()
        events = [
            event for event in activity_store.recent(20) if event.message == "Settings updated"
        ]
        assert len(events) == 1
        assert events[0].action_id is not None

    asyncio.run(run())


def test_pending_decision_awaits_activity_without_holding_a_file_worker(cfg, monkeypatch):
    app = main.create_app(cfg)
    jobs = app.state.scan_runner.jobs
    pending_downloads.replace_all(
        [
            pending_downloads.PendingPurchase(
                78, "Artist", "Album", "https://artist.bandcamp.com/album/a", "flac"
            )
        ]
    )

    async def run():
        jobs.attach_loop()
        held = HeldSQL(monkeypatch)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
            headers={"HX-Request": "true"},
        ) as browser:
            deciding = asyncio.create_task(browser.post("/pending/78/download"))
            try:
                await held.reached()
                assert pending_downloads.is_approved(78)
                assert await asyncio.wait_for(jobs.io.run(lambda: "free"), 1) == "free"
                deciding.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await deciding
                closing = asyncio.create_task(jobs.close())
                await checkpoint()
                assert not closing.done(), "shutdown abandoned the purchase decision's outcome"
                held.release.set()
                await asyncio.wait_for(closing, 5)
            finally:
                held.release.set()
                await asyncio.gather(deciding, return_exceptions=True)
                await jobs.close()
        events = activity_store.recent(20)
        assert any("Will download Artist — Album" in event.message for event in events)

    asyncio.run(run())


def test_settings_saves_keep_the_latest_live_config_while_a_previous_save_is_held(cfg, monkeypatch):
    app = main.create_app(cfg)
    jobs = app.state.scan_runner.jobs

    async def run():
        jobs.attach_loop()
        waiting = asyncio.Event()

        class ObservedLock(asyncio.Lock):
            async def acquire(self):
                if self.locked():
                    waiting.set()
                return await super().acquire()

        app.state.settings_lock = ObservedLock()
        held = HeldIO(config.write_settings)
        monkeypatch.setattr(config, "write_settings", held)
        key = "0123456789abcdef0123456789abcdef"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
            headers={"HX-Request": "true"},
        ) as browser:
            first = asyncio.create_task(
                _post_settings(browser, fanart_tv="1", fanart_tv_personal_key=key)
            )
            second = waiting_task = None
            try:
                await held.reached()
                # A form opened before the fanart.tv setting existed must keep
                # the current key, including one being saved by another tab.
                second = asyncio.create_task(_post_settings(browser, max_downloads_per_sync="8"))
                waiting_task = asyncio.create_task(waiting.wait())
                done, _ = await asyncio.wait(
                    {second, waiting_task}, timeout=5, return_when=asyncio.FIRST_COMPLETED
                )
                assert waiting_task in done, "a second save bypassed config serialization"
                held.release.set()
                responses = await asyncio.wait_for(asyncio.gather(first, second), 5)
                assert all(response.status_code == 200 for response in responses)
            finally:
                held.release.set()
                if waiting_task is not None:
                    waiting_task.cancel()
                await asyncio.gather(
                    *(task for task in (first, second, waiting_task) if task is not None),
                    return_exceptions=True,
                )
                await jobs.close()
        assert app.state.cfg.artists.fanart_tv_personal_key == key
        assert app.state.cfg.bandcamp.max_downloads_per_sync == 8
        persisted = (cfg.paths.config_dir / "harmonist.toml").read_text()
        assert key in persisted
        assert "max_downloads_per_sync = 8" in persisted

    asyncio.run(run())


def test_settings_file_reads_wait_for_bounded_capacity_while_health_stays_available(
    cfg, monkeypatch
):
    app = main.create_app(cfg)
    jobs = background.Jobs(workers=1)
    app.state.scan_runner.jobs = jobs

    async def run():
        jobs.attach_loop()
        waiting = asyncio.Event()

        class ObservedCapacity(asyncio.Semaphore):
            async def acquire(self):
                if self.locked():
                    waiting.set()
                return await super().acquire()

        jobs.io._slots = ObservedCapacity(1)
        held = HeldIO(sidecar.count_all)
        reads = []

        def count(root):
            reads.append(root)
            return held(root) if len(reads) == 1 else 0

        monkeypatch.setattr(sidecar, "count_all", count)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as browser:
            first = asyncio.create_task(browser.get("/settings"))
            second = waiting_task = None
            try:
                await held.reached()
                second = asyncio.create_task(browser.get("/settings"))
                waiting_task = asyncio.create_task(waiting.wait())
                done, _ = await asyncio.wait(
                    {second, waiting_task}, timeout=5, return_when=asyncio.FIRST_COMPLETED
                )
                assert waiting_task in done, "the next settings page bypassed bounded file capacity"
                assert len(reads) == 1
                assert (await asyncio.wait_for(browser.get("/healthz"), 5)).status_code == 200
                held.release.set()
                responses = await asyncio.wait_for(asyncio.gather(first, second), 5)
                assert all(response.status_code == 200 for response in responses)
                assert len(reads) == 2
            finally:
                held.release.set()
                if waiting_task is not None:
                    waiting_task.cancel()
                await asyncio.gather(
                    *(task for task in (first, second, waiting_task) if task is not None),
                    return_exceptions=True,
                )
                await jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize("view", ["origin", "origin-write", "album"])
def test_album_views_refresh_awaits_evidence_without_a_file_worker(cfg, monkeypatch, view):
    write = view == "origin-write"
    folder = _make_album(cfg, "Origin")
    app = main.create_app(cfg)
    runner = app.state.scan_runner
    jobs = runner.jobs
    runner.set_on_first_complete(lambda: None)
    runner.set_on_rebuilt(lambda albums: None)

    async def run():
        jobs.attach_loop()
        runner.attach_loop()
        await asyncio.wait_for(runner._task, 5)
        album = next(album for album in runner.albums() if album.path == folder)
        entered, release = asyncio.Event(), asyncio.Event()
        refresh = runner.refresh_album_async

        async def held(*args, **kwargs):
            entered.set()
            await asyncio.wait_for(release.wait(), 5)
            return await refresh(*args, **kwargs)

        monkeypatch.setattr(runner, "refresh_album_async", held)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
            headers={"HX-Request": "true"},
        ) as browser:
            path = f"/album/{album.id}" if view == "album" else f"/library/{album.id}/origin"
            request = asyncio.create_task(
                browser.post(path, data={"origin": "CD"}) if write else browser.get(path)
            )
            waiting = asyncio.create_task(entered.wait())
            try:
                done, _ = await asyncio.wait(
                    {request, waiting}, timeout=5, return_when=asyncio.FIRST_COMPLETED
                )
                assert waiting in done, "the album request bypassed awaited refresh evidence"
                assert not request.done()
                if write:
                    assert sidecar.read(folder) is None, "the write overtook its refresh evidence"
                assert await asyncio.wait_for(jobs.io.run(lambda: "free"), 1) == "free"
                release.set()
                response = await asyncio.wait_for(request, 5)
                assert response.status_code == 200
                if write:
                    assert sidecar.read(folder).origin_override == "CD"
                    current = next(a for a in runner.albums() if a.path == folder)
                    assert current.sidecar.origin_override == "CD"
                elif view == "origin":
                    assert 'name="origin"' in response.text
                else:
                    assert "Origin" in response.text
            finally:
                release.set()
                waiting.cancel()
                await asyncio.gather(request, waiting, return_exceptions=True)
                await runner.close()
                await jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize("answer", ["cached", "fresh", "failed"])
def test_comparison_cache_and_assessment_waits_leave_file_capacity_free(cfg, monkeypatch, answer):
    payload = _release()
    album = _tagged(cfg.paths.music_dir, payload)
    assert album.sidecar is not None
    sidecar.write(album.path, replace(album.sidecar, origin_override=provenance.Origin.CD))
    app = main.create_app(cfg)
    activity_store.store_release(
        payload["id"], "+".join(sorted(mb_lookup.RELEASE_INCLUDES)), payload
    )
    jobs = background.Jobs(workers=1)
    runner = app.state.scan_runner
    runner.jobs = jobs
    runner.set_on_first_complete(lambda: None)
    runner.set_on_rebuilt(lambda albums: None)

    async def fetch(mbid):
        if answer == "failed":
            raise mb_lookup.MBError("network is down")
        return payload

    monkeypatch.setattr(mb_lookup, "fetch_release_async", fetch)
    # Enter the same owner scopes as lifespan-backed requests, with the
    # provider itself stubbed above so the regression remains offline.
    app.state.musicbrainz = None

    async def run():
        jobs.attach_loop()
        runner.attach_loop()
        await asyncio.wait_for(runner._task, 5)
        entered, release = asyncio.Event(), asyncio.Event()
        cached_release = jobs.store.cached_release
        reads = 0

        async def held(*args, **kwargs):
            nonlocal reads
            reads += 1
            # The route's first read discovers its cached baseline; the next
            # belongs to the render/assessment (or the explicit fetch first).
            if reads > (2 if answer != "cached" else 1):
                entered.set()
                await asyncio.wait_for(release.wait(), 5)
            return await cached_release(*args, **kwargs)

        monkeypatch.setattr(jobs.store, "cached_release", held)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
            headers={"HX-Request": "true"},
        ) as browser:
            query = "" if answer == "cached" else "?reread=1"
            request = asyncio.create_task(browser.get(f"/library/{album.id}/compare{query}"))
            waiting = asyncio.create_task(entered.wait())
            try:
                done, _ = await asyncio.wait(
                    {request, waiting}, timeout=5, return_when=asyncio.FIRST_COMPLETED
                )
                assert waiting in done, "comparison skipped its stored evidence"
                assert not request.done()
                assert await asyncio.wait_for(jobs.io.run(lambda: "free"), 1) == "free"
                release.set()
                response = await asyncio.wait_for(request, 5)
                assert response.status_code == 200
                assert 'class="tag-fields' in response.text
                if answer == "failed":
                    assert "Couldn't read MusicBrainz again" in response.text
            finally:
                release.set()
                waiting.cancel()
                await asyncio.gather(request, waiting, return_exceptions=True)
                await runner.close()
                await jobs.close()

    asyncio.run(run())
