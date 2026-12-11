"""Album reservations span competing writers and failed submissions (#1051)."""

import asyncio
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI

from harmonist import album_writes, auto_apply
from harmonist import sidecar as sidecar_mod
from harmonist.background import Jobs
from harmonist.tagger import PicardCompatibleTagger
from harmonist.web import main
from test.helpers import run_album_pass, start_file_write
from test.test_auto_apply import _catalogue_number, _catalogued, _cfg, _flagged, _no_musicbrainz


@pytest.fixture(autouse=True)
def clean_pass_observations():
    auto_apply.reset()
    yield
    auto_apply.reset()


def test_auto_apply_cannot_write_a_reserved_album(tmp_path, monkeypatch):
    album = _flagged(tmp_path, _catalogued())
    _no_musicbrainz(monkeypatch)
    before = _catalogue_number(album)
    reservation = album_writes.current().reserve(album.folders)
    try:
        result = run_album_pass(
            auto_apply.apply_due,
            [album],
            _cfg(tmp_path, apply_up_to="enrichment"),
            PicardCompatibleTagger(),
            {},
        )
        assert (result.applied, _catalogue_number(album)) == (0, before)
    finally:
        reservation.release()


@pytest.mark.parametrize("selected", [False, True])
def test_pass_rechecks_identity_after_waiting_for_capacity(tmp_path, monkeypatch, selected):
    album = _flagged(tmp_path, _catalogued())
    _no_musicbrainz(monkeypatch)
    owner = album_writes.Owner(capacity=1)
    entered, release = threading.Event(), threading.Event()
    blocker = owner.reserve([tmp_path / "another"])

    def held():
        entered.set()
        assert release.wait(5)

    thread = threading.Thread(target=lambda: blocker.run(held))
    thread.start()
    assert entered.wait(5)
    cfg = _cfg(tmp_path, apply_up_to="enrichment")
    original = owner._reserve
    queued = threading.Event()

    def reserved(*args, **kwargs):
        result = original(*args, **kwargs)
        queued.set()
        return result

    monkeypatch.setattr(owner, "_reserve", reserved)
    outcomes: list[auto_apply.ChosenResult | auto_apply.PassResult] = []

    def run():
        with album_writes.using(owner):
            if selected:
                chosen = {album.id: album.mb_version}
                todo = auto_apply.claim([album], chosen)
                assert todo is not None
                outcomes.append(
                    run_album_pass(
                        auto_apply.write_claimed, todo, chosen, cfg, PicardCompatibleTagger(), {}
                    )
                )
            else:
                outcomes.append(
                    run_album_pass(auto_apply.apply_due, [album], cfg, PicardCompatibleTagger(), {})
                )

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert queued.wait(5)
        assert album.sidecar is not None
        sidecar_mod.write(album.path, replace(album.sidecar, mb_release_id="another-identity"))
        before = {p: p.read_bytes() for p in album.path.iterdir() if p.is_file()}
    finally:
        release.set()
        worker.join(5)
        thread.join(5)
    assert outcomes and outcomes[0].applied == 0
    assert {p: p.read_bytes() for p in before} == before


def test_failed_submission_releases_the_confirmation(tmp_path, monkeypatch, loop_jobs):
    album = _flagged(tmp_path, _catalogued())
    jobs = loop_jobs(Jobs())
    app = FastAPI()
    app.state.scan_runner = SimpleNamespace(jobs=jobs)

    def unavailable(*args, **kwargs):
        raise RuntimeError("cannot start a new thread")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(jobs, "start_async", unavailable)
            with pytest.raises(RuntimeError, match="cannot start a new thread"):
                asyncio.run_coroutine_threadsafe(
                    main._start_confirm_write(
                        app, album, album.folders, [], unavailable, mbid="rel-aaa", how=None
                    ),
                    jobs._loop,
                ).result(timeout=5)
        assert not jobs.writes.writing(album.folders)
        assert not jobs.writes.any_writing()
    finally:
        asyncio.run(jobs.close())


def test_unrelated_interactive_write_proceeds_during_a_pass(tmp_path, loop_jobs):
    jobs = loop_jobs(Jobs(workers=1))
    entered, release, interactive = threading.Event(), threading.Event(), threading.Event()
    first, second = tmp_path / "first", tmp_path / "second"

    async def pass_():
        def write():
            entered.set()
            assert release.wait(5)

        reservation = await jobs.writes.reserve_async([first], jobs.io)
        await reservation.run_async(write, jobs.write_io)

    try:
        assert jobs.start_async("bulk", pass_)
        assert entered.wait(5)
        reason = jobs.sync(lambda: start_file_write(jobs, [first], lambda: None))
        assert reason is not None and "already being written" in reason
        assert jobs.sync(lambda: start_file_write(jobs, [second], interactive.set)) is None
        assert interactive.wait(5)
        assert jobs.writes.writing([first])
    finally:
        release.set()
        asyncio.run(jobs.close())


def test_pending_writes_are_bounded_and_shutdown_drains_their_publication(tmp_path, loop_jobs):
    jobs = loop_jobs(Jobs())
    entered = threading.Barrier(3)
    release = threading.Event()
    published: list[Path] = []
    jobs.writes.on_completed = lambda folders: published.extend(folders)

    def held():
        entered.wait(timeout=5)
        assert release.wait(5)

    try:
        for i in range(2):
            assert jobs.sync(lambda i=i: start_file_write(jobs, [tmp_path / str(i)], held)) is None
        entered.wait(timeout=5)
        for i in range(2, 8):
            assert (
                jobs.sync(lambda i=i: start_file_write(jobs, [tmp_path / str(i)], lambda: None))
                is None
            )
        reason = jobs.sync(lambda: start_file_write(jobs, [tmp_path / "overflow"], lambda: None))
        assert reason is not None and "full" in reason
        assert all(jobs.writes.writing([tmp_path / str(i)]) for i in range(8))
        jobs.stop()
        reason = jobs.sync(
            lambda: start_file_write(jobs, [tmp_path / "late"], lambda: None), completing=True
        )
        assert reason is not None and "stopping" in reason
        assert not published
    finally:
        release.set()
        asyncio.run(jobs.close())
    assert set(published) == {tmp_path / str(i) for i in range(8)}
    assert not jobs.writes.any_writing()


