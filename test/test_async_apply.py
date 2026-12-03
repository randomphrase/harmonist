"""Loop-owned apply passes: admission, cancellation and complete outcomes (#1090)."""

import asyncio
import threading
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI

from harmonist import (
    activity_store,
    album_writes,
    auto_apply,
    formats,
    gardener,
    mb_lookup,
    progress,
)
from harmonist.async_workers import Workers
from harmonist.background import Jobs
from harmonist.tagger import PicardCompatibleTagger
from harmonist.web import main
from test.test_auto_apply import _catalogue_number, _cfg, _no_musicbrainz
from test.test_gardener import _release, _tagged


@pytest.fixture(autouse=True)
def clean():
    auto_apply.reset()
    progress.reset()
    yield
    auto_apply.reset()
    progress.reset()


def _albums(root):
    activity_store.init(root / "activity.db")
    albums = []
    for name in ("One", "Two"):
        release = _release(name, mbid=f"rel-{name}")
        album = _tagged(root, release, name=name)
        stored = {
            **release,
            "label-info-list": [{"label": {"name": "Warp"}, "catalog-number": "WARPCD-999"}],
        }
        activity_store.store_release(
            release["id"], "+".join(sorted(mb_lookup.RELEASE_INCLUDES)), stored
        )
        albums.append(gardener.refresh_flag(album, stored).album)
    return albums


async def _turn():
    """Observe callbacks already queued on the loop, including cancellation."""
    future = asyncio.get_running_loop().create_future()
    asyncio.get_running_loop().call_soon(future.set_result, None)
    await future


def test_busy_file_reads_cannot_hold_idle_album_write_capacity(tmp_path, monkeypatch):
    albums = _albums(tmp_path)[:1]
    _no_musicbrainz(monkeypatch)

    async def run():
        jobs = Jobs(workers=1)
        jobs.attach_loop()
        loop = asyncio.get_running_loop()
        read_started = asyncio.Event()
        interactive_started = [asyncio.Event(), asyncio.Event()]
        release_read, release_writes = threading.Event(), threading.Event()
        reads = []
        reserve = jobs.writes._reserve

        def held_read():
            loop.call_soon_threadsafe(read_started.set)
            assert release_read.wait(10)

        def reserved(*args, **kwargs):
            reservation = reserve(*args, **kwargs)
            if not reservation.interactive:
                # Path resolution has finished. Occupy the read pool before
                # this accepted album can request its execution worker.
                reads.append(asyncio.create_task(jobs.io.run(held_read)))
            return reservation

        def interactive(index):
            loop.call_soon_threadsafe(interactive_started[index].set)
            assert release_writes.wait(10)

        monkeypatch.setattr(jobs.writes, "_reserve", reserved)
        app = FastAPI()
        app.state.cfg = _cfg(tmp_path)
        app.state.tagger = PicardCompatibleTagger()
        app.state.sync_runner = app.state.reconcile_runner = SimpleNamespace(is_running=False)
        app.state.scan_runner = SimpleNamespace(
            jobs=jobs, has_completed=lambda: True, albums=lambda: albums
        )
        try:
            assert main._start_bulk_apply(app, {a.id: a.mb_version for a in albums}) is None
            await asyncio.wait_for(read_started.wait(), 5)
            for index in range(2):
                assert (
                    jobs.start_write([tmp_path / str(index)], partial(interactive, index)) is None
                )
            started = asyncio.gather(*(event.wait() for event in interactive_started))
            done, _ = await asyncio.wait([started], timeout=5)
            assert done, "a background write held idle capacity behind a general file read"
            assert _catalogue_number(albums[0]) == "WARPCD-999"
            assert not release_read.is_set()
        finally:
            release_read.set()
            release_writes.set()
            await asyncio.wait_for(jobs.close(), 5)
            await asyncio.gather(*reads)

    asyncio.run(run())


