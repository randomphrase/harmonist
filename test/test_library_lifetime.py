"""An application startup or demo reset replaces the library seen by workers."""

import asyncio
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from threading import Event

import pytest
from fastapi.testclient import TestClient

from harmonist import (
    activity_store,
    album_writes,
    artwork_updates,
    artwork_watch,
    auto_apply,
    background,
    caa_cache,
    cover_art,
    demo,
    gardener,
    library_index,
    library_titles,
    live_counts,
    mb_cache,
    mb_lookup,
)
from harmonist.config import PathsConfig
from harmonist.formats.owned import Significance
from harmonist.models import BandcampInfo
from harmonist.transforms import TaggingChoices
from harmonist.web.main import create_app
from test import test_demo, test_web
from test.test_gardener import _inc, _release, _tagged

cfg = test_web.cfg
demo_client = test_demo.demo_client
RELEASE = "demo-rel-rural-juror"


def _member():
    return dict(library_titles.choices(TaggingChoices()).library_releases)[RELEASE]


def _changed_group():
    return {**demo.MB_RELEASES[RELEASE], "release-group": {"id": "old-library"}}


async def _refuse(app, album):
    jobs = app.state.scan_runner.jobs
    stale = replace(album, sidecar=replace(album.sidecar, notes="superseded"))
    with background.using(jobs), album_writes.using(jobs.writes):
        assert auto_apply.due([stale], {}, Significance.IDENTITY) == [stale]
        cfg = app.state.cfg.model_copy(deep=True)
        cfg.gardener.apply_up_to = Significance.IDENTITY
        result = await auto_apply.apply_due(
            [stale], cfg, app.state.tagger, {}, io=jobs.io, write_io=jobs.write_io
        )
        assert result.held == 1
        assert not await auto_apply._apply_artwork_async(stale, cfg, jobs)
        assert not auto_apply.due([album], {}, Significance.IDENTITY)
        assert await jobs.io.run(lambda: auto_apply.is_held(album))
        assert await jobs.io.run(lambda: auto_apply.is_artwork_held(album))


def _update(album):
    return replace(album, update_available=True, update_significance="identity", mb_version="same")


def test_sequential_lifespans_do_not_share_refusals_or_initial_counts(cfg, tmp_path):
    async def scanned(runner):
        await asyncio.wait_for(asyncio.shield(runner._task), 5)
        return _update(runner.albums()[0])

    for index in range(2):
        root = tmp_path / str(index)
        cfg.paths = PathsConfig(config_dir=root / "cfg", music_dir=root / "music")
        cfg.paths.config_dir.mkdir(parents=True)
        album = _tagged(cfg.paths.music_dir, _release())
        app = create_app(cfg.model_copy(deep=True))
        runner = app.state.scan_runner
        runner.set_on_first_complete(lambda: None)
        if index:
            assert not live_counts.to_status()["library"]
            assert library_index.item_ids() == set()
            assert not gardener.status([], times={}).backing_off
            assert not gardener._unanswered
            assert gardener.status([], times={}).next_pass is None
        with TestClient(app, headers={"HX-Request": "true"}) as client:
            current = client.portal.call(scanned, runner)
            assert current.id == album.id
            assert live_counts.to_status()["library"] == 1
            if index:
                assert auto_apply.due([current], {}, Significance.IDENTITY) == [current]
                assert not auto_apply.is_artwork_held(current)
                assert gardener.status([current], times={}).due == 1
            else:
                client.portal.call(_refuse, app, current)
                gardener._asked[current.id] = datetime.now(UTC)
                gardener._unanswered["artist"] = datetime.now(UTC)
                gardener._consecutive_failures = gardener._GIVE_UP_AFTER
                status = gardener.status([current], times={})
                assert status.due == 0 and status.backing_off
                library_index.upsert(
                    current.path, replace(current.sidecar, bandcamp=BandcampInfo(item_id=42))
                )
                assert library_index.item_ids() == {42}