def test_shutdown_drains_a_synchronous_route_outside_the_job_pool(tmp_path, monkeypatch):
    jobs = Jobs()
    entered, release = threading.Event(), threading.Event()
    recorded = []

    def route():
        def write():
            entered.set()
            assert release.wait(5)
            recorded.append("history")

        with album_writes.using(jobs.writes):
            album_writes.run([tmp_path / "album"], write)

    jobs.writes.on_completed = lambda folders: recorded.append("published")
    worker = threading.Thread(target=route)
    worker.start()
    assert entered.wait(5)

    async def run():
        drained_jobs = asyncio.Event()
        original = jobs.wait_idle

        async def observe():
            await original()
            drained_jobs.set()

        monkeypatch.setattr(jobs, "wait_idle", observe)
        closing = asyncio.create_task(jobs.close())
        try:
            await asyncio.wait_for(drained_jobs.wait(), 5)
            # Let the close continuation run: jobs being idle alone must not
            # release resources a direct request still needs for its outcome.
            checkpoint = asyncio.get_running_loop().create_future()
            asyncio.get_running_loop().call_soon(checkpoint.set_result, None)
            await checkpoint
            assert not closing.done(), "shutdown abandoned an accepted synchronous write"
            assert recorded == []
        finally:
            release.set()
            await asyncio.wait_for(closing, 5)

    try:
        asyncio.run(run())
    finally:
        release.set()
        worker.join(5)
    assert recorded == ["history", "published"]


def test_interactive_work_gets_capacity_before_the_next_synchronous_item(
    tmp_path, monkeypatch, loop_jobs
):
    jobs = loop_jobs(Jobs(workers=2))
    jobs.writes = album_writes.Owner(capacity=1)
    entered, release = threading.Event(), threading.Event()
    pool_ready, pool_release = threading.Barrier(3), threading.Event()
    deferred = threading.Event()
    order = []

    def delayed_worker():
        pool_ready.wait(timeout=5)
        assert pool_release.wait(15)

    # Acceptance publishes a reservation before its worker gets CPU. Hold both
    # interactive workers so the next background item must respect that queue,
    # rather than merely losing a race to an already-running interactive worker.
    workers = [jobs.write_io._pool.submit(delayed_worker) for _ in range(2)]
    pool_ready.wait(timeout=5)
    wait = jobs.writes._condition.wait

    def waiting(timeout=None):
        deferred.set()
        return wait(timeout)

    monkeypatch.setattr(jobs.writes._condition, "wait", waiting)

    def pass_():
        def first():
            entered.set()
            assert release.wait(5)
            order.append("first")

        album_writes.run([tmp_path / "first"], first, interactive=False)
        album_writes.run([tmp_path / "second"], lambda: order.append("second"), interactive=False)

    try:
        assert jobs.start_async("pass", lambda: jobs.io.run(pass_))
        assert entered.wait(5)
        assert (
            jobs.sync(
                lambda: start_file_write(
                    jobs, [tmp_path / "interactive"], lambda: order.append("interactive")
                )
            )
            is None
        )
        release.set()
        assert deferred.wait(5), "background work bypassed a queued interactive write"
        pool_release.set()
        asyncio.run(jobs.wait_idle())
        assert order == ["first", "interactive", "second"]
    finally:
        release.set()
        pool_release.set()
        for worker in workers:
            worker.result(timeout=5)
        asyncio.run(jobs.close())


def test_split_and_added_folders_exclude_aliases_and_parent_mutations(tmp_path):
    owner = album_writes.Owner()
    first, added = tmp_path / "disc1", tmp_path / "added"
    first.mkdir()
    added.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(added, target_is_directory=True)
    reservation = owner.reserve([first, added])
    try:
        for path in (first, added, alias, added / "track.m4a", tmp_path):
            with pytest.raises(album_writes.Busy, match="already being written"):
                owner.reserve([path])
    finally:
        reservation.release()
    aliased = owner.reserve([alias])
    try:
        assert owner.writing([alias])
        assert owner.writing([added])
    finally:
        aliased.release()


@pytest.mark.parametrize("artwork", [False, True])
def test_failed_pass_submission_releases_the_visible_queue(tmp_path, monkeypatch, artwork):
    album = _flagged(tmp_path, _catalogued())
    jobs = Jobs()
    app = FastAPI()
    app.state.scan_runner = SimpleNamespace(
        jobs=jobs, has_completed=lambda: True, albums=lambda: [album]
    )
    app.state.sync_runner = app.state.reconcile_runner = SimpleNamespace(is_running=False)

    def unavailable(*args, **kwargs):
        raise RuntimeError("cannot submit")

    monkeypatch.setattr(jobs, "start_async", unavailable)
    start = main._start_bulk_artwork_apply if artwork else main._start_bulk_apply
    try:
        with pytest.raises(RuntimeError, match="cannot submit"):
            start(app, {album.id: "fingerprint"})
        assert not jobs.writes.pass_lock.locked()
        assert not jobs.writes.queue and not jobs.writes.artwork_queue
    finally:
        asyncio.run(jobs.close())
