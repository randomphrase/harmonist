"""Real async archive transport with offline responses and deterministic barriers."""

import asyncio
import logging
import threading
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from harmonist import (
    activity,
    activity_store,
    artwork,
    artwork_updates,
    artwork_watch,
    background,
    caa_async,
    caa_cache,
    cover_art,
    demo,
    formats,
    job_store,
    mb_cache,
    mb_lookup,
)
from harmonist.config import GardenerConfig
from harmonist.models import ArtworkWatch
from test.test_artwork import png_bytes
from test.test_gardener import _release, _tagged

MBID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
GROUP = "11111111-2222-3333-4444-555555555555"
URL = "https://archive.example/front.png"


@pytest.fixture(autouse=True)
def cache(tmp_path):
    activity_store.init(tmp_path / "activity.db")
    cover_art.configure_cache(tmp_path / "caa")
    caa_cache.configure(timedelta(days=7))
    artwork_updates.configure(lambda: artwork.FolderCoverPolicy.NEVER)
    yield
    cover_art.configure_cache(None)


@asynccontextmanager
async def archive_for(handler):
    jobs = background.Jobs(workers=1)
    jobs.attach_loop()
    archive = caa_async.Archive(
        jobs, http=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    try:
        yield archive
    finally:
        await jobs.close()
        await archive.close()


def listing(url=URL, image_id="123"):
    return {"images": [{"id": image_id, "front": True, "image": url, "types": ["Front"]}]}


def test_group_etag_ttl_eviction_and_changed_front_share_the_sync_cache():
    calls = []
    data = png_bytes(100, 100)
    changed = False

    def serve(request):
        calls.append((request.url.path, dict(request.headers)))
        if request.url.path == f"/release/{MBID}":
            assert "if-none-match" not in request.headers
            return httpx.Response(404)
        if request.url.path == f"/release-group/{GROUP}":
            if request.headers.get("if-none-match") == '"one"' and not changed:
                return httpx.Response(304)
            return httpx.Response(
                200,
                json=listing(URL + ("?new" if changed else "")),
                headers={"etag": '"two"' if changed else '"one"'},
            )
        assert request.url.host == "archive.example"
        if "range" in request.headers:
            assert request.headers["range"] == f"bytes=0-{cover_art.MEASURE_BYTES - 1}"
            return httpx.Response(
                206,
                content=data,
                headers={
                    "content-type": "image/png",
                    "content-range": f"bytes 0-{len(data) - 1}/{len(data)}",
                },
            )
        return httpx.Response(200, content=data, headers={"content-type": "image/png"})

    async def run():
        nonlocal changed, data
        async with archive_for(serve) as archive:
            first = await archive.front(MBID, release_group_mbid=GROUP, keep_if_wider_than=50)
            assert first.from_release_group and first.width == 100
            assert first.length == len(data)
            assert cover_art.cached_front(MBID).data == data
            assert caa_cache.stored(MBID) == first
            assert len(calls) == 4
            assert (
                await archive.front(MBID, release_group_mbid=GROUP, keep_if_wider_than=50) == first
            )
            assert len(calls) == 4
            cover_art.cached_image(MBID).unlink()
            await archive.front(MBID, release_group_mbid=GROUP, keep_if_wider_than=50)
            assert len(calls) == 5  # Only the missing image, no listing or range.
            caa_cache.configure(timedelta(0))
            validated = await archive.front(MBID, release_group_mbid=GROUP, keep_if_wider_than=50)
            assert len(calls) == 7
            assert validated.image_url == first.image_url
            changed, data = True, png_bytes(30, 30)
            replacement = await archive.front(MBID, release_group_mbid=GROUP, keep_if_wider_than=50)
            assert len(calls) == 10  # New smaller image is measured, not downloaded.
            assert replacement.width == 30
            assert replacement.replaced.digest == first.digest
            assert cover_art.cached_front(MBID) is None
            assert caa_cache.stored(MBID) == replacement

    asyncio.run(run())


def test_a_loaded_listing_can_fall_back_to_the_group_while_the_file_worker_is_busy():
    async def run():
        loop = asyncio.get_running_loop()
        busy, group = asyncio.Event(), asyncio.Event()
        free = threading.Event()
        calls = []

        def hold():
            loop.call_soon_threadsafe(busy.set)
            assert free.wait(10)

        def serve(request):
            calls.append(request.url.path)
            if request.url.path == f"/release-group/{GROUP}":
                group.set()
            return httpx.Response(200, json={"images": []})

        async with archive_for(serve) as archive:
            worker = asyncio.create_task(archive.jobs.io.run(hold))
            await asyncio.wait_for(busy.wait(), 5)
            checking = asyncio.create_task(archive.check_front(MBID, release_group_mbid=GROUP))
            try:
                await asyncio.wait_for(group.wait(), 2)
            finally:
                free.set()
                await asyncio.wait_for(worker, 5)
                result = await asyncio.wait_for(checking, 5)
            assert result.image_url is None
            assert calls == [f"/release/{MBID}", f"/release-group/{GROUP}"]

    asyncio.run(run())


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (httpx.ConnectError(""), "ConnectError"),
        (
            httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] Hostname mismatch"),
            "hostname mismatch",
        ),
        (httpx.ReadTimeout(""), "ReadTimeout"),
        (httpx.Response(503), "HTTP 503"),
    ],
)
def test_background_archive_warning_names_the_failure_and_retry(tmp_path, caplog, failure, reason):
    album = _tagged(tmp_path / "music", _release(mbid=MBID))
    prior = activity_store.CachedCoverArt(fetched_at=datetime.now(UTC) - timedelta(days=30))
    activity_store.store_cover_art(MBID, prior)
    calls = []

    def serve(request):
        calls.append(request.url.path)
        if isinstance(failure, httpx.HTTPError):
            raise failure
        return failure

    async def run():
        async with archive_for(serve) as archive:
            assert await artwork_updates.sweep([album], archive=archive) == 0

    asyncio.run(run())
    assert calls == [f"/release/{MBID}"] and caa_cache.stored(MBID) == prior
    (warning,) = [r for r in caplog.records if r.name == artwork_updates.log.name]
    assert warning.levelno == logging.WARNING and warning._diagnostic
    assert not warning.exc_info and len(warning.message.splitlines()) == 1
    assert "CAA" in warning.message and MBID in warning.message
    assert reason.lower() in warning.message.lower()
    assert "at least 10 minutes" in warning.message


