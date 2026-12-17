"""Background orchestration yields its workers while providers are waiting."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from harmonist import (
    activity_store,
    album_writes,
    background,
    gardener,
    mb_cache,
    mb_lookup,
    scanner,
    sidecar,
)
from harmonist.job_store import AlbumHistory
from harmonist.web.reconcile_runner import ReconcileRunner, reconcile_pending_orphans_async
from harmonist.web.sync_runner import SyncRunner


@pytest.mark.parametrize("kind", ["sync", "reconcile"])
def test_runner_awaits_owned_work_and_retains_status_until_completion(kind):
    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        entered, finish = asyncio.Event(), asyncio.Event()

        async def work(*args):
            entered.set()
            await finish.wait()
            return SimpleNamespace(new_items=3)

        runner = SyncRunner(work, jobs=jobs) if kind == "sync" else ReconcileRunner(work, jobs=jobs)
        runner.start()
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert runner.is_running
            # A pending provider must not consume the sole filesystem worker.
            assert await asyncio.wait_for(jobs.io.run(lambda: "available"), 2) == "available"
            finish.set()
            await asyncio.wait_for(jobs.wait_idle(), 2)
            assert runner.status()["state"] == "idle"
            if kind == "sync":
                assert runner.status()["new_items"] == 3
        finally:
            finish.set()
            await jobs.close()

    asyncio.run(run())


def test_reconcile_cancellation_finishes_accepted_album_and_no_next(tmp_path, monkeypatch):
    from test.test_reconcile_runner import _make_album

    first = _make_album(tmp_path, "First", mbid="one", comment="https://artist.bandcamp.com")
    second = _make_album(tmp_path, "Second", mbid="two", comment="https://artist.bandcamp.com")
    albums = sorted(scanner.scan(tmp_path), key=lambda a: a.path.name)

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        entered, finish = asyncio.Event(), asyncio.Event()
        calls = []

        async def urls(mbid, store, **kwargs):
            calls.append(mbid)
            return ["https://artist.bandcamp.com/album/first"]

        async def publish(folders):
            entered.set()
            await finish.wait()

        monkeypatch.setattr(mb_cache, "fetch_release_urls_async", urls)
        jobs.writes.on_completed_async = publish
        try:
            with background.using(jobs), album_writes.using(jobs.writes):
                task = asyncio.create_task(
                    reconcile_pending_orphans_async(tmp_path, jobs, albums=albums)
                )
                await asyncio.wait_for(entered.wait(), 5)
                assert await asyncio.wait_for(jobs.io.run(lambda: "free"), 2) == "free"
                task.cancel()
                assert jobs.writes.writing([first])
                finish.set()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 5)
            assert sidecar.read(first).mb_release_id == "one"
            assert not sidecar.has_sidecar(second)
            assert calls == ["one"]
            assert not jobs.writes.any_writing()
        finally:
            finish.set()
            await jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["cancel", "changed", "forget", "apply"])
def test_reconcile_lookup_leaves_folders_available_until_a_write(tmp_path, monkeypatch, outcome):
    from test.test_reconcile_runner import _make_album

    path = _make_album(tmp_path, "Album", mbid="one", comment="https://artist.bandcamp.com")
    albums = scanner.scan(tmp_path)
    exempt: set[Path] = set()
    url = "https://artist.bandcamp.com/album/first"

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        entered, finish = asyncio.Event(), asyncio.Event()
        calls = []

        async def urls(mbid, store, **kwargs):
            calls.append(mbid)
            entered.set()
            await finish.wait()
            return [url]

        monkeypatch.setattr(mb_cache, "fetch_release_urls_async", urls)
        with background.using(jobs), album_writes.using(jobs.writes):
            task = asyncio.create_task(
                reconcile_pending_orphans_async(tmp_path, jobs, albums=albums, exempt_paths=exempt)
            )
            try:
                await asyncio.wait_for(entered.wait(), 5)
                assert not jobs.writes.writing([path])
                if outcome == "cancel":
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(task, 5)
                    assert not sidecar.has_sidecar(path)
                    assert jobs.writes.ended() == 0
                    return
                if outcome == "changed":
                    from harmonist.models import Sidecar

                    other = await jobs.writes.reserve_async([path], jobs.io, interactive=True)
                    await other.run_async(
                        lambda: sidecar.write(path, Sidecar(mb_release_id="other")), jobs.write_io
                    )
                if outcome == "forget":
                    exempt.add(path)
                finish.set()
                result = await asyncio.wait_for(task, 5)
                assert calls == ["one"]
                assert result["errors"] == 0
                assert result["reconciled_bandcamp"] == (outcome == "apply")
                if outcome == "apply":
                    assert sidecar.read(path).store_url == url
                    assert jobs.writes.ended() == 1
                elif outcome == "changed":
                    assert sidecar.read(path).mb_release_id == "other"
                else:
                    assert not sidecar.has_sidecar(path)
                    assert jobs.writes.ended() == 0
            finally:
                finish.set()
                await asyncio.gather(task, return_exceptions=True)
                await jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["answer", "failed", "changed"])
def test_video_lookup_leaves_album_available_and_rechecks_release(
    tmp_path, monkeypatch, outcome, caplog
):
    from test.test_video_media import _album

    path = _album(tmp_path, tracks=2, disc=1, disc_total=2)
    original = sidecar.read(path)
    assert original is not None
    sidecar.write(path, replace(original, tagged_at=datetime.now(UTC)))
    albums = scanner.scan(tmp_path)
    calls = []

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()

        async def video(mbid):
            calls.append((mbid, jobs.writes.writing([path])))
            if outcome == "failed":
                raise mb_lookup.MBError("unavailable")
            if outcome == "changed":
                other = await jobs.writes.reserve_async([path], jobs.io, interactive=True)
                await other.run_async(
                    lambda: sidecar.write(path, replace(original, mb_release_id="other")),
                    jobs.write_io,
                )
            return (2,)

        monkeypatch.setattr(mb_lookup, "fetch_video_media_async", video)
        try:
            with background.using(jobs), album_writes.using(jobs.writes):
                result = await reconcile_pending_orphans_async(tmp_path, jobs, albums=albums)
                if outcome == "answer":
                    # Even a second pass with the old scan can see that the answer is in.
                    await reconcile_pending_orphans_async(tmp_path, jobs, albums=albums)
            assert calls == [(albums[0].sidecar.mb_release_id, False)]
            assert ("Reconcile maintenance failed" in caplog.text) == (outcome == "failed")
            assert result["video_checked"] == (outcome == "answer")
            assert sidecar.read(path).video_media == ((2,) if outcome == "answer" else None)
            if outcome == "changed":
                assert sidecar.read(path).mb_release_id == "other"
            else:
                assert jobs.writes.ended() == (outcome == "answer")
        finally:
            await jobs.close()

    asyncio.run(run())


def test_reconcile_retains_embedded_bandcamp_evidence_when_url_probe_fails(tmp_path, monkeypatch):
    from test.test_reconcile_runner import _make_album

    path = _make_album(tmp_path, "Album", mbid="one", comment="https://artist.bandcamp.com")

    async def unavailable(*args, **kwargs):
        raise mb_lookup.MBError("temporarily unavailable")

    monkeypatch.setattr(mb_cache, "fetch_release_urls_async", unavailable)

    async def run():
        jobs = background.Jobs()
        jobs.attach_loop()
        try:
            with background.using(jobs), album_writes.using(jobs.writes):
                result = await reconcile_pending_orphans_async(tmp_path, jobs)
            assert result["errors"] == 0
            assert sidecar.read(path).store_url == "https://artist.bandcamp.com"
        finally:
            await jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize("history_failed", [False, True])
def test_external_retag_rechecks_history_after_admission(tmp_path, monkeypatch, history_failed):
    from test.test_external_retag import _album

    written = datetime.now(UTC).replace(microsecond=0)
    old = written - timedelta(days=30)
    path = _album(tmp_path, tagged_at=old, files_at=written)
    albums = scanner.scan(tmp_path)

    async def run():
        jobs = background.Jobs()
        jobs.attach_loop()
        calls = []

        async def history(album_id, **kwargs):
            calls.append(jobs.writes.writing([path]))
            if len(calls) == 1:
                return AlbumHistory([], {})
            if history_failed:
                raise activity_store.StoreUnavailableError("history failed")
            event = activity_store.StoredEvent(
                1,
                written,
                activity_store.Level.INFO,
                activity_store.Source.AUDIT,
                "artwork.restore",
                album_id=album_id,
            )
            return AlbumHistory([event], {})

        monkeypatch.setattr(jobs.store, "album_history", history)
        try:
            with background.using(jobs), album_writes.using(jobs.writes):
                stats = await reconcile_pending_orphans_async(tmp_path, jobs, albums=albums)
            assert calls == [False, True]
            assert stats["adopted_external"] == 0
            assert sidecar.read(path).tagged_at == old
        finally:
            await jobs.close()

    asyncio.run(run())


def test_cached_recheck_awaits_database_and_never_reads_sql_on_file_worker(tmp_path, monkeypatch):
    from test.test_gardener import _release, _store, _tagged

    release = _release(title="Before")
    album = _tagged(tmp_path, release)
    assert album.sidecar is not None
    album = replace(album, sidecar=replace(album.sidecar, bandcamp_downloaded=True))
    changed = {**release, "title": "After"}
    _store(changed)
    published = []

    def publish(old, value, **kw):
        published.append(value)
        return value

    owner = SimpleNamespace(
        current=lambda old: album,
        recheck=lambda old: pytest.fail("unexpected stale assessment"),
        publish_assessment=publish,
    )
    monkeypatch.setattr(gardener, "_owner", owner)
    monkeypatch.setattr(
        mb_cache, "_stored", lambda *a, **k: pytest.fail("synchronous database read")
    )

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        try:
            with background.using(jobs):
                result = await gardener.recheck_rebuilt_async([album], jobs)
            assert result.flagged == 1
            assert published[0].update_available
        finally:
            await jobs.close()

    asyncio.run(run())


def test_native_fetched_refresh_records_the_transition_once(tmp_path, monkeypatch):
    from test.test_gardener import _named_updates, _release, _store, _tagged

    activity_store.init(tmp_path / "activity.db")
    before = _release()
    album = _tagged(tmp_path, before)
    assert album.sidecar is not None
    album = replace(album, sidecar=replace(album.sidecar, bandcamp_downloaded=True))
    changed = _release("Test Album (remastered)")
    _store(changed)
    current = album

    def publish(old, value, **kwargs):
        nonlocal current
        assert old is current
        current = value
        return value

    monkeypatch.setattr(
        gardener,
        "_owner",
        SimpleNamespace(
            current=lambda old: current,
            recheck=lambda old: pytest.fail("unexpected stale assessment"),
            publish_assessment=publish,
        ),
    )
    monkeypatch.setattr(
        mb_cache, "_stored", lambda *a, **k: pytest.fail("synchronous database read")
    )

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        try:
            with background.using(jobs):
                first = await gardener.refresh_after_fetch_async(
                    album, changed, jobs, before=before
                )
                second = await gardener.refresh_after_fetch_async(
                    album, changed, jobs, before=before
                )
            assert first.news
            assert not second.news
            assert current.update_available
        finally:
            await jobs.close()

    asyncio.run(run())
    assert _named_updates() == [
        (album.id, album.label, "Update available from MusicBrainz (identity)")
    ]


@pytest.mark.parametrize("selected", [False, True])
def test_automatic_apply_awaits_evidence_and_writes_without_sync_cache_reads(
    tmp_path, monkeypatch, selected
):
    from harmonist import auto_apply
    from harmonist.tagger import PicardCompatibleTagger
    from test.test_auto_apply import _catalogue_number, _catalogued, _cfg, _flagged

    album = _flagged(tmp_path, _catalogued())
    cfg = _cfg(tmp_path, apply_up_to="enrichment")
    monkeypatch.setattr(mb_cache, "_stored", lambda *a, **k: pytest.fail("synchronous cache read"))

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        try:
            with background.using(jobs), album_writes.using(jobs.writes):
                result: auto_apply.PassResult | auto_apply.ChosenResult
                for expected in (1, 0):
                    if selected:
                        chosen = {album.id: album.mb_version}
                        todo = auto_apply.claim([album], chosen)
                        assert todo is not None
                        result = await auto_apply.write_claimed(
                            todo,
                            chosen,
                            cfg,
                            PicardCompatibleTagger(),
                            {},
                            io=jobs.io,
                            write_io=jobs.write_io,
                        )
                    else:
                        result = await auto_apply.apply_due(
                            [album],
                            cfg,
                            PicardCompatibleTagger(),
                            {},
                            io=jobs.io,
                            write_io=jobs.write_io,
                        )
                    assert result.applied == expected
            assert _catalogue_number(album) == "WARPCD-999"
            assert not jobs.writes.any_writing()
        finally:
            await jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize("selected", [False, True])
def test_artwork_apply_uses_prepared_cache_evidence(tmp_path, monkeypatch, selected):
    from harmonist import artwork_store, artwork_updates, auto_apply, caa_cache, cover_art, images
    from harmonist.tagger import PicardCompatibleTagger
    from test.test_artwork_auto_apply import ARCHIVE, _archive, _art, _config, _library, _routing

    activity_store.init(tmp_path / "activity.db")
    cover_art.configure_cache(tmp_path / "caa")
    artwork_store.configure(tmp_path / "backups")
    routing = _routing(review="addition", apply="addition")
    _archive()
    album = _library(tmp_path, routing, Bare=None)["Bare"]
    fingerprint = artwork_updates.fingerprint(album)
    assert fingerprint is not None
    chosen = {album.id: fingerprint}
    original = caa_cache.stored

    def stored(*args, **kwargs):
        assert kwargs.get("reads") is not None, "artwork write used synchronous cache evidence"
        return original(*args, **kwargs)

    monkeypatch.setattr(caa_cache, "stored", stored)

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        try:
            with background.using(jobs), album_writes.using(jobs.writes):
                result: auto_apply.PassResult | auto_apply.ChosenResult
                if selected:
                    todo = auto_apply.claim_artwork([album], chosen)
                    assert todo is not None
                    result = await auto_apply.write_claimed_artwork(
                        todo, chosen, _config(tmp_path, routing), io=jobs.io, write_io=jobs.write_io
                    )
                    assert result.applied == 1
                else:
                    result = await auto_apply.apply_due(
                        [album],
                        _config(tmp_path, routing),
                        PicardCompatibleTagger(),
                        {},
                        io=jobs.io,
                        write_io=jobs.write_io,
                    )
                    assert result.artwork == 1
            assert _art(album) == images.digest(ARCHIVE)
        finally:
            await jobs.close()

    try:
        asyncio.run(run())
    finally:
        cover_art.configure_cache(None)
        artwork_store.configure(None)


def test_async_publication_keeps_reservation_and_uses_native_inventory_refresh(
    tmp_path, monkeypatch
):
    from harmonist.web.scan_runner import ScanRunner
    from test.test_gardener import _release, _tagged

    album = _tagged(tmp_path, _release())
    runner = ScanRunner(tmp_path)
    runner.refresh_now()

    async def run():
        jobs = runner.jobs
        jobs.attach_loop()
        entered, finish = asyncio.Event(), asyncio.Event()
        refresh = runner.refresh_album_async

        async def held(dirs, **kwargs):
            entered.set()
            await finish.wait()
            return await refresh(dirs, **kwargs)

        monkeypatch.setattr(runner, "refresh_album_async", held)
        monkeypatch.setattr(
            runner, "refresh_album", lambda *a, **k: pytest.fail("synchronous inventory refresh")
        )
        try:
            with background.using(jobs), album_writes.using(jobs.writes):
                reservation = await jobs.writes.reserve_async(album.folders, jobs.io)

                async def write():
                    assert album.sidecar is not None
                    changed = replace(album.sidecar, tracks_unavailable=True)
                    await jobs.write_io.run(lambda: sidecar.write(album.path, changed))

                task = asyncio.create_task(reservation.run_complete_async(write, jobs.write_io))
                await asyncio.wait_for(entered.wait(), 5)
                assert jobs.writes.writing(album.folders)
                assert await asyncio.wait_for(jobs.write_io.run(lambda: "free"), 2) == "free"
                task.cancel()
                jobs.stop()
                finish.set()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 5)
            assert runner.albums()[0].sidecar.tracks_unavailable
            assert not jobs.writes.any_writing()
        finally:
            finish.set()
            await jobs.close()

    asyncio.run(run())


def test_bandcamp_item_keeps_callback_reservation_until_async_tagging_finishes(
    tmp_path, monkeypatch
):
    from test.test_bandcamp_hook import _bare_syncer, _StubItem

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        entered, finish = asyncio.Event(), asyncio.Event()
        order = []
        items = [_StubItem(item_id=1), _StubItem(item_id=2)]
        syncer = _bare_syncer()
        syncer.bandcamp.purchases = items
        syncer.local_media.media_dir = None
        monkeypatch.setattr(syncer, "_select_items_to_sync", lambda: items)
        monkeypatch.setattr(syncer, "_backfill_ignored_purchases", lambda survey: None)
        monkeypatch.setattr(syncer, "_log_sync_error_summary", lambda: None)
        monkeypatch.setattr(
            syncer, "_save_collection_checkpoint", lambda: order.append("checkpoint")
        )
        syncer.notify = lambda: None
        syncer.show_id_file_warning = False

        async def tagged(path):
            assert album_writes.executing()
            entered.set()
            await finish.wait()
            await jobs.write_io.run(lambda: order.append("tagged"))

        syncer._post_download_callback = lambda path: jobs.sync(
            lambda: tagged(path), completing=True
        )

        def item(item):
            order.append(item.item_id)
            album_writes.run(
                [tmp_path], lambda: syncer._run_post_download(tmp_path), interactive=False
            )
            return True

        monkeypatch.setattr(syncer, "sync_item", item)
        jobs.writes.on_completed = lambda paths: order.append("published")
        try:
            with background.using(jobs), album_writes.using(jobs.writes):
                task = asyncio.create_task(syncer.run_async(jobs))
                await asyncio.wait_for(entered.wait(), 5)
                assert jobs.writes.writing([tmp_path])
                task.cancel()
                finish.set()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 5)
            assert order == [1, "tagged", "published"]
            assert not jobs.writes.any_writing()
        finally:
            finish.set()
            await jobs.close()

    asyncio.run(run())
