"""Shared pytest fixtures."""

from __future__ import annotations

import asyncio
import shutil
import threading
import time
from concurrent.futures import Future, wait
from contextlib import ExitStack
from datetime import timedelta
from functools import partial
from pathlib import Path

import pytest
from anyio.from_thread import start_blocking_portal

from harmonist import (
    artist_fill,
    caa_async,
    cover_art,
    fanart_tv,
    formats,
    mb_lookup,
    mb_search,
    wikimedia,
)
from harmonist.background import Jobs

_job_owners: list[Jobs] = []
# Long enough for a loaded CI runner to finish accepted work; a drain takes
# milliseconds when nothing is wrong.
_DRAIN_LIMIT = timedelta(seconds=15)


@pytest.fixture(autouse=True)
def own_background_jobs(monkeypatch):
    original = Jobs.__init__

    def create(self, **kwargs):
        original(self, **kwargs)
        _job_owners.append(self)

    monkeypatch.setattr(Jobs, "__init__", create)


@pytest.fixture
def io_workers():
    """Bounded file/recording work, drained by the existing job-owner fixture."""
    return Jobs(workers=1).io


@pytest.fixture
def event_writer():
    """Use existing job-owner teardown for awaited event recording."""
    return Jobs(workers=1).store.events


@pytest.fixture
def loop_jobs():
    """Share the application's loop with requests that omit scanner lifespan.

    A bare TestClient otherwise creates a new loop for every request. Async
    storage locks cannot be shared with a separate background loop; contention
    can then strand a waiter even though both loops appear idle.
    """
    with ExitStack() as stack:
        portals = {}

        def attach(jobs, *, client=None):
            if jobs not in portals:
                portal = stack.enter_context(start_blocking_portal())
                portals[jobs] = portal
                portal.call(jobs.attach_loop)
                stack.callback(portal.call, jobs.close)
            if client is not None:
                stack.callback(setattr, client, "portal", client.portal)
                client.portal = portals[jobs]
            return jobs

        yield attach


@pytest.fixture
def bridge_mb_stubs(monkeypatch):
    """Use legacy provider stubs in route tests that omit the client lifespan.

    Native async ownership tests install their own transport instead.
    """

    def install(jobs):
        async def release(mbid):
            return await jobs.io.run(partial(mb_lookup.fetch_release, mbid))

        async def editions(mbid):
            return await jobs.io.run(partial(mb_lookup.browse_release_group_editions, mbid))

        monkeypatch.setattr(mb_lookup, "fetch_release_async", release)
        monkeypatch.setattr(mb_lookup, "browse_release_group_editions_async", editions)

        def bridge(module, name):
            async def call(*args, **kwargs):
                return await jobs.io.run(partial(getattr(module, name), *args, **kwargs))

            monkeypatch.setattr(module, name + "_async", call)

        for name in (
            "fetch_release_urls",
            "fetch_video_media",
            "lookup_by_bandcamp_url",
            "browse_release_group_releases",
        ):
            bridge(mb_lookup, name)
        for name in ("search_releases", "search_artists", "search_barcode", "search_disc_id"):
            bridge(mb_search, name)

        async def candidates(url, store):
            return await jobs.io.run(partial(mb_lookup.candidate_summaries_for_url, url))

        monkeypatch.setattr(mb_lookup, "candidate_summaries_for_url_async", candidates)

        async def barcode_suggestion(evidence, results, total, *, store, **kwargs):
            return await jobs.io.run(
                partial(mb_search.barcode_suggestion, evidence, results, total, **kwargs)
            )

        monkeypatch.setattr(mb_search, "barcode_suggestion_async", barcode_suggestion)

    return install


FIXTURES_DIR = Path(__file__).parent / "fixtures"
SINE_M4A = FIXTURES_DIR / "sine.m4a"

