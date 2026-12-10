"""Artist routing and Undo own SQL without occupying a file worker.

Route tests prove identity/membership and file outcomes; held SQL proves
cancellation and ownership, which rendered HTML alone cannot establish.
"""

import asyncio
import sqlite3
from unittest.mock import Mock

import aiosqlite
import httpx
import pytest

from harmonist import activity_store, nfo_history
from harmonist.artist_store import ArtistStore
from harmonist.async_workers import Workers
from harmonist.web.artist_work import ArtistWork
from test.test_activity_store import _nfo_write
from test.test_artist_identify import CAROL, identify, identify_as
from test.test_artist_web import ALICE, BOB, artist_client
from test.test_async_shutdown import checkpoint

__all__ = ["artist_client", "identify"]


def _identified(identify):
    client, path, key, lookup = identify
    response = identify_as(client, key, key)
    assert response.status_code == 200
    event = next(
        e.id for e in activity_store.artist_history(CAROL) if e.message.startswith("nfo.write")
    )
    lookup.reset_mock()
    return client, path, key, event, lookup


def test_old_artist_link_awaits_history_and_preserves_query(identify, monkeypatch):
    client, _path, key, _event, lookup = _identified(identify)
    forbidden = Mock(side_effect=AssertionError("artist redirect entered synchronous SQLite"))
    monkeypatch.setattr(activity_store, "artist_successors", forbidden)
    query = "?artist_page=2&artist_q=Carol"
    response = client.get(f"/artist/{key}{query}", follow_redirects=False)
    assert (response.status_code, response.headers["location"]) == (307, f"/artist/{CAROL}{query}")
    assert "HX-Target" in response.headers["vary"]
    lookup.assert_not_called()
    forbidden.assert_not_called()


def test_undo_keeps_the_existing_history_window_and_reads_only_its_detail(tmp_path, monkeypatch):
    activity_store.init(tmp_path / "activity.db")
    old = _nfo_write("path", CAROL, {"name": [None, "Carol"]})
    for i in range(200):
        activity_store.append(
            message=f"Later outcome {i}",
            level=activity_store.Level.INFO,
            source=activity_store.Source.ACTIVITY,
            artist_id=CAROL,
        )
    newest = _nfo_write("path", CAROL, {"name": ["Carol", "New"]})
    decode = activity_store.nfo_changes_from_rows
    decoded: list[int] = []

    def observed(rows):
        rows = list(rows)
        decoded.extend(row[0] for row in rows)
        return decode(rows)

    monkeypatch.setattr(activity_store, "nfo_changes_from_rows", observed)

    async def run():
        store = ArtistStore()
        try:
            assert await store.undo_record(CAROL, old) is None
            record = await store.undo_record(CAROL, newest)
            assert record is not None and record.changes == {"name": ["Carol", "New"]}
            assert decoded == [newest]
        finally:
            await store.close()

    asyncio.run(run())


@pytest.mark.parametrize("restore", [False, True])
def test_routing_rechecks_identities_published_while_history_waited(identify, monkeypatch, restore):
    client, path, key, _event, lookup = _identified(identify)

    async def run():
        work = ArtistWork()
        monkeypatch.setattr(client.app.state, "artist_work", work, raising=False)
        entered, release = asyncio.Event(), asyncio.Event()
        successors = work.store.successors
        calls = []

        async def held(current):
            result = await successors(current)
            calls.append(result)
            if len(calls) == 1:
                entered.set()
                await asyncio.wait_for(release.wait(), 5)
            return result

        monkeypatch.setattr(work.store, "successors", held)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=client.app), base_url="http://testserver"
        ) as browser:
            reading = asyncio.create_task(browser.get(f"/artist/{key}"))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                await work.io.run(
                    lambda: nfo_history.write(
                        path,
                        root=client.app.state.cfg.paths.music_dir,
                        expected=path.read_bytes(),
                        wanted={"musicbrainzartistid": None if restore else BOB},
                    )
                )
                release.set()
                response = await asyncio.wait_for(reading, 5)
                if restore:
                    assert response.status_code == 200
                    assert "History" in response.text
                    assert len(calls) == 1
                else:
                    assert (response.status_code, response.headers["location"]) == (
                        307,
                        f"/artist/{BOB}",
                    )
                    assert calls == [[CAROL], [CAROL, BOB]]
            finally:
                release.set()
                await asyncio.gather(reading, return_exceptions=True)
                await work.close()

    asyncio.run(run())
    lookup.assert_not_called()


