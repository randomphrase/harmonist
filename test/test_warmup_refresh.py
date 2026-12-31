"""The Library follows /status without redrawing for each startup observation."""

import asyncio
from dataclasses import replace

import pytest

from harmonist import activity_store, artwork_updates, formats, gardener, progress
from harmonist.web.main import _start_flag_warm_up
from harmonist.web.scan_runner import ScanRunner
from test.async_sweep import run_pass
from test.test_artwork import png_bytes
from test.test_gardener import _release, _store, _tagged
from test.test_startup_artwork import _initial_scan, _warm


@pytest.mark.parametrize("source", ["tags", "embedded"])
def test_startup_publishes_each_album_but_batches_the_redraws(tmp_path, monkeypatch, source):
    activity_store.init(tmp_path / "activity.db")
    music = tmp_path / "music"
    for index in range(5):
        mbid = f"release-{index}"
        album = _tagged(music, _release(mbid=mbid), name=mbid)
        if source == "tags":
            _store(_release("Changed", mbid=mbid))
        else:
            formats.write_cover(next(album.path.glob("*.m4a")), png_bytes(62, 62))

    runner = ScanRunner(music)
    gardener.configure(None, owner=runner)
    elapsed = 0
    monkeypatch.setattr(progress, "monotonic", lambda: elapsed)
    advance = progress.Job.advance
    snapshots = []

    def record(job, n=1):
        nonlocal elapsed
        advance(job, n)
        if job.label != "Checking for tag updates":
            return
        found = sum(
            a.update_available if source == "tags" else a.artwork_local.complete
            for a in runner.albums()
        )
        snapshots.append((job.done, found, runner.status()["seq"]))
        elapsed += 15

    monkeypatch.setattr(progress.Job, "advance", record)
    before = activity_store.recent()

    async def run():
        async with _initial_scan(runner):
            initial = runner.seq
            await _warm(runner)
            assert [(done, found) for done, found, _ in snapshots] == [(i, i) for i in range(1, 6)]
            assert [seq - initial for _, _, seq in snapshots] == [0, 0, 1, 1, 2]
            assert runner.seq == initial + 2  # nothing pending at completion
            await _warm(runner)
            assert runner.seq == initial + 2  # identical findings need no refresh
            assert activity_store.recent() == before  # restored flags aren't news

    asyncio.run(run())


@pytest.mark.parametrize("fail", [False, True])
def test_last_refresh_survives_early_exit_and_does_not_delay_a_concurrent_edit(
    tmp_path, monkeypatch, fail
):
    activity_store.init(tmp_path / "activity.db")
    music = tmp_path / "music"
    for name in ("one", "two"):
        _tagged(music, _release(mbid=name), name=name)
        _store(_release("Changed", mbid=name))
    runner = ScanRunner(music)
    runner.refresh_now()
    gardener.configure(None, owner=runner)
    entered, resume = asyncio.Event(), asyncio.Event()
    refresh = gardener._refresh_cached_album

    async def pause(*args):
        result = await refresh(*args)
        if not entered.is_set():
            entered.set()
            await asyncio.wait_for(resume.wait(), 5)
        if fail:
            raise RuntimeError("interrupted after publication")
        return result

    monkeypatch.setattr(gardener, "_refresh_cached_album", pause)

    async def run():
        runner.jobs.attach_loop()
        try:
            initial = runner.seq
            _start_flag_warm_up(runner)
            await asyncio.wait_for(entered.wait(), 5)
            first = runner.albums()[0]
            assert first.update_available
            assert runner.seq == initial
            # An independent judgement from an album page can land in the gap.
            assert runner.publish_observations(first, replace(first, update_note="New reading"))
            assert runner.seq == initial + 1
            resume.set()
            await asyncio.wait_for(runner.jobs.wait_idle(), 5)
            assert runner.seq == initial + 2
            assert runner.albums()[0].update_note == "New reading"
            assert runner.albums()[1].update_available is not fail
        finally:
            resume.set()
            await runner.jobs.close()

    asyncio.run(run())


def test_archive_warm_up_batches_revisions_but_an_individual_check_still_notifies(
    tmp_path, monkeypatch
):
    activity_store.init(tmp_path / "activity.db")
    albums = [
        _tagged(tmp_path / "music", _release(mbid=name), name=name)
        for name in ("one", "two", "three")
    ]
    image = formats.EmbeddedArt.of(png_bytes(60, 60), "image/png")
    seen = []

    def read(mbid, reads):
        seen.append(artwork_updates.revision())
        return artwork_updates.Observation(None, image), ()

    monkeypatch.setattr(artwork_updates, "_read_observation", read)
    initial = artwork_updates.revision()
    run_pass(artwork_updates.warm_async, albums)
    assert seen == [initial] * 3
    assert artwork_updates.revision() == initial + 1
    run_pass(artwork_updates.warm_async, albums)
    assert artwork_updates.revision() == initial + 1
    run_pass(artwork_updates.observe_async, "another")
    assert artwork_updates.revision() == initial + 2
