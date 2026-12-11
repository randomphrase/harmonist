"""Run existing artwork policy cases with their synchronous provider stubs.

Provider stubs stay in workers, while orchestration uses the application's
attached loop and ownership context. Native HTTP has separate transport tests.
"""

import asyncio
from functools import partial

from harmonist import album_writes, artwork_updates, background, caa_async, caa_cache, cover_art


class StubArchive(caa_async.Archive):
    async def front_image(self, mbid, release_group_mbid=None):
        return await self.jobs.io.run(partial(cover_art.front_image, mbid, release_group_mbid))

    async def fetch_listing(self, kind, mbid):
        return await self.jobs.io.run(partial(cover_art.fetch_listing, kind, mbid))

    async def front(self, mbid, **kwargs):
        return await self.jobs.io.run(partial(caa_cache.front, mbid, **kwargs))

    async def fetch_image(self, mbid, url):
        return await self.jobs.io.run(partial(cover_art.fetch_image, mbid, url))

    async def candidate_image(self, candidate):
        return await self.jobs.io.run(partial(cover_art.candidate_image, candidate))

    async def candidate_thumbnail(self, candidate):
        return await self.jobs.io.run(partial(cover_art.candidate_thumbnail, candidate))

    async def measure(self, candidate):
        return await self.jobs.io.run(partial(caa_cache.measure, candidate))


def sweep(albums, **kwargs):
    async def run():
        jobs = background.Jobs()
        jobs.attach_loop()
        archive = StubArchive(jobs)
        try:
            with background.using(jobs), album_writes.using(jobs.writes):
                return await artwork_updates.sweep(albums, archive=archive, **kwargs)
        finally:
            await jobs.close()
            await archive.close()

    return asyncio.run(run())
