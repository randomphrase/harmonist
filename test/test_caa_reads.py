"""CAA cache and interactive work use owned SQL/HTTP, outside file workers."""

import asyncio
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Event
from unittest.mock import AsyncMock, Mock

import aiosqlite
import httpx
import pytest

from harmonist import (
    activity_store,
    album_writes,
    artwork_updates,
    artwork_watch,
    background,
    caa_async,
    caa_cache,
    caa_listings,
    cover_art,
    mb_cache,
    mb_lookup,
    retag,
    sidecar,
)
from harmonist.models import Album, AlbumState, ArtworkWatch, Sidecar
from harmonist.web import main
from test.test_artwork import png_bytes
from test.test_caa_async import GROUP, MBID, URL, listing
from test.test_gardener import _release, _tagged
from test.test_web import cfg

__all__ = ["cfg"]


def _stored():
    release = _release(mbid=MBID)
    release["release-group"]["id"] = GROUP
    activity_store.store_release(MBID, mb_cache._key(mb_lookup.RELEASE_INCLUDES), release)
    activity_store.store_release(MBID, caa_cache._listing_key("release"), listing())
    activity_store.store_release(GROUP, caa_cache._listing_key("release-group"), {"images": []})
    activity_store.store_release(
        "123",
        caa_cache._MEASURE_KEY,
        {"width": 100, "height": 100, "length": 200, "mime": "image/png"},
    )
    activity_store.store_cover_art(
        MBID,
        activity_store.CachedCoverArt(
            fetched_at=datetime.now(UTC), image_url=URL, width=100, height=100, source="release"
        ),
    )


