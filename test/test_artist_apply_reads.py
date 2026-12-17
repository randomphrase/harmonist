"""Artist Apply owns native SQL and accepted completion, for pages and bulk."""

import asyncio
import sqlite3
from unittest.mock import Mock

import aiosqlite
import httpx
import pytest

from harmonist import activity_store, artist_nfo
from harmonist.async_workers import Workers
from harmonist.web.artist_work import ArtistWork
from test.test_artist_biography_updates import RELINKED
from test.test_artist_identify import CAROL, identify
from test.test_artist_page_reads import biography
from test.test_artist_update_inbox import apply_selected
from test.test_artist_update_page import apply, carol
from test.test_artist_web import artist_client
from test.test_async_shutdown import checkpoint

__all__ = ["artist_client", "biography", "carol", "identify"]


@pytest.mark.parametrize("bulk", [False, True])
def test_apply_validates_cache_and_biography_without_sync_sql(biography, monkeypatch, bulk):
    client, path, file_key, lookup = biography
    token = client.get(f"/artist/{CAROL}").context["nfo_updates"][file_key].token
    forbidden = Mock(side_effect=AssertionError("Apply validation entered synchronous SQLite"))
    for name in ("cached_artist", "artist_history", "nfo_changes_for"):
        monkeypatch.setattr(activity_store, name, forbidden)

    response = (
        apply_selected(client, f"{file_key}:{token}") if bulk else apply(client, file_key, token)
    )
    assert response.status_code == 200
    assert "Another biography" in path.read_text()
    lookup.assert_not_called()
    forbidden.assert_not_called()


async def _post(browser, file_key, token, bulk):
    if bulk:
        return await browser.post("/artist-updates/apply", data={"artist": [f"{file_key}:{token}"]})
    return await browser.post(f"/artist/{CAROL}/update", data={"file": file_key, "token": token})


@pytest.mark.parametrize("read", ["cache", "history"])
@pytest.mark.parametrize("stage", ["initial", "accepted", "bulk"])
def test_unreadable_validation_refuses_apply(biography, monkeypatch, read, stage):
    client, path, file_key, lookup = biography
    token = client.get(f"/artist/{CAROL}").context["nfo_updates"][file_key].token
    before = path.read_bytes()
    client.app.state.scan_runner.refresh_now()

    async def run():
        work = ArtistWork()
        jobs = client.app.state.scan_runner.jobs
        jobs.attach_loop()
        monkeypatch.setattr(client.app.state, "artist_work", work, raising=False)
        execute = aiosqlite.Connection._execute
        failures = []

        async def broken(conn, fn, *args, **kwargs):
            sql = args[0] if args and isinstance(args[0], str) else ""
            target = "FROM mb_artist_cache WHERE" if read == "cache" else "FROM nfo_changes WHERE"
            if target in sql and bool(work._accepted) == (stage != "initial"):
                failures.append(sql)
                raise sqlite3.OperationalError("artist validation unavailable")
            return await execute(conn, fn, *args, **kwargs)

        monkeypatch.setattr(aiosqlite.Connection, "_execute", broken)
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=client.app),
                base_url="http://testserver",
                headers={"HX-Request": "true"},
            ) as browser:
                response = await _post(browser, file_key, token, stage == "bulk")
                await asyncio.wait_for(jobs.wait_idle(), 5)
                assert response.status_code == 200
                assert failures
                if stage != "bulk":
                    assert "stored answer can't be read" in response.headers["HX-Trigger"]
                events = activity_store.artist_history(CAROL)
                assert any(
                    "stored answer can't be read" in e.message for e in activity_store.recent()
                )
                assert not any(e.message.startswith("Updated") for e in events)
        finally:
            await work.close()
            await jobs.close()

    asyncio.run(run())
    assert path.read_bytes() == before
    lookup.assert_not_called()