# Pristine references captured at import — conftest is imported before any test
# runs (and before any demo.install() can patch these), so these are the real
# implementations. Snapshotting at test-start instead is fragile: a leak from a
# prior test would be captured and faithfully "restored", perpetuating it.
_PRISTINE_GLOBALS = {
    (formats, "write_tags"): formats.write_tags,
    (mb_lookup, "fetch_release"): mb_lookup.fetch_release,
    (mb_lookup, "fetch_release_async"): mb_lookup.fetch_release_async,
    (mb_lookup, "fetch_release_urls"): mb_lookup.fetch_release_urls,
    (mb_lookup, "fetch_release_urls_async"): mb_lookup.fetch_release_urls_async,
    (mb_lookup, "fetch_artist"): mb_lookup.fetch_artist,
    (mb_lookup, "fetch_artist_async"): mb_lookup.fetch_artist_async,
    (mb_lookup, "fetch_video_media"): mb_lookup.fetch_video_media,
    (mb_lookup, "fetch_video_media_async"): mb_lookup.fetch_video_media_async,
    (mb_lookup, "browse_release_group_releases"): mb_lookup.browse_release_group_releases,
    (
        mb_lookup,
        "browse_release_group_releases_async",
    ): mb_lookup.browse_release_group_releases_async,
    (mb_lookup, "browse_release_group_editions"): mb_lookup.browse_release_group_editions,
    (
        mb_lookup,
        "browse_release_group_editions_async",
    ): mb_lookup.browse_release_group_editions_async,
    (mb_lookup, "lookup_by_bandcamp_url"): mb_lookup.lookup_by_bandcamp_url,
    (mb_lookup, "lookup_by_bandcamp_url_async"): mb_lookup.lookup_by_bandcamp_url_async,
    (mb_search, "search_releases"): mb_search.search_releases,
    (mb_search, "search_releases_async"): mb_search.search_releases_async,
    (mb_search, "search_artists"): mb_search.search_artists,
    (mb_search, "search_artists_async"): mb_search.search_artists_async,
    (mb_search, "search_barcode"): mb_search.search_barcode,
    (mb_search, "search_barcode_async"): mb_search.search_barcode_async,
    (mb_search, "search_disc_id"): mb_search.search_disc_id,
    (mb_search, "search_disc_id_async"): mb_search.search_disc_id_async,
    (cover_art, "front_image"): cover_art.front_image,
    (cover_art, "check_front"): cover_art.check_front,
    (cover_art, "fetch_image"): cover_art.fetch_image,
    (cover_art, "fetch_listing"): cover_art.fetch_listing,
    (cover_art, "fetch_bytes"): cover_art.fetch_bytes,
    (cover_art, "fetch_head"): cover_art.fetch_head,
    (caa_async, "create"): caa_async.create,
    (wikimedia, "biography"): wikimedia.biography,
    (wikimedia, "picture"): wikimedia.picture,
    (wikimedia, "pictures"): wikimedia.pictures,
    (fanart_tv, "artist_thumb"): fanart_tv.artist_thumb,
    (fanart_tv, "artist_thumbs"): fanart_tv.artist_thumbs,
    (fanart_tv, "available"): fanart_tv.available,
    (artist_fill, "download_picture"): artist_fill.download_picture,
}


@pytest.fixture(autouse=True)
def restore_module_globals():
    """`demo.install()` (any demo-mode app) monkey-patches mb_lookup /
    mb_search / cover_art at module level. Restore the pristine implementations
    after every test so a demo test can't leak its patches into the unit tests
    for those modules. Autouse + in conftest so it covers the whole suite
    (tests run in random order via pytest-randomly)."""
    yield
    for (module, attr), original in _PRISTINE_GLOBALS.items():
        setattr(module, attr, original)


@pytest.fixture(autouse=True)
def clear_activity():
    """The activity log is a process-level ring buffer; start each test with an
    empty feed so events don't leak between tests."""
    from harmonist import activity

    activity.clear()


@pytest.fixture(autouse=True)
def reset_audit_library_root():
    """`create_app` sets a process-level library root for relativising audit
    paths (#98). Reset it after every test, or a test that built an app would
    leave its tmp_path as the root and quietly change how a LATER test's audit
    paths render — tests run in random order, so that would be a puzzling
    intermittent failure rather than an obvious one."""
    from harmonist import audit

    yield
    audit.set_library_root(None)


@pytest.fixture(autouse=True)
def reset_artwork_store():
    """Same hazard as the audit root, one module along: `create_app` points the
    artwork store (#131) at a config dir, and a test that built an app would
    otherwise leave a LATER test writing images into a tmp_path that has since
    been removed. Unconfigured is the safe default — every call is a no-op."""
    from harmonist import artwork_store

    yield
    artwork_store.configure(None)


@pytest.fixture(autouse=True)
def reset_cover_art_cache():
    """The archive's candidate cache is a module global too. A test that left
    it pointing at its tmp_path, holding an image for its release, handed that
    image to a LATER test asking about the same id: the tagger's fixtures all
    use `rel-aaa`, so a plan test that ran after an archive test on the same
    worker reported artwork it was never given. Unconfigured is the start."""
    from harmonist import cover_art

    yield
    cover_art.configure_cache(None)


@pytest.fixture(autouse=True)
def reset_gardener_settings():
    """`create_app` hands the gardener a reader of its live config (#685). Left
    in place, a test that built an app would have a LATER pure-logic test judge
    its flags under that app's transforms — and in random order, that is an
    intermittent failure somewhere unrelated."""
    from harmonist import gardener

    yield
    gardener.configure(None)
    gardener.configure_routing(None)


@pytest.fixture(autouse=True)
def reset_artwork_updates():
    from harmonist import artwork, artwork_updates

    artwork_updates.configure(lambda: artwork.FolderCoverPolicy.NEVER)
    yield
    artwork_updates.configure(lambda: artwork.FolderCoverPolicy.NEVER)