@pytest.mark.parametrize("kind", ["front", "listing", "time", "measure"])
def test_runtime_read_uses_owned_sql(tmp_path, monkeypatch, kind):
    activity_store.init(tmp_path / "activity.db")
    _stored()
    forbidden = Mock(side_effect=AssertionError("CAA read used synchronous SQL"))
    monkeypatch.setattr(activity_store, "cached_release", forbidden)
    monkeypatch.setattr(activity_store, "cached_cover_art", forbidden)
    readers = {
        "front": lambda: caa_cache.stored(MBID),
        "listing": lambda: caa_cache.stored_listing("release", MBID),
        "time": lambda: caa_cache.listed_at("release", MBID),
        "measure": lambda: caa_cache.stored_measure("123"),
    }

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        try:
            with background.using(jobs):
                answer = await jobs.io.run(readers[kind])
            assert answer is not None
            if kind == "front":
                assert answer.image_url == URL
            elif kind == "listing":
                assert isinstance(answer, list)
                assert answer[0].image_id == "123"
            elif kind == "measure":
                assert answer.width == 100
            forbidden.assert_not_called()
        finally:
            await jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "action",
    ["check", "more", "thumbnail", "original", "facts", "pick", "watch", "reject", "assignment"],
)
def test_interactive_http_yields_file_and_write_capacity(cfg, monkeypatch, action):
    cfg.paths.music_dir.mkdir(parents=True)
    cfg.paths.config_dir.mkdir(parents=True)
    app = main.create_app(cfg)
    album = _tagged(cfg.paths.music_dir, _release(mbid=MBID))
    _stored()
    # Facts must measure this upload; Reject must prepare a different upload.
    reviewed = mb_cache.stored_release(MBID)
    assert reviewed is not None
    fingerprint = retag.release_fingerprint(reviewed, MBID, cfg.tagging.choices())
    activity_store.store_release(
        MBID, caa_cache._listing_key("release"), listing(url=URL + "?candidate", image_id="456")
    )
    if action == "reject":
        assert album.sidecar is not None
        sidecar.write(album.path, replace(album.sidecar, artwork_watch=ArtworkWatch(MBID)))
    runner = app.state.scan_runner
    runner.refresh_now()
    sibling = "bbbbbbbb-bbbb-cccc-dddd-eeeeeeeeeeee"
    browse = AsyncMock(return_value=([{"id": sibling}], 1))
    monkeypatch.setattr(mb_lookup, "browse_release_group_editions_async", browse)
    forbidden = Mock(side_effect=AssertionError("interactive artwork used synchronous SQL or HTTP"))
    for module, names in [
        (activity_store, ["cached_release", "cached_cover_art"]),
        (cover_art, ["check_front", "fetch_listing", "fetch_bytes", "fetch_head"]),
    ]:
        for name in names:
            monkeypatch.setattr(module, name, forbidden)
    data = png_bytes(100, 100)

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def serve(request):
            calls.append(request)
            entered.set()
            await asyncio.wait_for(release.wait(), 5)
            if request.url.host == "coverartarchive.org":
                return httpx.Response(200, json=listing(image_id="456"))
            return httpx.Response(200, content=data, headers={"content-type": "image/png"})

        jobs = runner.jobs
        jobs.attach_loop()
        archive = caa_async.Archive(
            jobs, http=httpx.AsyncClient(transport=httpx.MockTransport(serve))
        )
        app.state.cover_archive = archive
        app.state.musicbrainz = None  # Enable the lifespan's owned-cache context.
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            headers={"HX-Request": "true"},
        ) as client:
            if action == "watch":
                request = client.post(
                    f"/album/{album.id}/artwork/watch", data={"release": MBID, "watch": "true"}
                )
            elif action == "assignment":
                request = client.get(
                    f"/assignments/{album.id}/artwork",
                    params={"reread": "true", "release_fingerprint": fingerprint},
                )
            elif action == "reject":
                request = client.post(
                    f"/album/{album.id}/artwork/suggestion/456", data={"rejected": "false"}
                )
            elif action in {"thumbnail", "original", "facts"}:
                url = f"/artwork/candidate/{album.id}/456" + (
                    f"/{action}" if action != "thumbnail" else ""
                )
                request = client.get(url)
            else:
                params = {
                    "check": {"reread": "true"},
                    "more": {"more": "step"},
                    "pick": {"pick": "1", "candidate": "456", "row": "cover"},
                }[action]
                request = client.get(f"/album/{album.id}/artwork", params=params)
            task = asyncio.create_task(request)
            try:
                await asyncio.wait_for(entered.wait(), 5)
                # Every file slot is free while HTTP is blocked; the mutation
                # claim is not held across preparation either.
                assert not jobs.io._running and not jobs.write_io._running
                assert not jobs.writes.any_writing()
                assert await asyncio.wait_for(jobs.io.run(lambda: "available"), 5) == "available"
                release.set()
                response = await asyncio.wait_for(task, 5)
                assert response.status_code == 200, response.text
                assert calls
                if action == "watch":
                    assert sidecar.read(album.path).artwork_watch == ArtworkWatch(MBID)
                if action in {"thumbnail", "original", "facts"}:
                    count = len(calls)
                    assert (await client.get(url)).status_code == 200
                    assert len(calls) == count
                if action == "more":
                    browse.assert_awaited_once_with(GROUP)
                forbidden.assert_not_called()
            finally:
                release.set()
                await asyncio.gather(task, return_exceptions=True)
                await jobs.close()
                await archive.close()

    asyncio.run(run())


def test_watch_revalidates_after_http_and_cancellation_saves_nothing(cfg, monkeypatch):
    cfg.paths.music_dir.mkdir(parents=True)
    cfg.paths.config_dir.mkdir(parents=True)
    app = main.create_app(cfg)
    album = _tagged(cfg.paths.music_dir, _release(mbid=MBID))
    _stored()
    runner = app.state.scan_runner
    runner.refresh_now()

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def serve(request):
            entered.set()
            await asyncio.wait_for(release.wait(), 5)
            return httpx.Response(200, json={"images": []})

        jobs = runner.jobs
        jobs.attach_loop()
        archive = caa_async.Archive(
            jobs, http=httpx.AsyncClient(transport=httpx.MockTransport(serve))
        )
        app.state.cover_archive = archive
        app.state.musicbrainz = None
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            headers={"HX-Request": "true"},
        ) as client:
            try:
                for cancel in (True, False):
                    entered.clear()
                    task = asyncio.create_task(
                        client.post(
                            f"/album/{album.id}/artwork/watch",
                            data={"release": MBID, "watch": "true"},
                        )
                    )
                    await asyncio.wait_for(entered.wait(), 5)
                    if cancel:
                        task.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await task
                    else:

                        def change():
                            current = sidecar.read(album.path)
                            assert current is not None
                            sidecar.write(album.path, replace(current, artwork_rejected=("999",)))

                        await jobs.io.run(change)
                        release.set()
                        assert (await asyncio.wait_for(task, 5)).status_code == 409
                    assert sidecar.read(album.path).artwork_watch is None
                    assert not jobs.writes.any_writing()
            finally:
                release.set()
                await jobs.close()
                await archive.close()

    asyncio.run(run())