@pytest.mark.parametrize("bulk", [False, True])
@pytest.mark.parametrize("change", ["cache", "file", "reset"])
def test_final_validation_rejects_changes_while_provenance_waits(
    biography, monkeypatch, bulk, change
):
    client, path, file_key, lookup = biography
    token = client.get(f"/artist/{CAROL}").context["nfo_updates"][file_key].token
    before = path.read_bytes()
    client.app.state.scan_runner.refresh_now()

    async def run():
        work = ArtistWork()
        jobs = client.app.state.scan_runner.jobs
        jobs.attach_loop()
        monkeypatch.setattr(client.app.state, "artist_work", work, raising=False)
        entered, release = asyncio.Event(), asyncio.Event()
        credit = work.store.biography_credit

        async def held(key, value):
            result = await credit(key, value)
            if work._accepted and not entered.is_set():
                entered.set()
                await asyncio.wait_for(release.wait(), 5)
            return result

        monkeypatch.setattr(work.store, "biography_credit", held)
        request = None
        expected = before
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=client.app),
                base_url="http://testserver",
                headers={"HX-Request": "true"},
            ) as browser:
                request = asyncio.create_task(_post(browser, file_key, token, bulk))
                await asyncio.wait_for(entered.wait(), 5)
                if change == "cache":
                    await work.store.store_artist(CAROL, {**RELINKED, "name": "Another name"})
                elif change == "reset":
                    cached = await work.store.cached_artist(CAROL)
                    assert cached is not None
                    biography_data = cached.biography
                    assert biography_data is not None
                    await work.write_io.run(activity_store.init_memory)
                    # Identical answer and timestamps, but no attribution in
                    # the replacement database: the old credit cannot survive.
                    await work.store.store_artist(
                        CAROL, cached.payload, fetched_at=cached.fetched_at
                    )
                    await work.write_io.run(
                        lambda: activity_store.store_artist_biography(CAROL, biography_data)
                    )
                else:
                    expected = before.replace(b"A biography with provenance.", b"My own biography.")
                    assert expected != before
                    await work.write_io.run(lambda: path.write_bytes(expected))
                release.set()
                response = await asyncio.wait_for(request, 5)
                await asyncio.wait_for(jobs.wait_idle(), 5)
                assert response.status_code == 200
                assert path.read_bytes() == expected
                assert not any(
                    e.message.startswith("Updated") for e in activity_store.artist_history(CAROL)
                )
                if bulk and change != "reset":
                    assert any(
                        "Artist update not applied" in e.message for e in activity_store.recent()
                    )
                elif not bulk:
                    assert "Not updated" in response.headers["HX-Trigger"]
        finally:
            release.set()
            if request is not None:
                await asyncio.gather(request, return_exceptions=True)
            await jobs.wait_idle()
            await work.close()
            await jobs.close()

    asyncio.run(run())
    lookup.assert_not_called()


