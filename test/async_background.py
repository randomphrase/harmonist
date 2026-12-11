"""Standalone harness for background domain tests; production still awaits every step."""

import asyncio
from functools import partial

from harmonist import album_writes, background
from harmonist.web import main
from test.artwork_helpers import StubArchive


def run(operation):
    async def owned():
        jobs = background.Jobs()
        jobs.attach_loop()
        archive = StubArchive(jobs)
        jobs.cover_archive = archive
        try:
            with background.using(jobs), album_writes.using(jobs.writes):
                return await operation(jobs)
        finally:
            await jobs.close()
            await archive.close()

    return asyncio.run(owned())


def _awaited(fn):
    async def call(*args, **kwargs):
        return fn(*args, **kwargs)

    return call


def _report_unmatched_after_sync(cfg, **kwargs):
    return run(lambda jobs: main._report_unmatched_after_sync(cfg, jobs, **kwargs))


def _detect_mistags_after_sync(cfg, syncer, **kwargs):
    for name in ("browse_rg", "fetch_release"):
        if name in kwargs:
            kwargs[name] = _awaited(kwargs[name])
    return run(lambda jobs: main._detect_mistags_after_sync(cfg, syncer, jobs, **kwargs))


def _link_unmatched_by_release_urls(cfg, syncer, **kwargs):
    if "fetch_urls" in kwargs:
        kwargs["fetch_urls"] = _awaited(kwargs["fetch_urls"])
    return run(lambda jobs: main._link_unmatched_by_release_urls(cfg, syncer, jobs, **kwargs))


def _resolve_by_store_url(path, cfg, tagger):
    async def resolve(jobs):
        reservation = await jobs.writes.reserve_async([path], jobs.io)
        return await reservation.run_complete_async(
            partial(main._resolve_by_store_url, path, cfg, tagger, jobs), jobs.write_io
        )

    return run(resolve)


def sync_runner(fn):
    from harmonist.web.sync_runner import SyncRunner

    return run(lambda jobs: SyncRunner(_awaited(fn), jobs=jobs)._run())