def test_interactive_admission_waits_without_occupying_write_workers(tmp_path, monkeypatch):
    async def run():
        jobs = Jobs()
        jobs.attach_loop()
        loop = asyncio.get_running_loop()
        entered, waiting = asyncio.Event(), asyncio.Event()
        release = threading.Event()
        jobs.writes._capacity = 1
        ready = album_writes.Reservation._ready
        second = tmp_path / "second"

        def checking(reservation):
            if second in reservation.paths:
                loop.call_soon_threadsafe(waiting.set)
            return ready(reservation)

        def held():
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(10)

        monkeypatch.setattr(album_writes.Reservation, "_ready", checking)
        probe = None
        try:
            assert jobs.start_write([tmp_path / "first"], held) is None
            await asyncio.wait_for(entered.wait(), 5)
            assert jobs.start_write([second], lambda: None) is None
            await asyncio.wait_for(waiting.wait(), 5)
            # One actual write uses one worker. A second accepted write waiting
            # on shared admission must not occupy the other execution worker.
            probe = asyncio.create_task(jobs.write_io.run(lambda: "available"))
            done, _ = await asyncio.wait([probe], timeout=5)
            assert done, "waiting for admission occupied an execution worker"
            assert probe.result() == "available"
        finally:
            release.set()
            if probe is not None:
                await asyncio.gather(probe, return_exceptions=True)
            await asyncio.wait_for(jobs.close(), 5)

    asyncio.run(run())


def test_async_admission_keeps_workers_free_and_honours_interactive_priority(tmp_path, monkeypatch):
    async def run():
        jobs = Jobs(workers=1)
        jobs.attach_loop()
        jobs.writes = album_writes.Owner(capacity=1, pending=3)
        loop = asyncio.get_running_loop()
        entered, waiting, retried = asyncio.Event(), asyncio.Event(), asyncio.Event()
        release = threading.Event()
        order = []
        acquire = album_writes.Reservation._acquire
        ready = album_writes.Reservation._ready

        async def acquiring(reservation):
            waiting.set()
            await acquire(reservation)

        def checking(reservation):
            if not reservation.interactive and jobs.writes._active == 0:
                loop.call_soon_threadsafe(retried.set)
            return ready(reservation)

        monkeypatch.setattr(album_writes.Reservation, "_acquire", acquiring)
        monkeypatch.setattr(album_writes.Reservation, "_ready", checking)

        def held():
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            order.append("first")

        task = None
        interactive = None
        submitted = False
        try:
            assert jobs.start_write([tmp_path / "first"], held) is None
            await asyncio.wait_for(entered.wait(), 5)
            folder = tmp_path / "background"
            folder.mkdir()
            alias = tmp_path / "alias"
            alias.symlink_to(folder, target_is_directory=True)
            reservation = await jobs.writes.reserve_async([folder], jobs.io)
            task = asyncio.create_task(
                reservation.run_async(lambda: order.append("background"), jobs.write_io)
            )
            await asyncio.wait_for(waiting.wait(), 5)
            with pytest.raises(album_writes.Busy, match="already being written"):
                await jobs.writes.reserve_async([alias], jobs.io)
            # Reserve before its worker gets CPU: background priority must not
            # depend on an interactive thread winning the scheduling race.
            interactive = jobs.writes.reserve([tmp_path / "interactive"])
            with pytest.raises(album_writes.Busy, match="queue is full"):
                await jobs.writes.reserve_async([tmp_path / "overflow"], jobs.io)
            # The only file worker must be usable while a write waits for capacity.
            assert await asyncio.wait_for(jobs.io.run(lambda: "free"), 5) == "free"
            release.set()
            await asyncio.wait_for(retried.wait(), 5)
            assert order == ["first"] and jobs.writes._active == 0
            assert jobs.start_async(
                "interactive",
                lambda: interactive.run_async(lambda: order.append("interactive"), jobs.write_io),
            )
            submitted = True
            jobs.stop()
            await asyncio.wait_for(task, 5)
            await asyncio.wait_for(jobs.close(), 5)
            assert order == ["first", "interactive", "background"]
            assert not jobs.writes.any_writing()
        finally:
            release.set()
            if interactive is not None and not submitted:
                interactive.release()
            if task is not None:
                await asyncio.wait_for(task, 5)
            await jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize("stop", [False, True])