@pytest.mark.parametrize("kind", ["redirect", "undo"])
@pytest.mark.parametrize("queued", [False, True])
def test_cancelled_preparation_keeps_file_capacity_free_and_drains_sql(
    identify, monkeypatch, kind, queued
):
    client, path, key, event, lookup = _identified(identify)
    before = path.read_bytes()

    async def run():
        work = ArtistWork()
        await work.io.close()
        work.io = Workers(1, "artist-test-files")
        monkeypatch.setattr(client.app.state, "artist_work", work, raising=False)
        preparing, entered, blocked, release = (asyncio.Event() for _ in range(4))
        execute = aiosqlite.Connection._execute
        queries = []
        method = "successors" if kind == "redirect" else "undo_record"
        original = getattr(work.store, method)

        async def prepare(*args):
            preparing.set()
            return await original(*args)

        async def held(conn, fn, *args, **kwargs):
            sql = args[0] if args and isinstance(args[0], str) else ""
            if (
                sql.startswith("SELECT e.artist_id FROM nfo_changes")
                or "FROM events WHERE artist_id" in sql
                or "FROM nfo_changes WHERE" in sql
            ):
                queries.append(sql)
                if len(queries) == 1:
                    entered.set()
                    await asyncio.wait_for(release.wait(), 5)
            return await execute(conn, fn, *args, **kwargs)

        async def blocker(conn):
            blocked.set()
            await asyncio.wait_for(release.wait(), 5)

        monkeypatch.setattr(work.store, method, prepare)
        monkeypatch.setattr(aiosqlite.Connection, "_execute", held)
        blocking = reading = closing = None
        try:
            if queued:
                blocking = asyncio.create_task(work.store._db.run(blocker, write=False))
                await asyncio.wait_for(blocked.wait(), 5)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=client.app),
                base_url="http://testserver",
                headers={"HX-Request": "true"},
            ) as browser:
                reading = asyncio.create_task(
                    browser.get(f"/artist/{key}")
                    if kind == "redirect"
                    else browser.post(f"/artist/{CAROL}/undo", data={"event_id": event})
                )
                await asyncio.wait_for(preparing.wait(), 5)
                if not queued:
                    await asyncio.wait_for(entered.wait(), 5)
                assert await asyncio.wait_for(work.io.run(lambda: "free"), 1) == "free"
                reading.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await reading
                closing = asyncio.create_task(work.close())
                await checkpoint()
                assert not closing.done()
                release.set()
                await asyncio.wait_for(closing, 5)
                assert len(queries) == (0 if queued else 2)
                assert not work._accepted
                assert work.store._db._connection is None
        finally:
            release.set()
            if reading is not None:
                reading.cancel()
            await asyncio.gather(
                *(task for task in (blocking, reading, closing) if task is not None),
                return_exceptions=True,
            )
            await work.close()

    asyncio.run(run())
    assert path.read_bytes() == before
    lookup.assert_not_called()


def test_accepted_undo_drains_history_activity_and_inventory_on_shutdown(identify, monkeypatch):
    client, path, key, event, lookup = _identified(identify)
    app = client.app

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        execute = aiosqlite.Connection._execute
        await asyncio.to_thread(app.state.scan_runner.refresh_now)

        async def held(conn, fn, *args, **kwargs):
            if args and args[0] == activity_store.NFO_CHANGE_INSERT:
                entered.set()
                await asyncio.wait_for(release.wait(), 5)
            return await execute(conn, fn, *args, **kwargs)

        monkeypatch.setattr(aiosqlite.Connection, "_execute", held)
        lifespan = app.router.lifespan_context(app)
        await lifespan.__aenter__()
        request = shutdown = None
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                headers={"HX-Request": "true"},
            ) as browser:
                request = asyncio.create_task(
                    browser.post(f"/artist/{CAROL}/undo", data={"event_id": event})
                )
                await asyncio.wait_for(entered.wait(), 5)
                request.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await request
                shutdown = asyncio.create_task(lifespan.__aexit__(None, None, None))
                await checkpoint()
                assert not shutdown.done(), "shutdown abandoned an accepted Undo's history"
                release.set()
                await asyncio.wait_for(shutdown, 5)
        finally:
            release.set()
            if request is not None:
                request.cancel()
                await asyncio.gather(request, return_exceptions=True)
            if shutdown is None:
                await lifespan.__aexit__(None, None, None)
            else:
                await shutdown

        assert "musicbrainzartistid" not in path.read_text()
        events = activity_store.artist_history(key)
        audits = [e for e in events if e.id > event and e.message.startswith("nfo.write")]
        outcomes = [e for e in events if e.message.startswith("NFO fields put back")]
        assert len(audits) == len(outcomes) == 1
        assert audits[0].action_id == outcomes[0].action_id is not None
        detail = activity_store.nfo_changes_for([audits[0].id])[audits[0].id]
        assert detail.changes["musicbrainzartistid"] == [CAROL, None]
        inventory = app.state.scan_runner.artist_inventory(key)
        assert inventory is not None and inventory.by_key[key][0].path == path

    asyncio.run(run())
    lookup.assert_not_called()