def test_old_observation_cannot_replace_a_newer_publication(cfg, monkeypatch):
    activity_store.init(cfg.paths.config_dir / "activity.db")
    _stored()
    entered, release = Event(), Event()
    read = artwork_updates._read_observation

    def held(mbid, reads=None):
        result = read(mbid, reads)
        entered.set()
        assert release.wait(5)
        return result

    monkeypatch.setattr(artwork_updates, "_read_observation", held)

    async def run():
        jobs = background.Jobs(workers=2)
        jobs.attach_loop()
        task = asyncio.create_task(artwork_updates.observe_async(MBID, jobs))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            monkeypatch.setattr(artwork_updates, "_read_observation", read)
            newer = activity_store.CachedCoverArt(
                fetched_at=datetime.now(UTC), width=900, image_url=URL
            )
            await jobs.store.store_cover_art(MBID, newer)
            await artwork_updates.observe_async(MBID, jobs)
            revision = artwork_updates._revision
            release.set()
            await asyncio.wait_for(task, 5)
            assert artwork_updates._observed[MBID].answer == newer
            assert artwork_updates._revision == revision
            assert MBID in artwork_watch._observed
        finally:
            release.set()
            await jobs.close()

    asyncio.run(run())


def test_artwork_page_reads_cache_without_sync_sql_or_http(cfg, monkeypatch):
    cfg.paths.music_dir.mkdir(parents=True)
    cfg.paths.config_dir.mkdir(parents=True)
    app = main.create_app(cfg)
    album = _tagged(cfg.paths.music_dir, _release(mbid=MBID))
    _stored()
    runner = app.state.scan_runner
    runner.refresh_now()
    forbidden = Mock(side_effect=AssertionError("cached artwork used sync SQL or HTTP"))
    monkeypatch.setattr(activity_store, "cached_cover_art", forbidden)
    monkeypatch.setattr(activity_store, "cached_release", forbidden)
    monkeypatch.setattr(cover_art, "check_front", forbidden)
    monkeypatch.setattr(cover_art, "fetch_listing", forbidden)
    caa_cache.configure(timedelta(0))

    async def run():
        runner.jobs.attach_loop()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            try:
                response = await client.get(f"/album/{album.id}/artwork")
                assert response.status_code == 200
                assert "123" in response.text
                assert "100×100" in response.text
                forbidden.assert_not_called()
            finally:
                await runner.jobs.close()

    asyncio.run(run())


def test_cold_comparison_prepares_artwork_after_learning_release_group(cfg, monkeypatch):
    cfg.paths.music_dir.mkdir(parents=True)
    cfg.paths.config_dir.mkdir(parents=True)
    app = main.create_app(cfg)
    release = _release(mbid=MBID)
    release["release-group"]["id"] = GROUP
    album = _tagged(cfg.paths.music_dir, release)
    runner = app.state.scan_runner
    runner.refresh_now()
    fetch = AsyncMock(return_value=release)
    monkeypatch.setattr(mb_lookup, "fetch_release_async", fetch)

    async def run():
        runner.jobs.attach_loop()
        # The owned MB bridge is installed by the real lifespan.
        app.state.musicbrainz = object()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            try:
                response = await client.get(f"/library/{album.id}/compare")
                assert response.status_code == 200
                assert (
                    'title="Look for images on the other releases of this album"' in response.text
                )
                assert "not yet" in response.text  # The archive has not been asked.
                fetch.assert_awaited_once_with(MBID)
            finally:
                await runner.jobs.close()

    asyncio.run(run())