def test_unaccepted_pass_releases_claim_when_cancelled_or_stopped(tmp_path, monkeypatch, stop):
    albums = _albums(tmp_path)
    _no_musicbrainz(monkeypatch)

    async def run():
        io = Workers(1, "test-apply")
        write_io = Workers(2, "test-apply-write")
        owner = album_writes.Owner()
        loop = asyncio.get_running_loop()
        resolving = asyncio.Event()
        release = threading.Event()
        resolve = Path.resolve

        def held(path, *args, **kwargs):
            if path == albums[0].path:
                loop.call_soon_threadsafe(resolving.set)
                assert release.wait(5)
            return resolve(path, *args, **kwargs)

        monkeypatch.setattr(Path, "resolve", held)
        chosen = {a.id: a.mb_version for a in albums}
        with album_writes.using(owner):
            todo = auto_apply.claim(albums, chosen)
            assert todo is not None
            task = asyncio.create_task(
                auto_apply.write_claimed(
                    todo,
                    chosen,
                    _cfg(tmp_path),
                    PicardCompatibleTagger(),
                    {},
                    io=io,
                    write_io=write_io,
                )
            )
        try:
            await asyncio.wait_for(resolving.wait(), 5)
            if stop:
                owner.stop()
                release.set()
                result = await asyncio.wait_for(task, 5)
                assert result.applied == 0
            else:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert io._running, "cancelling a path read freed its actual worker"
            assert not owner.any_writing()
            assert not owner.pass_lock.locked() and not owner.queue
            assert progress.status()["jobs"] == []
            assert all(_catalogue_number(a) is None for a in albums)
        finally:
            release.set()
            await write_io.close()
            await io.close()

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["mutation", "history", "publication"])
def test_cancelling_accepted_pass_keeps_claim_through_publication(tmp_path, monkeypatch, stage):
    albums = _albums(tmp_path)
    _no_musicbrainz(monkeypatch)

    async def run():
        jobs = Jobs(workers=1)
        jobs.attach_loop()
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()
        published = []

        def barrier():
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)

        def publish(paths):
            if stage == "publication":
                barrier()
            published.append((paths, activity_store.current_action()))

        jobs.writes.on_completed = publish
        target = (
            (formats, "write_tags")
            if stage == "mutation"
            else (activity_store, "record_tag_changes")
        )
        if stage != "publication":
            original = getattr(*target)

            def held(*args, **kwargs):
                barrier()
                return original(*args, **kwargs)

            monkeypatch.setattr(*target, held)

        chosen = {a.id: a.mb_version for a in albums}
        with album_writes.using(jobs.writes):
            todo = auto_apply.claim(albums, chosen)
            assert todo is not None
            task = asyncio.create_task(
                auto_apply.write_claimed(
                    todo,
                    chosen,
                    _cfg(tmp_path),
                    PicardCompatibleTagger(),
                    {},
                    io=jobs.io,
                    write_io=jobs.write_io,
                )
            )
        closing = None
        try:
            await asyncio.wait_for(entered.wait(), 5)
            task.cancel()
            await _turn()
            task.cancel()
            await _turn()
            assert not task.done()
            assert jobs.writes.pass_lock.locked()
            assert jobs.writes.writing(albums[0].folders)
            with album_writes.using(jobs.writes):
                assert not auto_apply.claim_artists(["another selection"])
            closing = asyncio.create_task(jobs.close())
            await _turn()
            assert not closing.done()
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 5)
            await asyncio.wait_for(closing if closing is not None else jobs.close(), 5)
        assert _catalogue_number(albums[0]) == "WARPCD-999"
        assert _catalogue_number(albums[1]) is None
        assert len(published) == 1
        action = published[0][1]
        assert action is not None
        audit = activity_store.audit_by_action([action])[action]
        assert sum(e.message.startswith("tag.album") for e in audit) == 1
        assert activity_store.tag_changes_for([e.id for e in audit])
        assert not jobs.writes.any_writing() and not jobs.writes.queue
        assert not jobs.writes.pass_lock.locked()
        assert progress.status()["jobs"] == []

    asyncio.run(run())


