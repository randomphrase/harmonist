"""A batch of artist NFOs (#1389): two background passes writing them at once,
a scan running meanwhile, and how often an open page is told to redraw.

What the Inbox says of one before the list has caught up with it is tested
with the pass that writes it: test_nfo_routing.py and test_artist_fill_new.py."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

from harmonist import artist_nfo, artist_updates, auto_apply, gardener, progress, tagger
from harmonist.background import Jobs
from harmonist.config import Config, PathsConfig
from harmonist.web.scan_runner import ScanRunner
from test.async_sweep import run_pass
from test.test_nfo_inventory import write_nfo

CAROL = "77777777-7777-4777-8777-777777777777"
DAVE = "88888888-8888-4888-8888-888888888888"
ERIN = "99999999-9999-4999-8999-999999999999"


@pytest.fixture
def runner(tmp_path, monkeypatch) -> ScanRunner:
    """One that has scanned the library, and is asked rather than bypassed."""
    found = ScanRunner(tmp_path / "music")
    found.music_dir.mkdir()
    found.refresh_now()
    monkeypatch.setattr(found, "is_engaged", lambda: True)
    return found


def names(runner: ScanRunner) -> list[str]:
    return sorted(profile.name for profile in runner.nfo_inventory().profiles)


# --- The list of them ----------------------------------------------------------


def once_read(monkeypatch, act: Callable[[], object]) -> None:
    """Do `act` when the NFOs have next been read, and before what was read is
    published: where another thread's work lands when it overtakes this one's."""
    finish = artist_nfo.Discovery.finish
    waiting = [act]

    def read(self, albums=()):
        found = finish(self, albums)
        if waiting:
            waiting.pop()()
        return found

    monkeypatch.setattr(artist_nfo.Discovery, "finish", read)


def test_two_files_written_at_once_are_both_listed(runner, monkeypatch):
    """Creating NFOs and filling them in are passes of their own."""
    created = write_nfo(runner.music_dir, "Carol", CAROL, "Carol")
    filled_in = write_nfo(runner.music_dir, "Dave", DAVE, "Dave")
    once_read(monkeypatch, lambda: runner.refresh_nfo(filled_in))
    runner.refresh_nfo(created)
    assert names(runner) == ["Carol", "Dave"]


def test_a_scan_lists_what_it_found_and_what_was_written_while_it_walked(runner, monkeypatch):
    """In a batch, something always is. A file only the walk has seen would
    otherwise be in no list until a scan that nothing is written during."""
    changed = write_nfo(runner.music_dir, "Carol", CAROL, "Before")
    removed = write_nfo(runner.music_dir, "Gone", DAVE, "Gone")
    runner.refresh_now()
    write_nfo(runner.music_dir, "Erin", ERIN, "Only the walk saw this")

    def write():
        write_nfo(runner.music_dir, "Carol", CAROL, "After")
        removed.unlink()
        for path in (changed, removed, write_nfo(runner.music_dir, "New", None, "New")):
            runner.refresh_nfo(path)

    once_read(monkeypatch, write)
    runner.refresh_now()
    assert names(runner) == ["After", "New", "Only the walk saw this"]


def test_an_nfo_read_while_the_library_is_forgotten_waits_for_its_scan(runner, monkeypatch):
    """Forgetting it empties the lists, and a scan that will find the file has
    been asked for. A list of this file alone would say the rest had none."""
    write_nfo(runner.music_dir, "Dave", DAVE, "Dave")
    runner.refresh_now()
    path = write_nfo(runner.music_dir, "Carol", CAROL, "Carol")
    scan = Mock()
    monkeypatch.setattr(runner, "_kick", scan)
    once_read(monkeypatch, runner.reset_on_loop)
    runner.refresh_nfo(path)
    assert names(runner) == []
    scan.assert_called_once_with()


def test_an_nfo_read_as_a_scan_finds_a_folder_unreadable_keeps_that_said(runner, monkeypatch):
    """Which NFOs there are isn't known while a folder can't be read, so what
    says so must outlast the next file written."""
    path = write_nfo(runner.music_dir, "Carol", CAROL, "Carol")
    failure = artist_nfo.Failure("walk", runner.music_dir / "Shut", "Permission denied")

    def scanned():
        runner._nfos = replace(
            runner.nfo_inventory(), walk_errors=("Permission denied",), failures=(failure,)
        )

    once_read(monkeypatch, scanned)
    runner.refresh_nfo(path)
    assert names(runner) == ["Carol"]
    assert runner.nfo_inventory().walk_errors == ("Permission denied",)
    assert runner.nfo_inventory().failures == (failure,)


# --- Redrawing ------------------------------------------------------------------


type Write = Callable[[Path], Awaitable[bool]]


async def _create(paths: list[Path], write: Write, jobs: Jobs) -> None:
    todo = [auto_apply.ChosenNfo(p.parent.name, p.parent.name, str(p)) for p in paths]
    assert auto_apply.claim_artists(c.queue_key for c in todo)
    await auto_apply.create_claimed_nfos(todo, lambda chosen: write(Path(chosen.token)))


async def _fill_in(paths: list[Path], write: Write, jobs: Jobs) -> None:
    now = datetime.now(UTC)
    read_at = now + timedelta(seconds=1)
    todo = [gardener.NewNfo(p, p.parent.name, p.parent.name, now, read_at, True) for p in paths]
    await gardener.fill_new_nfos(todo, jobs=jobs, read=Mock(), write=lambda new: write(new.path))


async def _apply_selected(paths: list[Path], write: Write, jobs: Jobs) -> None:
    todo = [auto_apply.ChosenArtist(str(p), Mock(path=p), "") for p in paths]
    assert auto_apply.claim_artists(c.file_key for c in todo)
    await auto_apply.write_claimed_artists(todo, lambda chosen: write(chosen.profile.path))


async def _apply_due(paths: list[Path], write: Write, jobs: Jobs) -> None:
    root = paths[0].parent.parent
    await auto_apply.apply_due(
        [],
        Config(paths=PathsConfig(music_dir=root, config_dir=root)),
        Mock(spec=tagger.Tagger),
        {},
        io=jobs.io,
        write_io=jobs.write_io,
        artists=[artist_updates.Waiting(Mock(path=p), Mock(), "", False) for p in paths],
        write_artist=lambda card: write(card.profile.path),
    )


@pytest.mark.parametrize("each", [_create, _fill_in, _apply_selected, _apply_due])
def test_a_batch_lists_each_file_at_once_and_spaces_out_the_redraws(runner, monkeypatch, each):
    """The scan counter is what an open page redraws on."""
    elapsed = 0
    monkeypatch.setattr(progress, "monotonic", lambda: elapsed)
    start = runner.seq
    seen = []

    async def write(path: Path) -> bool:
        nonlocal elapsed
        seen.append((len(names(runner)), runner.seq - start))
        write_nfo(runner.music_dir, path.parent.name, None, path.parent.name)
        await asyncio.to_thread(runner.refresh_nfo, path)
        elapsed += 15
        return True

    async def batch(*, jobs: Jobs) -> None:
        await each([runner.music_dir / f"Artist {i}" / "artist.nfo" for i in range(5)], write, jobs)

    run_pass(batch)
    # What each found before it was written: all of the last ones, and another
    # redraw once thirty seconds have passed.
    assert seen == [(0, 0), (1, 0), (2, 1), (3, 1), (4, 2)]
    assert runner.seq == start + 3  # what the last one owed, at the end
    # A write that no batch is making is shown at once, as ever.
    runner.refresh_nfo(write_nfo(runner.music_dir, "Alone", None, "Alone"))
    assert runner.seq == start + 4


def test_a_redraw_asked_for_once_its_batch_has_ended_isnt_held_back():
    """A write outlives the pass that asked for it where that's cancelled, and
    there's then nothing left to send its redraw."""
    told = Mock()

    async def run() -> bool:
        ended = asyncio.Event()

        async def late() -> bool:
            await ended.wait()
            return progress.defer_refresh(told)

        with progress.job("Creating artist NFOs", total=1, batch_refreshes=True):
            write = asyncio.create_task(late())
            assert progress.defer_refresh(told)
            told.assert_not_called()
        told.assert_called_once_with()
        ended.set()
        return await write

    assert asyncio.run(run()) is False


@pytest.mark.parametrize("batching", [True, False])
def test_the_status_says_whether_a_job_holds_its_redraws_back(batching):
    """So that a page doesn't redraw its Inbox by its count meanwhile."""
    with progress.job("Creating artist NFOs", total=1, batch_refreshes=batching):
        assert [job.get("batching", False) for job in progress.status()["jobs"]] == [batching]