def test_undo_prepares_its_record_through_owned_storage(identify, monkeypatch):
    client, path, key, event, lookup = _identified(identify)
    forbidden = Mock(side_effect=AssertionError("Undo entered synchronous SQLite"))
    monkeypatch.setattr(activity_store, "artist_history", forbidden)
    monkeypatch.setattr(activity_store, "nfo_changes_for", forbidden)
    response = client.post(f"/artist/{CAROL}/undo", data={"event_id": event})
    assert response.status_code == 200
    assert response.headers["HX-Redirect"] == f"/artist/{key}"
    assert "musicbrainzartistid" not in path.read_text()
    lookup.assert_not_called()
    forbidden.assert_not_called()


@pytest.mark.parametrize("memory", [False, True])
def test_owned_history_preserves_successor_order_membership_and_reset(tmp_path, memory):
    activity_store.init_memory() if memory else activity_store.init(tmp_path / "activity.db")
    first = _nfo_write("path", CAROL, {"name": [None, "Carol"]})
    _nfo_write(CAROL, "path", {"name": ["Carol", None]})
    latest = _nfo_write("path", ALICE, {"name": [None, "Alice"]})
    foreign = _nfo_write("elsewhere", "other", {"name": [None, "Other"]})

    async def run():
        store = ArtistStore()
        try:
            assert await store.successors("path") == [ALICE]
            assert await store.successors(CAROL) == ["path", ALICE]
            assert await store.successors(CAROL, max_hops=1) == ["path"]
            assert (
                await store.undo_record("path", first)
                == activity_store.nfo_changes_for([first])[first]
            )
            assert (
                await store.undo_record(ALICE, latest)
                == activity_store.nfo_changes_for([latest])[latest]
            )
            assert await store.undo_record("path", foreign) is None
            assert await store.undo_record("path", 999999) is None
            # A cycle ends without revisiting its starting point.
            _nfo_write(ALICE, "path", {"name": ["Alice", None]})
            assert await store.successors("path") == [ALICE]
            activity_store.init_memory()
            assert await store.successors(CAROL) == []
            assert await store.undo_record("path", first) is None
        finally:
            await store.close()

    asyncio.run(run())


@pytest.mark.parametrize("read", ["successors", "membership", "detail"])
def test_unavailable_history_neither_redirects_nor_undoes(identify, monkeypatch, read):
    client, path, key, event, lookup = _identified(identify)
    before = path.read_bytes()
    execute = aiosqlite.Connection._execute

    async def broken(conn, fn, *args, **kwargs):
        sql = args[0] if args and isinstance(args[0], str) else ""
        if (
            (read == "successors" and sql.startswith("SELECT e.artist_id FROM nfo_changes"))
            or (read == "membership" and "FROM events WHERE artist_id" in sql)
            or (read == "detail" and "FROM nfo_changes WHERE" in sql)
        ):
            raise sqlite3.OperationalError("history unavailable")
        return await execute(conn, fn, *args, **kwargs)

    monkeypatch.setattr(aiosqlite.Connection, "_execute", broken)
    if read == "successors":
        response = client.get(f"/artist/{key}", follow_redirects=False)
        assert response.status_code == 503
        assert "artist history can't be read" in response.text
    else:
        response = client.post(f"/artist/{CAROL}/undo", data={"event_id": event})
        assert "Couldn't undo" in response.headers["HX-Trigger"]
        assert "history can't be read" in response.headers["HX-Trigger"]
        assert "HX-Redirect" not in response.headers
    assert path.read_bytes() == before
    lookup.assert_not_called()