def test_reset_releases_holds_and_forgets_cache_evidence_but_keeps_settings(demo_client):
    app = demo_client.app
    runner = app.state.scan_runner
    runner.set_on_rebuilt(lambda _: None)
    runner.refresh_now()
    album = _update(next(a for a in runner.albums() if a.id == RELEASE))
    demo_client.portal.call(_refuse, app, album)
    activity_store.store_release(RELEASE, _inc(), _changed_group())
    assert mb_cache.stored_release(RELEASE)
    assert _member() == "old-library"
    answer = demo.check_front(RELEASE, keep_if_wider_than=-1)
    activity_store.store_cover_art(RELEASE, answer)
    activity_store.store_release(
        RELEASE,
        caa_cache._listing_key("release"),
        caa_cache._as_listing(demo.fetch_listing("release", RELEASE)),
    )
    demo_client.portal.call(artwork_updates.observe_async, RELEASE, runner.jobs)
    assert artwork_updates._observed[RELEASE].image is not None
    assert artwork_watch._observed[RELEASE]
    old_generation = activity_store.generation()
    next_pass = datetime.now(UTC)
    gardener.note_next_pass(next_pass)
    gardener._asked[RELEASE] = next_pass
    artwork_updates._attempted[RELEASE] = next_pass

    assert demo_client.post("/demo/reset").status_code == 200
    assert activity_store.generation() != old_generation
    runner.refresh_now()
    fresh = _update(next(a for a in runner.albums() if a.id == RELEASE))
    assert auto_apply.due([fresh], {}, Significance.IDENTITY) == [fresh]
    assert not auto_apply.is_artwork_held(fresh)
    assert mb_cache.stored_release(RELEASE) is None
    assert _member() == fresh.tagged_release_group[1]
    assert cover_art.cached_front(RELEASE) is None
    demo_client.portal.call(artwork_updates.warm_async, [fresh], runner.jobs)
    assert artwork_updates._observed[RELEASE].image is None
    assert not artwork_watch._observed[RELEASE]
    status = gardener.status([fresh], times={})
    assert status.due == 1 and status.next_pass == next_pass
    assert RELEASE not in artwork_updates._attempted
    assert gardener._owner is runner
    assert artwork_updates._routing() is app.state.cfg.gardener


@pytest.mark.parametrize("read", ["stored", "batch", "fresh", "worker"])
def test_cache_read_crossing_reset_cannot_override_new_tags(demo_client, monkeypatch, read):
    runner = demo_client.app.state.scan_runner
    runner.set_on_rebuilt(lambda _: None)
    jobs = runner.jobs
    runner.refresh_now()
    original = _member()
    activity_store.store_release(RELEASE, _inc(), _changed_group())
    entered, resume = Event(), asyncio.Event()
    method = "cached_releases" if read == "batch" else "cached_release"
    cached = getattr(jobs.store, method)

    async def delayed(*args):
        value = await cached(*args)
        assert value
        entered.set()
        await asyncio.wait_for(resume.wait(), 10)
        return value

    async def observe():
        with background.using(jobs):
            if read == "stored":
                return await mb_cache.stored_release_async(RELEASE, jobs.store)
            if read == "batch":
                return (await mb_cache.stored_releases_async([RELEASE], jobs.store))[
                    RELEASE
                ].payload
            if read == "fresh":
                return await mb_cache.fetch_release_async(RELEASE, jobs.store)
            return await jobs.io.run(lambda: mb_cache.stored_release(RELEASE))

    monkeypatch.setattr(jobs.store, method, delayed)
    pending = demo_client.portal.start_task_soon(observe)
    try:
        assert entered.wait(5)
        assert demo_client.post("/demo/reset").status_code == 200
        runner.refresh_now()
    finally:
        demo_client.portal.call(resume.set)
    assert pending.result(5) == _changed_group()
    assert _member() == original


def test_forced_sync_refresh_cannot_seed_the_new_library(demo_client, monkeypatch):
    runner = demo_client.app.state.scan_runner
    runner.set_on_rebuilt(lambda _: None)
    runner.refresh_now()
    original = _member()
    entered, resume = Event(), Event()

    def fetch(mbid):
        assert mbid == RELEASE
        entered.set()
        assert resume.wait(10)
        return _changed_group()

    monkeypatch.setattr(mb_lookup, "fetch_release", fetch)
    pending = demo_client.portal.start_task_soon(
        runner.jobs.io.run, lambda: mb_cache.fetch_release(RELEASE, max_age=mb_cache.FRESH)
    )
    try:
        assert entered.wait(5)
        assert demo_client.post("/demo/reset").status_code == 200
        runner.refresh_now()
    finally:
        resume.set()
    assert pending.result(5) == _changed_group()
    assert _member() == original
    assert activity_store.cached_release(RELEASE, _inc()) is None


