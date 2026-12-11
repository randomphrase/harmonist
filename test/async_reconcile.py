"""Exercise reconciliation policy through the application's owned async path.

The adapters move synchronous provider doubles to file workers; reconciliation,
reservations, storage and event recording use the production implementations.
Native HTTP scheduling is covered by test_async_background_orchestration.
"""

import asyncio
from contextlib import ExitStack, asynccontextmanager
from functools import partial
from unittest.mock import patch

from harmonist import activity_store, album_writes, background, reconcile
from harmonist.web.reconcile_runner import reconcile_pending_orphans_async


@asynccontextmanager
async def _owned_jobs(*, fetch_urls, recover_url=None, fetch_video_media=None):
    jobs = background.Jobs()
    jobs.attach_loop()

    async def urls(mbid, store):
        return await jobs.io.run(partial(fetch_urls, mbid))

    async def video(mbid):
        if fetch_video_media is None:
            return ()
        return await jobs.io.run(partial(fetch_video_media, mbid))

    try:
        with ExitStack() as patches, background.using(jobs), album_writes.using(jobs.writes):
            if fetch_urls is not None:
                patches.enter_context(patch("harmonist.mb_cache.fetch_release_urls_async", urls))
            patches.enter_context(patch("harmonist.mb_lookup.fetch_video_media_async", video))
            if recover_url is not None:
                patches.enter_context(
                    patch("harmonist.url_recovery.recover_store_url", recover_url)
                )
            yield jobs
    finally:
        await jobs.close()


def reconcile_album(album_dir, *, fetch_urls=None, recover_url=None):
    async def run():
        async with _owned_jobs(fetch_urls=fetch_urls, recover_url=recover_url) as jobs:
            reservation = await jobs.writes.reserve_async([album_dir], jobs.io)
            with activity_store.action():
                return await reservation.run_complete_async(
                    lambda: reconcile.reconcile_album_async(album_dir, jobs), jobs.write_io
                )

    return asyncio.run(run())


def reconcile_pending_orphans(
    music_dir,
    *,
    fetch_urls=None,
    fetch_video_media=None,
    recover_url=None,
    status_updater=None,
    exempt_paths=None,
    albums=None,
):
    async def run():
        async with _owned_jobs(
            fetch_urls=fetch_urls, recover_url=recover_url, fetch_video_media=fetch_video_media
        ) as jobs:
            return await jobs.complete(
                lambda: reconcile_pending_orphans_async(
                    music_dir,
                    jobs,
                    status_updater=status_updater,
                    exempt_paths=exempt_paths,
                    albums=albums,
                )
            )

    return asyncio.run(run())