def test_background_cache_failure_keeps_its_traceback(tmp_path, monkeypatch, caplog):
    album = _tagged(tmp_path / "music", _release(mbid=MBID))
    path = cover_art.cache_image(MBID, png_bytes(10, 10), "image/png")
    unlink = Path.unlink

    def deny(candidate, *args, **kwargs):
        if candidate == path:
            raise PermissionError("read-only cache")
        return unlink(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", deny)

    async def run():
        async with archive_for(lambda request: httpx.Response(404)) as archive:
            assert await artwork_updates.sweep([album], archive=archive) == 0

    asyncio.run(run())
    (warning,) = [r for r in caplog.records if r.name == artwork_updates.log.name]
    assert warning.exc_info and isinstance(warning.exc_info[1].__cause__, PermissionError)
    assert "read-only cache" in caplog.text


@pytest.mark.parametrize("failure_at", ["listing", "range", "download"])
def test_errors_and_interrupted_streams_never_publish_partial_images(failure_at, caplog):
    prior = activity_store.CachedCoverArt(fetched_at=datetime.now(UTC) - timedelta(days=30))
    activity_store.store_cover_art(MBID, prior)
    closed = []

    class Broken(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"partial"
            raise httpx.ReadError("interrupted")

        async def aclose(self):
            closed.append(True)

    def serve(request):
        if request.url.host == "coverartarchive.org":
            return (
                httpx.Response(503)
                if failure_at == "listing"
                else httpx.Response(200, json=listing())
            )
        if "range" in request.headers and failure_at != "range":
            return httpx.Response(206, content=png_bytes(100, 100))
        return httpx.Response(200, stream=Broken())

    async def run():
        async with archive_for(serve) as archive:
            if failure_at == "download":
                # A full-image failure is best effort: retain the measurement,
                # which can retry the absent image on the next paced attempt.
                answer = await archive.front(MBID, keep_if_wider_than=-1)
                assert answer.width == 100 and answer.digest is None
                assert caa_cache.stored(MBID) == answer
                (warning,) = [r for r in caplog.records if r.name == cover_art.log.name]
                assert not warning.exc_info and "ReadError" in warning.message
            else:
                with pytest.raises(cover_art.CoverArtError):
                    await archive.front(MBID, keep_if_wider_than=-1)
                assert caa_cache.stored(MBID) == prior
            assert cover_art.cached_front(MBID) is None
            assert closed == ([] if failure_at == "listing" else [True])

    asyncio.run(run())


def test_http_wait_occupies_no_worker_and_shutdown_closes_the_stream():
    async def run():
        entered, cancelled, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        release = asyncio.Event()

        class Waiting(httpx.AsyncByteStream):
            async def __aiter__(self):
                entered.set()
                try:
                    await release.wait()
                finally:
                    cancelled.set()
                yield b"unreachable"

            async def aclose(self):
                closed.set()

        async with archive_for(lambda request: httpx.Response(200, stream=Waiting())) as archive:
            jobs = archive.jobs
            assert jobs.start_async("artwork-check", lambda: archive.front(MBID))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                # File workers remain available during the provider read.
                assert (
                    await asyncio.wait_for(jobs.io.run(lambda: "files available"), 5)
                    == "files available"
                )
                await asyncio.wait_for(jobs.close(), 5)
                assert cancelled.is_set() and closed.is_set()
                assert caa_cache.stored(MBID) is None
                assert not jobs.start_async("after-stop", lambda: archive.front(MBID))
            finally:
                release.set()

    asyncio.run(run())


@pytest.mark.parametrize("change", [None, "files", "routing", "policy"])
def test_discovery_uses_current_local_evidence_and_records_once(tmp_path, change):
    album = _tagged(tmp_path / "music", _release(mbid=MBID))
    activity_store.store_cover_art(
        MBID, activity_store.CachedCoverArt(fetched_at=datetime.now(UTC) - timedelta(days=30))
    )
    policy = artwork.FolderCoverPolicy.NEVER
    routing = GardenerConfig(artwork_activity_from=artwork.Operation.ADDITION)
    artwork_updates.configure(lambda: policy, lambda: routing)
    current = album
    data = png_bytes(100, 100)

    async def run():
        nonlocal current, policy, routing
        entered, release = asyncio.Event(), asyncio.Event()

        async def serve(request):
            if request.url.host == "coverartarchive.org":
                entered.set()
                await asyncio.wait_for(release.wait(), 5)
                return httpx.Response(200, json=listing())
            return httpx.Response(200, content=data, headers={"content-type": "image/png"})

        async with archive_for(serve) as archive:
            await artwork_updates.warm_async([album], archive.jobs)

            def latest(a):
                return current if a.revision is current.revision else None

            task = asyncio.create_task(
                artwork_updates.sweep([album], archive=archive, current=latest, limit=1)
            )
            try:
                await asyncio.wait_for(entered.wait(), 5)
                if change == "files":
                    local = album.artwork_local
                    assert local is not None
                    current = replace(
                        album,
                        revision=object(),
                        artwork_local=replace(
                            local,
                            tracks=tuple(
                                (p, formats.EmbeddedArt.of(data, "image/png"))
                                for p, _ in local.tracks
                            ),
                        ),
                    )
                elif change == "routing":
                    routing = GardenerConfig(artwork_activity_from="none")
                elif change == "policy":
                    policy = artwork.FolderCoverPolicy.IF_MISSING
            finally:
                release.set()
            assert await asyncio.wait_for(task, 5) == 1
            assert artwork_updates.operation(current) == (
                None if change == "files" else artwork.Operation.ADDITION
            )
            found = [e for e in activity.recent(100) if "Artwork update available" in e.message]
            assert len(found) == (0 if change else 1)
            assert (
                await artwork_updates.sweep([current], archive=archive, current=latest, limit=1)
                == 0
            )
            assert [
                e for e in activity.recent(100) if "Artwork update available" in e.message
            ] == found

    asyncio.run(run())


def test_shutdown_drains_cache_storage_and_activity_before_disposal(tmp_path, monkeypatch):
    album = _tagged(tmp_path / "music", _release(mbid=MBID))
    activity_store.store_cover_art(
        MBID, activity_store.CachedCoverArt(fetched_at=datetime.now(UTC) - timedelta(days=30))
    )
    artwork_updates.configure(
        lambda: artwork.FolderCoverPolicy.NEVER,
        lambda: GardenerConfig(artwork_activity_from=artwork.Operation.ADDITION),
    )
    original = job_store.JobStore.store_cover_art

    async def run():
        entered, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def store(self, *args, **kwargs):
            entered.set()
            await asyncio.wait_for(release.wait(), 5)
            return await original(self, *args, **kwargs)

        monkeypatch.setattr(job_store.JobStore, "store_cover_art", store)
        data = png_bytes(100, 100)

        def serve(request):
            return (
                httpx.Response(200, json=listing())
                if request.url.host == "coverartarchive.org"
                else httpx.Response(200, content=data, headers={"content-type": "image/png"})
            )

        async with archive_for(serve) as archive:
            jobs = archive.jobs
            assert jobs.start_async(
                "artwork-check", lambda: artwork_updates.sweep([album], archive=archive, limit=1)
            )

            async def dispose():
                closing.set()
                await jobs.close()
                await archive.close()

            try:
                await asyncio.wait_for(entered.wait(), 5)
                done = asyncio.create_task(dispose())
                await asyncio.wait_for(closing.wait(), 5)
                assert not done.done() and not archive.http.is_closed
                assert caa_cache.stored(MBID).image_url is None
            finally:
                release.set()
            await asyncio.wait_for(done, 5)
            assert archive.http.is_closed
            assert caa_cache.stored(MBID).image_url == URL
            assert artwork_updates.operation(album) is artwork.Operation.ADDITION
            assert (
                len([e for e in activity.recent(100) if "Artwork update available" in e.message])
                == 1
            )

    asyncio.run(run())


def test_watch_refills_group_once_and_shares_candidate_bytes(tmp_path, monkeypatch):
    release = _release(mbid=MBID)
    release["release-group"] = {"id": GROUP}
    album = _tagged(tmp_path / "music", release)
    assert album.sidecar is not None
    album.sidecar = replace(album.sidecar, artwork_watch=ArtworkWatch(MBID))
    requested = []
    mb_calls = []

    async def fetch(mbid):
        mb_calls.append(mbid)
        return release

    monkeypatch.setattr(mb_lookup, "fetch_release_async", fetch)

    def serve(request):
        requested.append(str(request.url))
        if request.url.host == "coverartarchive.org":
            return httpx.Response(200, json=listing())
        return httpx.Response(200, content=png_bytes(80, 80), headers={"content-type": "image/png"})

    async def run():
        async with archive_for(serve) as archive:
            await artwork_watch.check_async(MBID, archive)
            await artwork_watch.prepare_async([album, album], archive)
            stored = mb_cache.stored_release(MBID)
            assert stored is not None and stored["release-group"]["id"] == GROUP
            assert mb_calls == [MBID]
            assert len(requested) == 3  # Two listings, one shared original.
            assert cover_art.cached_candidate_image("123") is not None
            await artwork_watch.check_async(MBID, archive)
            await artwork_watch.prepare_async([album], archive)
            assert mb_calls == [MBID] and len(requested) == 3

    asyncio.run(run())


def test_demo_async_archive_stays_offline(monkeypatch):
    monkeypatch.setenv("HARMONIST_DEMO_DELAY", "0")
    demo.install()
    mbid = next(s["mbid"] for s in demo.LIBRARY if s.get("cover"))

    async def forbidden(*args, **kwargs):
        pytest.fail("demo made a live archive request")

    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)

    async def run():
        jobs = background.Jobs(workers=1)
        archive = caa_async.create(jobs)
        try:
            answer = await archive.front(mbid, keep_if_wider_than=-1)
            assert answer.has_art and cover_art.cached_front(mbid) is not None
            candidates = await archive.listing("release", mbid)
            assert candidates
            image = await archive.candidate_image(candidates[0])
            assert image.data == demo._asset_bytes(candidates[0].image_url)[0]
            thumbnail = await archive.candidate_thumbnail(candidates[0])
            assert thumbnail.data == image.data
            measured = await archive.measure(candidates[0])
            assert measured.width is not None and measured.length == len(image.data)
            assert (await archive.fetch_head(candidates[0].image_url))[0]
            cover_art._discard_image(mbid)
            await archive.front(mbid, keep_if_wider_than=-1)
            assert cover_art.cached_front(mbid) is not None
        finally:
            await jobs.close()
            await archive.close()

    asyncio.run(run())
