"""Publication must let the loop read and update the previous complete snapshot."""

import asyncio
import threading
from dataclasses import replace

import pytest

from harmonist import (
    activity_store,
    artists,
    library_index,
    library_titles,
    live_counts,
    scanner,
    sidecar,
)
from harmonist.transforms import TaggingChoices
from harmonist.web.scan_runner import ScanRunner
from test.test_gardener import _release, _tagged
from test.test_scan_runner import _album, _await_scan

URL = "https://example.bandcamp.com/album/one"


@pytest.mark.parametrize("targeted", [False, True])
def test_publication_leaves_the_loop_and_previous_reading_available(
    tmp_path, monkeypatch, targeted
):
    activity_store.init(tmp_path / "activity.db")
    root = tmp_path / "music"
    first = _tagged(root, _release())
    assert first.sidecar is not None
    sidecar.write(first.path, replace(first.sidecar, store_url=URL))
    second = _tagged(root, _release(mbid="other"), name="Other")
    runner = ScanRunner(root)
    title_changes = []
    library_titles.configure(lambda before, after: title_changes.append(after))
    entered, resume = threading.Event(), threading.Event()
    phases = []

    async def run():
        runner.jobs.attach_loop()
        runner.attach_loop()
        loop_thread = threading.get_ident()

        def watch(module, name):
            original = getattr(module, name)

            def checked(*args, **kwargs):
                if module is artists and len(args[0]) == 1:  # per-directory progress
                    return original(*args, **kwargs)
                on_loop = threading.get_ident() == loop_thread
                locked = runner._snapshot_lock.locked()
                phases.append((module.__name__, on_loop, locked))
                result = original(*args, **kwargs)
                if module is library_titles and not entered.is_set():
                    entered.set()
                    if not (on_loop or locked):
                        assert resume.wait(5)
                return result

            monkeypatch.setattr(module, name, checked)

        try:
            await _await_scan(runner)
            title_changes.clear()
            before = next(a for a in runner.albums() if a.path == second.path)
            seq = runner.seq
            watch(scanner, "merge_by_identity")
            watch(artists, "library_ids")
            watch(library_index, "album_slug")
            watch(live_counts, "prepare")
            watch(library_titles, "prepare")
            pending: asyncio.Task[bool] | asyncio.Task[None]
            if targeted:
                pending = asyncio.create_task(runner.refresh_album_async([first.path], notify=True))
            else:
                runner._kick()
                assert runner._task is not None
                pending = runner._task
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                assert all(not loop and not locked for _, loop, locked in phases), phases
                assert runner.current(before) is before
                assert library_index.purchase_matches(URL).exact.album_dir == first.path
                accepted = runner.publish_assessment(
                    before, replace(before, update_available=True), valid=lambda: True
                )
                assert accepted is not None
                library_titles.observe({"id": "other", "release-group": {"id": "new-group"}})
            finally:
                resume.set()
                await asyncio.wait_for(pending, 5)
            assert runner.status()["last_error"] is None
            assert all(not loop and not locked for _, loop, locked in phases), phases
            assert sorted(name for name, _, _ in phases) == [
                module.__name__
                for module in (artists, library_index, library_titles, live_counts, scanner)
            ]
            assert runner.current(before) is accepted
            assert runner.seq == seq + 1
            members = library_titles.choices(TaggingChoices()).library_releases
            assert ("other", "new-group") in members
            assert title_changes == [members]  # no stale callback undoing the observation
        finally:
            await runner.close()
            await runner.jobs.close()

    asyncio.run(run())


def test_targeted_refresh_overtakes_full_scan_during_merge(tmp_path, monkeypatch):
    activity_store.init(tmp_path / "activity.db")
    root = tmp_path / "music"
    album = _tagged(root, _release())
    runner = ScanRunner(root)
    entered, resume = threading.Event(), threading.Event()
    merge = scanner.merge_by_identity
    phases = []

    async def run():
        runner.jobs.attach_loop()
        runner.attach_loop()
        loop_thread = threading.get_ident()

        def held(entries):
            result = merge(entries)
            if not entered.is_set():
                phases.append(
                    (threading.get_ident() == loop_thread, runner._snapshot_lock.locked())
                )
                entered.set()
                if phases == [(False, False)]:
                    assert resume.wait(5)
            return result

        try:
            await _await_scan(runner)
            seq = runner.seq
            monkeypatch.setattr(scanner, "merge_by_identity", held)
            runner._kick()
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                assert phases == [(False, False)]
                assert album.sidecar is not None
                sidecar.write(album.path, replace(album.sidecar, store_url=URL))
                assert await runner.jobs.io.run(
                    lambda: runner.refresh_album([album.path], notify=True)
                )
                newer = runner.albums()[0]
                assert newer.sidecar.store_url == URL
            finally:
                resume.set()
                await _await_scan(runner)
            assert runner.status()["last_error"] is None
            assert runner.albums()[0] is newer
            assert runner.seq == seq + 1
            assert library_index.purchase_matches(URL).exact.sidecar == newer.sidecar
            assert live_counts.to_status()[newer.state.name.lower()] == 1
        finally:
            await runner.close()
            await runner.jobs.close()

    asyncio.run(run())


def test_reset_during_first_merge_keeps_the_library_empty_until_the_next_walk(
    tmp_path, monkeypatch
):
    _album(tmp_path, "New")
    runner = ScanRunner(tmp_path)
    entered, resume = threading.Event(), threading.Event()
    merge = scanner.merge_by_identity
    seen = []

    def held(entries):
        seen.append(runner.albums())
        if len(seen) == 1:
            entered.set()
            assert resume.wait(5)
        return merge(entries)

    async def run():
        monkeypatch.setattr(scanner, "merge_by_identity", held)
        runner.attach_loop()
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            runner._reset_and_kick()
            resume.set()
            await _await_scan(runner)
            assert seen == [[], []]
            assert len(runner.albums()) == 1
        finally:
            resume.set()
            await runner.close()
            await runner.jobs.close()

    asyncio.run(run())
