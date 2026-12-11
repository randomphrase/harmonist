"""Artwork checks keep degraded provenance reads inside their async boundary."""

import asyncio
from datetime import UTC, datetime, timedelta

import httpx

from harmonist import (
    activity,
    activity_store,
    artwork,
    artwork_updates,
    background,
    caa_async,
    caa_cache,
    cover_art,
    derived,
)
from harmonist.config import GardenerConfig
from test.test_artwork import png_bytes
from test.test_gardener import _release, _tagged


def test_check_records_discovery_when_provenance_store_is_unavailable(tmp_path, monkeypatch):
    activity_store.init(tmp_path / "activity.db")
    cover_art.configure_cache(tmp_path / "caa")
    caa_cache.configure(timedelta(days=7))
    artwork_updates.configure(
        lambda: artwork.FolderCoverPolicy.NEVER,
        lambda: GardenerConfig(artwork_activity_from=artwork.Operation.ADDITION),
    )
    album = _tagged(tmp_path / "music", _release())
    assert album.sidecar is not None
    mbid = album.sidecar.mb_release_id
    assert mbid is not None
    activity_store.store_cover_art(
        mbid, activity_store.CachedCoverArt(fetched_at=datetime.now(UTC) - timedelta(days=30))
    )
    derived.reset()
    data = png_bytes(100, 100)
    url = "https://archive.example/front.png"
    requests = []
    reads = []

    def serve(request):
        requests.append(str(request.url))
        if request.url.host == "coverartarchive.org":
            return httpx.Response(
                200,
                json={"images": [{"id": "123", "front": True, "image": url, "types": ["Front"]}]},
            )
        assert str(request.url) == url
        return httpx.Response(200, content=data, headers={"content-type": "image/png"})

    async def unavailable():
        reads.append(True)
        raise activity_store.StoreUnavailableError("provenance query unavailable")

    async def run():
        jobs = background.Jobs(workers=1)
        jobs.attach_loop()
        archive = caa_async.Archive(
            jobs, http=httpx.AsyncClient(transport=httpx.MockTransport(serve))
        )
        monkeypatch.setattr(jobs.store, "derived_images", unavailable)
        try:
            # The application context rejects a synchronous storage bridge on
            # this loop; a standalone fallback would hide the regression.
            with background.using(jobs):
                assert await artwork_updates.sweep([album], archive=archive, limit=1) == 1
                asked = list(requests)
                assert await artwork_updates.sweep([album], archive=archive, limit=1) == 0
                assert requests == asked
        finally:
            await jobs.close()
            await archive.close()

    asyncio.run(run())
    assert reads
    assert requests[0] == f"https://coverartarchive.org/release/{mbid}"
    assert [
        (event.album_id, event.message)
        for event in activity.recent(100)
        if "Artwork update available" in event.message
    ] == [(album.id, "Artwork update available from the Cover Art Archive (addition)")]