def test_selected_evidence_preserves_scope_age_and_chosen_originals(tmp_path, monkeypatch):
    activity_store.init(tmp_path / "activity.db")
    cover_art.configure_cache(tmp_path / "caa")
    _stored()
    old = datetime.now(UTC) - timedelta(days=30)
    activity_store.store_release(
        GROUP, mb_cache._group_key(), {"release-list": [{"id": "sibling"}], "release-count": 1}
    )
    activity_store.store_release(
        "sibling", caa_cache._listing_key("release"), listing(image_id="789")
    )
    activity_store._ensure().execute(
        "UPDATE mb_release_cache SET fetched_at = ? WHERE mbid = ?", (old.isoformat(), "sibling")
    )
    image = png_bytes(5, 5)
    cover_art.cache_image("image-789", image, "image/png")
    forbidden = Mock(side_effect=AssertionError("snapshot fell back to synchronous SQL"))
    monkeypatch.setattr(activity_store, "cached_release", forbidden)
    monkeypatch.setattr(activity_store, "cached_cover_art", forbidden)

    async def run():
        jobs = background.Jobs()
        try:
            reads = await caa_cache.read_async([MBID], jobs.store, siblings=True, measurements=True)
            assert caa_cache.stored(MBID, reads=reads).image_url == URL
            assert caa_cache.stored("missing", reads=reads) is None
            assert caa_cache.stored_listing("release-group", GROUP, reads=reads) == []
            assert caa_cache.stored_listing("release", GROUP, reads=reads) is None
            assert caa_cache.listed_at("release", "sibling", reads=reads) == old
            assert [c.listing.image_id for c in caa_listings.listings(MBID, reads=reads)] == ["123"]
            assert caa_cache.stored_measure("123", reads=reads).width == 100
            chosen = await jobs.io.run(
                lambda: caa_listings.picked_originals(MBID, {"cover": "789"}, reads=reads)
            )
            assert chosen["789"].data == image
            forbidden.assert_not_called()
        finally:
            await jobs.close()
            cover_art.configure_cache(None)

    asyncio.run(run())


@pytest.mark.parametrize("fail", [False, True])
def test_front_batches_are_bounded_and_discard_partial_failures(
    tmp_path, monkeypatch, caplog, fail
):
    activity_store.init(tmp_path / "activity.db")
    prior = activity_store.CachedCoverArt(fetched_at=datetime(2020, 1, 1, tzinfo=UTC))
    activity_store.store_cover_art("a", prior)  # A real, cached negative, not a missing row.
    activity_store.store_cover_art("z", replace(prior, image_url=URL, source="release-group"))
    execute = aiosqlite.Connection.execute
    sizes = []

    def checked(conn, sql, parameters=None):
        if "FROM caa_cache WHERE mbid IN" in sql:
            sizes.append(len(parameters))
            if fail and len(sizes) == 2:
                raise sqlite3.OperationalError("second chunk failed")
        return execute(conn, sql, parameters)

    monkeypatch.setattr(aiosqlite.Connection, "execute", checked)

    async def run():
        jobs = background.Jobs()
        try:
            found = await jobs.store.cached_cover_arts(
                ["a", "a", "z", *(f"missing-{i}" for i in range(500))]
            )
            assert sizes == [500, 2]
            if fail:
                assert found == {}
                assert "second chunk failed" in caplog.text
            else:
                assert set(found) == {"a", "z"}
                assert found["a"] == prior and not found["a"].has_art
                assert found["z"].from_release_group
                activity_store.init_memory()
                assert await jobs.store.cached_cover_arts(["a", "z"]) == {}
        finally:
            await jobs.close()

    asyncio.run(run())


