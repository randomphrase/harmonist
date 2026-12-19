"""Run existing synchronous policy assertions against the async pass.

The fixture adapts each test's synchronous provider doubles only. Native HTTP,
worker availability and cancellation are exercised in test_async_orchestration.
"""

import asyncio

import pytest

from harmonist import album_writes, background, gardener, mb_lookup


@pytest.fixture
def async_release_stubs(monkeypatch):
    async def release(mbid):
        return await asyncio.to_thread(mb_lookup.fetch_release, mbid)

    async def editions(mbid):
        return await asyncio.to_thread(mb_lookup.browse_release_group_editions, mbid)

    monkeypatch.setattr(mb_lookup, "fetch_release_async", release)
    monkeypatch.setattr(mb_lookup, "browse_release_group_editions_async", editions)


async def _owned_pass(operation, *args, **kwargs):
    jobs = background.Jobs()
    jobs.attach_loop()
    try:
        with background.using(jobs), album_writes.using(jobs.writes):
            return await operation(*args, jobs=jobs, **kwargs)
    finally:
        await jobs.close()


def run_pass(operation, *args, **kwargs):
    """Run the production coroutine under an attached owner in standalone tests."""
    return asyncio.run(_owned_pass(operation, *args, **kwargs))


async def owned_sweep(albums, **kwargs):
    return await _owned_pass(gardener.sweep, albums, **kwargs)


def sweep(albums, **kwargs):
    return run_pass(gardener.sweep, albums, **kwargs)
