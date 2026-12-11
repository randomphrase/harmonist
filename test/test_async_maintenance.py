"""Maintenance requests retain accepted changes through cancellation and shutdown."""

import asyncio
from dataclasses import replace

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