def test_warmup_batches_sql_instead_of_reading_once_per_album(tmp_path, monkeypatch):
    activity_store.init(tmp_path / "activity.db")
    albums = [
        Album(
            id=f"r-{i}",
            path=tmp_path / str(i),
            title="Album",
            artist="Artist",
            track_count=0,
            state=AlbumState.COMPLETE,
            sidecar=Sidecar(mb_release_id=f"r-{i}"),
        )
        for i in range(20)
    ]

    async def run():
        jobs = background.Jobs()
        spy = AsyncMock(wraps=jobs.store.cached_releases)
        monkeypatch.setattr(jobs.store, "cached_releases", spy)
        try:
            await artwork_updates.warm_async(albums, jobs)
            assert len(artwork_updates._observed) == 20
            assert spy.await_count == 3  # releases, release listings, group listings
            await artwork_updates.warm_async(albums, jobs)
            assert spy.await_count == 3
        finally:
            await jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize("watching", [False, True])
def test_sweep_reads_full_release_evidence_only_for_watched_albums(tmp_path, monkeypatch, watching):
    activity_store.init(tmp_path / "activity.db")
    _stored()
    albums = [
        Album(
            id=mbid,
            path=tmp_path / mbid,
            title="Album",
            artist="Artist",
            track_count=0,
            state=AlbumState.COMPLETE,
            sidecar=Sidecar(
                mb_release_id=mbid,
                artwork_watch=ArtworkWatch(mbid) if watching and mbid == MBID else None,
            ),
        )
        for mbid in [MBID, *(f"r-{i}" for i in range(20))]
    ]

    async def run():
        jobs = background.Jobs()
        archive = caa_async.Archive(jobs)
        read = jobs.store.cached_releases
        queries = []

        async def selected(ids, inc):
            wanted = set(ids)
            queries.append((wanted, inc))
            return await read(wanted, inc)

        monkeypatch.setattr(jobs.store, "cached_releases", selected)
        try:
            # Selection runs even when this pass has no budget for live checks.
            assert await artwork_updates.sweep(albums, archive=archive, limit=0) == 0
            nonempty = [(ids, inc) for ids, inc in queries if ids]
            if watching:
                assert nonempty == [
                    ({MBID}, mb_cache._key(mb_lookup.RELEASE_INCLUDES)),
                    ({MBID}, caa_cache._listing_key("release")),
                    ({GROUP}, caa_cache._listing_key("release-group")),
                ]
            else:
                assert nonempty == []
        finally:
            await jobs.close()
            await archive.close()

    asyncio.run(run())


def test_accepted_write_reads_current_caa_after_snapshot_and_drains_on_stop(tmp_path, monkeypatch):
    activity_store.init(tmp_path / "activity.db")
    cover_art.configure_cache(tmp_path / "caa")
    _stored()
    cover_art.cache_image(MBID, png_bytes(100, 100), "image/png")
    entered, release = Event(), Event()
    completed = []
    forbidden = Mock(side_effect=AssertionError("final write used synchronous cache SQL"))
    monkeypatch.setattr(activity_store, "cached_cover_art", forbidden)
    monkeypatch.setattr(activity_store, "cached_release", forbidden)

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        snapshot = await caa_cache.read_async([MBID], jobs.store)
        assert caa_cache.stored(MBID, release_only=True, reads=snapshot).has_art

        def write():
            entered.set()
            assert release.wait(5)
            completed.append(
                (
                    cover_art.cached_front(MBID, release_only=True),
                    caa_cache.stored_listing("release", MBID),
                )
            )

        with background.using(jobs), album_writes.using(jobs.writes):
            reservation = jobs.writes.reserve([tmp_path])
            task = asyncio.create_task(reservation.run_async(write, jobs.write_io))
            closing = None
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                await jobs.store.store_cover_art(
                    MBID, replace(snapshot.fronts[MBID], source="release-group")
                )
                await jobs.store.store_release(
                    MBID, caa_cache._listing_key("release"), {"images": []}
                )
                task.cancel()
                jobs.stop()
                closing = asyncio.create_task(jobs.close())
            finally:
                release.set()
                try:
                    with pytest.raises(asyncio.CancelledError):
                        await task
                finally:
                    await asyncio.wait_for(closing if closing else jobs.close(), 5)
        assert completed == [(None, [])]
        assert jobs.store._db._connection is None
        forbidden.assert_not_called()
        cover_art.configure_cache(None)

    asyncio.run(run())