def test_bulk_submission_runs_with_busy_general_pool_and_separate_album_actions(
    tmp_path, monkeypatch
):
    albums = _albums(tmp_path)
    _no_musicbrainz(monkeypatch)

    async def run():
        jobs = Jobs(workers=1)
        jobs.attach_loop()
        loop = asyncio.get_running_loop()
        busy, published = asyncio.Event(), asyncio.Event()
        release = threading.Event()
        actions = []
        loop_thread = threading.get_ident()

        def hold():
            loop.call_soon_threadsafe(busy.set)
            assert release.wait(5)

        def publish(paths):
            assert threading.get_ident() != loop_thread
            action = activity_store.current_action()
            assert action is not None
            actions.append(action)
            if len(actions) == 2:
                loop.call_soon_threadsafe(published.set)

        jobs.writes.on_completed = publish
        idle = SimpleNamespace(is_running=False)
        app = FastAPI()
        app.state.cfg = _cfg(tmp_path)
        app.state.tagger = PicardCompatibleTagger()
        app.state.sync_runner = app.state.reconcile_runner = idle
        app.state.scan_runner = SimpleNamespace(
            jobs=jobs, has_completed=lambda: True, albums=lambda: albums
        )
        try:
            assert jobs.start("busy", hold)
            await asyncio.wait_for(busy.wait(), 5)
            with activity_store.action() as initiating:
                assert main._start_bulk_apply(app, {a.id: a.mb_version for a in albums}) is None
            await asyncio.wait_for(published.wait(), 5)
            assert all(_catalogue_number(a) == "WARPCD-999" for a in albums)
            assert len(set(actions)) == 2 and initiating not in actions and None not in actions
            audit = activity_store.audit_by_action(actions)
            for action in actions:
                assert sum(e.message.startswith("tag.album") for e in audit[action]) == 1
                assert activity_store.tag_changes_for([e.id for e in audit[action]])
        finally:
            release.set()
            await asyncio.wait_for(jobs.close(), 5)

    asyncio.run(run())


def test_failed_async_worker_submission_releases_reservation(tmp_path, monkeypatch):
    async def run():
        io = Workers(1, "test-apply")
        owner = album_writes.Owner()
        reservation = await owner.reserve_async([tmp_path], io)

        def unavailable(*args, **kwargs):
            raise RuntimeError("cannot submit")

        monkeypatch.setattr(io._pool, "submit", unavailable)
        try:
            with pytest.raises(RuntimeError, match="cannot submit"):
                await reservation.run_async(partial(pytest.fail, "unsubmitted write ran"), io)
            assert not owner.any_writing()
            assert owner._active == 0
        finally:
            await io.close()

    asyncio.run(run())


def test_failed_prerequisite_read_releases_submitted_selection(tmp_path, monkeypatch, caplog):
    albums = _albums(tmp_path)
    _no_musicbrainz(monkeypatch)

    async def failed_read():
        raise OSError("cannot read ignored updates")

    async def run():
        jobs = Jobs(workers=1)
        jobs.attach_loop()
        monkeypatch.setattr(jobs.store, "ignored_updates", failed_read)
        app = FastAPI()
        app.state.cfg = _cfg(tmp_path)
        app.state.tagger = PicardCompatibleTagger()
        app.state.sync_runner = app.state.reconcile_runner = SimpleNamespace(is_running=False)
        app.state.scan_runner = SimpleNamespace(
            jobs=jobs, has_completed=lambda: True, albums=lambda: albums
        )
        try:
            assert main._start_bulk_apply(app, {a.id: a.mb_version for a in albums}) is None
            await asyncio.wait_for(jobs.wait_idle(), 5)
            assert not jobs.writes.pass_lock.locked() and not jobs.writes.queue
            assert not jobs.writes.any_writing()
            assert progress.status()["jobs"] == []
            assert all(_catalogue_number(a) is None for a in albums)
            assert any(
                "background bulk-apply failed" in r.message
                and r.exc_info
                and "cannot read ignored updates" in str(r.exc_info[1])
                for r in caplog.records
            )
        finally:
            await jobs.close()

    asyncio.run(run())