@pytest.fixture(autouse=True)
def forget_tag_reads():
    """`formats.read_tags` remembers what each file held (#904). A test that
    swaps a format backend's reader for a fake, after a real read of the same
    unchanged file, would otherwise be served the real read.

    The private cache directly: nothing in Harmonist itself ever needs to
    forget every read, so there is no public way to."""
    formats._read_cache.clear()
    yield
    formats._read_cache.clear()


@pytest.fixture(autouse=True)
def reset_library_titles():
    from harmonist import library_titles

    library_titles.configure(None)
    yield
    library_titles.configure(None)


@pytest.fixture
def album_with_tracks(tmp_path):
    """Factory: build an album dir with N copies of the sine fixture, named NN Title.m4a.

    ALAC unless `source` says otherwise — `sine-aac.m4a` for lossy audio, which
    the artwork plan treats differently (#872)."""

    def _build(
        n: int,
        *,
        artist: str = "Test Artist",
        album: str = "Test Album",
        source: Path = SINE_M4A,
    ) -> Path:
        album_dir = tmp_path / artist / album
        album_dir.mkdir(parents=True)
        for i in range(1, n + 1):
            target = album_dir / f"{i:02d} Track {i}.m4a"
            shutil.copy(source, target)
        return album_dir

    return _build


@pytest.fixture(autouse=True)
def reset_pending_downloads():
    """Keep pending purchases and download approvals local to each test.

    xdist changes which tests share a process. A pending-store test must not
    leave a purchase rendering in a later test's otherwise empty Inbox.
    """
    from harmonist import pending_downloads

    pending_downloads.reset()
    yield
    pending_downloads.reset()


@pytest.fixture(autouse=True)
def reset_redownloads():
    """Albums awaiting a re-download (#132) are process-level in-memory state, so
    a test that archives one would otherwise leave its card rendering in every
    later `/tasks` assertion — and tests run in random order, so that surfaces as
    an unrelated test failing intermittently."""
    from harmonist import redownloads

    yield
    redownloads.reset()


@pytest.fixture(autouse=True)
def no_demo_pacing(monkeypatch):
    monkeypatch.setenv("HARMONIST_DEMO_DELAY", "0")


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(item, nextitem):
    """Join request-spawned workers BEFORE any fixture restores shared globals.

    Bare TestClients do not run lifespan shutdown, and daemon workers can still
    be recording history when the next test replaces SQLite. A fixture cannot
    guarantee this ordering against every module's fixtures; the outer teardown
    hook can. Re-snapshot because a worker can start another worker as it ends.

    A test must let accepted work finish before its event loop closes. Work cut
    off by that can leave an owner nothing can drain, so the wait is bounded by
    abandoning the drain: asyncio.run and an executor's exit both wait for tasks
    that ignore cancellation, and stalled CI for hours.
    """
    drained: Future[None] | None = None
    if _job_owners:
        owners = list(_job_owners)
        _job_owners.clear()
        drained = Future()

        async def close(owner):
            # loop_jobs keeps the portal alive through fixture teardown. A
            # cancelled read can leave a file future on that loop, so even
            # the first close must run there. Standalone tests may already
            # have disposed of their loop or never attached one.
            loop = owner._loop
            if loop is not None and loop.is_running():
                await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(owner.close(), loop))
            else:
                await owner.close()

        async def drain():
            for owner in owners:
                owner.stop()
            await asyncio.gather(*(close(owner) for owner in owners))

        def run():
            try:
                asyncio.run(drain())
            except BaseException as error:
                drained.set_exception(error)
            else:
                drained.set_result(None)

        # Playwright's sync API keeps a loop running on this thread. Drain on
        # a separate thread so the same teardown also works for browser tests.
        threading.Thread(target=run, name="drain-jobs", daemon=True).start()
        wait([drained], timeout=_DRAIN_LIMIT.total_seconds())
    stranded = drained is not None and not drained.done()
    # These are one-shot workers. Scan executor threads are long-lived and
    # must not be joined here merely because their name starts with harmonist.
    worker_names = {
        "harmonist-reconcile",
        "harmonist-sync",
        "harmonist-update-check",
        "harmonist-flag-warmup",
        "harmonist-flag-recheck",
    }
    deadline = time.monotonic() + 10
    pending = []
    while True:
        pending = [
            thread
            for thread in threading.enumerate()
            if thread.name in worker_names and thread.is_alive()
        ]
        if not pending or time.monotonic() >= deadline:
            break
        for thread in pending:
            thread.join(timeout=max(0, deadline - time.monotonic()))
    # Always let pytest release fixtures, including when a stuck worker is
    # reported. A timeout must fail the test rather than silently leak work.
    result = yield
    if stranded:
        pytest.fail(
            f"Background jobs did not drain within {_DRAIN_LIMIT.total_seconds():g}s. "
            "Did the test's event loop close while they were still working?"
        )
    if drained is not None:
        drained.result()
    if pending:
        pytest.fail("Background workers did not stop: " + ", ".join(t.name for t in pending))
    return result