@pytest.mark.parametrize("bulk", [False, True])
def test_accepted_validation_leaves_workers_free_and_finishes_through_shutdown(
    biography, monkeypatch, bulk
):
    client, path, file_key, lookup = biography
    token = client.get(f"/artist/{CAROL}").context["nfo_updates"][file_key].token
    before = path.read_bytes()
    app = client.app
    runner = app.state.scan_runner
    runner.set_on_first_complete(lambda: None)

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        await asyncio.to_thread(runner.refresh_now)
        lifespan = app.router.lifespan_context(app)
        await lifespan.__aenter__()
        work = app.state.artist_work
        await work.write_io.close()
        work.write_io = Workers(1, "artist-apply-test")
        execute = aiosqlite.Connection._execute

        async def held(conn, fn, *args, **kwargs):
            sql = args[0] if args and isinstance(args[0], str) else ""
            if work._accepted and "FROM mb_artist_cache WHERE" in sql and not entered.is_set():
                entered.set()
                await asyncio.wait_for(release.wait(), 5)
            return await execute(conn, fn, *args, **kwargs)

        monkeypatch.setattr(aiosqlite.Connection, "_execute", held)
        request = closing = None
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                headers={"HX-Request": "true"},
            ) as browser:
                request = asyncio.create_task(_post(browser, file_key, token, bulk))
                await asyncio.wait_for(entered.wait(), 5)
                assert path.read_bytes() == before
                assert await asyncio.wait_for(work.write_io.run(lambda: "free"), 1) == "free"
                if bulk:
                    assert (await request).status_code == 200
                else:
                    request.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await request
                closing = asyncio.create_task(lifespan.__aexit__(None, None, None))
                await checkpoint()
                assert not closing.done()
                release.set()
                await asyncio.wait_for(closing, 5)
        finally:
            release.set()
            if request is not None:
                request.cancel()
                await asyncio.gather(request, return_exceptions=True)
            if closing is None:
                await lifespan.__aexit__(None, None, None)
            else:
                await closing

        assert "Another biography" in path.read_text()
        events = activity_store.artist_history(CAROL)
        outcomes = [e for e in events if e.message.startswith("Updated")]
        assert len(outcomes) == 1
        action = outcomes[0].action_id
        assert action is not None
        audits = [
            e.id
            for e in events
            if e.action_id == action and e.source is activity_store.Source.AUDIT
        ]
        detail = activity_store.nfo_changes_for(audits)
        assert len(detail) == 1
        assert next(iter(detail.values())).sources["biography"]["item"] == "Q456"
        profile = runner.nfo_inventory().for_artist(CAROL).profile
        assert profile.biography_digest == artist_nfo.biography_digest("Another biography")
        assert "Another biography" not in repr(profile)
        assert not runner.jobs.writes.artist_queue
        assert not runner.jobs.writes.pass_lock.locked()

    asyncio.run(run())
    lookup.assert_not_called()


@pytest.mark.parametrize("queued", [False, True])
def test_cancelled_initial_validation_never_accepts_a_write(biography, monkeypatch, queued):
    client, path, file_key, lookup = biography
    token = client.get(f"/artist/{CAROL}").context["nfo_updates"][file_key].token
    before = path.read_bytes()

    async def run():
        work = ArtistWork()
        monkeypatch.setattr(client.app.state, "artist_work", work, raising=False)
        started, entered, blocked, release, executed = (asyncio.Event() for _ in range(5))
        cached = work.store.cached_artist
        execute = aiosqlite.Connection._execute
        queries = []

        async def read(mbid):
            started.set()
            return await cached(mbid)

        async def held(conn, fn, *args, **kwargs):
            sql = args[0] if args and isinstance(args[0], str) else ""
            if "FROM mb_artist_cache WHERE" in sql:
                queries.append(sql)
                entered.set()
                await asyncio.wait_for(release.wait(), 5)
            result = await execute(conn, fn, *args, **kwargs)
            if "FROM mb_artist_cache WHERE" in sql:
                executed.set()
            return result

        async def blocker(conn):
            blocked.set()
            await asyncio.wait_for(release.wait(), 5)

        monkeypatch.setattr(work.store, "cached_artist", read)
        monkeypatch.setattr(aiosqlite.Connection, "_execute", held)
        blocking = request = closing = None
        try:
            if queued:
                blocking = asyncio.create_task(work.store._db.run(blocker, write=False))
                await asyncio.wait_for(blocked.wait(), 5)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=client.app),
                base_url="http://testserver",
                headers={"HX-Request": "true"},
            ) as browser:
                request = asyncio.create_task(_post(browser, file_key, token, False))
                await asyncio.wait_for(started.wait(), 5)
                if not queued:
                    await asyncio.wait_for(entered.wait(), 5)
                assert not work._accepted
                request.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await request
                closing = asyncio.create_task(work.close())
                await checkpoint()
                assert not closing.done()
                release.set()
                await asyncio.wait_for(closing, 5)
                assert len(queries) == (0 if queued else 1)
                assert executed.is_set() == (not queued)
                assert work.store._db._connection is None
        finally:
            release.set()
            if request is not None:
                request.cancel()
            await asyncio.gather(
                *(t for t in (blocking, request, closing) if t is not None),
                return_exceptions=True,
            )
            await work.close()

    asyncio.run(run())
    assert path.read_bytes() == before
    lookup.assert_not_called()