def test_reset_drops_snapshot_before_passes_can_resume(demo_client, monkeypatch):
    runner = demo_client.app.state.scan_runner
    runner.set_on_first_complete(lambda: None)
    runner.set_on_rebuilt(lambda _: None)
    pause = runner.jobs.pause_passes
    snapshots = []

    @contextmanager
    def watched():
        with pause() as ready:
            yield ready
        snapshots.append(runner.albums())

    async def start():
        runner.attach_loop()
        await asyncio.wait_for(asyncio.shield(runner._task), 5)

    monkeypatch.setattr(runner.jobs, "pause_passes", watched)
    try:
        demo_client.portal.call(start)
        assert runner.albums()
        assert demo_client.post("/demo/reset").status_code == 200
        assert snapshots == [[]]
    finally:
        demo_client.portal.call(runner.close)


@pytest.mark.parametrize("fail", [False, True])
def test_reset_excludes_new_passes_and_reopens_admission(demo_client, monkeypatch, fail):
    jobs = demo_client.app.state.scan_runner.jobs
    original = demo.reset
    attempts = []

    async def pass_body():
        pass

    def during(*args, **kwargs):
        attempts.append(jobs.start_async("artwork-check", pass_body))
        if fail:
            raise RuntimeError("reset refused")
        return original(*args, **kwargs)

    monkeypatch.setattr(demo, "reset", during)
    assert demo_client.post("/demo/reset").status_code == (400 if fail else 200)
    assert attempts == [False]
    assert jobs.start_async("artwork-check", pass_body)
    demo_client.portal.call(jobs.wait_idle)


def test_artwork_answer_queued_before_reset_stays_out_of_fresh_database(demo_client, monkeypatch):
    jobs = demo_client.app.state.scan_runner.jobs
    entered, resume = Event(), asyncio.Event()
    store = jobs.store.store_cover_art

    async def delayed(*args, **kwargs):
        entered.set()
        await asyncio.wait_for(resume.wait(), 10)
        await store(*args, **kwargs)

    async def fetch():
        archive = demo.DemoArchive(jobs)
        try:
            return await archive.front(RELEASE)
        finally:
            await archive.close()

    monkeypatch.setattr(jobs.store, "store_cover_art", delayed)
    pending = demo_client.portal.start_task_soon(fetch)
    try:
        assert entered.wait(5)
        assert demo_client.post("/demo/reset").status_code == 200
    finally:
        demo_client.portal.call(resume.set)
    assert pending.result(5).has_art
    assert demo_client.portal.call(jobs.store.cached_cover_art, RELEASE) is None
    assert demo_client.portal.call(fetch).has_art
    assert demo_client.portal.call(jobs.store.cached_cover_art, RELEASE) is not None


def test_old_worker_cannot_repopulate_artwork_watch_after_reset(demo_client, monkeypatch):
    entered, resume = Event(), Event()
    read = artwork_watch.read_observation
    activity_store.store_release(
        RELEASE,
        caa_cache._listing_key("release"),
        caa_cache._as_listing(demo.fetch_listing("release", RELEASE)),
    )

    def delayed(mbid):
        result = read(mbid)
        assert result
        entered.set()
        assert resume.wait(10)
        return result

    monkeypatch.setattr(artwork_watch, "read_observation", delayed)
    jobs = demo_client.app.state.scan_runner.jobs
    pending = demo_client.portal.start_task_soon(
        jobs.io.run, lambda: artwork_watch.observe(RELEASE)
    )
    try:
        assert entered.wait(5)
        assert demo_client.post("/demo/reset").status_code == 200
    finally:
        resume.set()
    assert not pending.result(5)
    assert RELEASE not in artwork_watch._observed
