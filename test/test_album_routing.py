"""Forward album routing awaits owned storage before entering file workers."""

import asyncio
import sqlite3
import threading
from unittest.mock import Mock

import httpx
import pytest
from starlette.requests import Request

from harmonist import activity_store, background, pending_downloads, scanner, sidecar
from harmonist.job_store import JobStore
from harmonist.web import main
from test.test_web import _make_album, _pp, _two_copies_of_one_release, cfg, client

__all__ = ["cfg", "client"]


@pytest.mark.parametrize("surface", ["page", "revision", "legacy", "mutation"])
def test_stale_album_routes_do_not_use_sync_sql(client, cfg, monkeypatch, surface):
    directory = _make_album(cfg, "Moved")
    sidecar.write(directory, sidecar.Sidecar(temp_uid="before", store_url="https://x.test/a"))
    sidecar.write(directory, sidecar.Sidecar(temp_uid="after", store_url="https://x.test/a"))
    forbidden = Mock(side_effect=AssertionError("alias routing must await the owned store"))
    monkeypatch.setattr(activity_store, "resolve_alias", forbidden)
    if surface == "mutation":
        response = client.post("/forget/before")
        assert response.status_code == 200
        assert sidecar.read(directory) is None
        assert directory in client.app.state.forgotten_paths
    elif surface == "legacy":
        response = client.get("/?album=before", follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == "/album/after"
    elif surface == "revision":
        response = client.get("/album/before/revision")
        assert response.status_code == 200
        assert response.json()["album_id"] == "after"
    else:
        response = client.get("/album/before")
        assert response.status_code == 200
        assert response.context["album"].id == "after"
    forbidden.assert_not_called()


@pytest.mark.parametrize("surface", ["page", "revision", "legacy", "mutation"])
def test_alias_failure_is_unavailable_and_retry_recovers(client, cfg, monkeypatch, surface):
    directory = _make_album(cfg, "Unavailable")
    sidecar.write(directory, sidecar.Sidecar(temp_uid="current"))
    activity_store.record_alias("old", "current")
    before = {p: p.read_bytes() for p in directory.iterdir()}
    original = activity_store.open_async_connection
    failing = True

    def authorize(action, table, *_):
        if failing and action == sqlite3.SQLITE_READ and table == "album_aliases":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def connect():
        conn = original()
        conn.set_authorizer(authorize)
        return conn

    monkeypatch.setattr(activity_store, "open_async_connection", connect)
    url = {
        "page": "/album/old",
        "revision": "/album/old/revision",
        "legacy": "/?album=old",
        "mutation": "/forget/old",
    }[surface]
    response = client.post(url) if surface == "mutation" else client.get(url)
    assert response.status_code == 503
    assert "history store is unavailable" in response.text
    assert {p: p.read_bytes() for p in directory.iterdir()} == before
    # A current ID still works: no alias query is needed for the revision poll.
    direct = client.get("/album/current/revision")
    assert direct.status_code == 200 and direct.json()["album_id"] == "current"
    failing = False
    retry = client.get("/album/old/revision")
    assert retry.status_code == 200 and retry.json()["album_id"] == "current"
    assert client.get("/album/never-seen/revision").status_code == 404


@pytest.mark.parametrize("stale", [False, True])
def test_identity_moving_during_routing_uses_current_album(client, cfg, monkeypatch, stale):
    directory = _make_album(cfg, "MovingAgain")
    sidecar.write(directory, sidecar.Sidecar(temp_uid="middle"))
    activity_store.record_alias("old", "middle")
    jobs = client.app.state.scan_runner.jobs

    def move():
        sidecar.write(directory, sidecar.Sidecar(temp_uid="latest"))

    if stale:
        original = jobs.store.resolve_alias

        async def resolve_alias(album_id):
            answer = await original(album_id)
            await jobs.io.run(move)
            return answer

        monkeypatch.setattr(jobs.store, "resolve_alias", resolve_alias)
    else:
        original = main._snapshot_album
        moved = False

        def resolve_snapshot(albums, album_id):
            nonlocal moved
            answer = original(albums, album_id)
            if answer is not None and not moved:
                moved = True
                move()
            return answer

        monkeypatch.setattr(main, "_snapshot_album", resolve_snapshot)
    response = client.get(f"/album/{'old' if stale else 'middle'}/revision")
    assert response.status_code == 200
    assert response.json()["album_id"] == "latest"


def test_routing_rechecks_snapshot_and_never_returns_a_removed_album(client, cfg, monkeypatch):
    directory = _make_album(cfg, "Removed")
    sidecar.write(directory, sidecar.Sidecar(temp_uid="current"))
    original = main._snapshot_album

    def remove(albums, album_id):
        answer = original(albums, album_id)
        # Publishing an empty scan after preparation must invalidate this
        # request's observed location; returning its old Album would write it.
        monkeypatch.setattr(main, "_albums", lambda request: [])
        return answer

    monkeypatch.setattr(main, "_snapshot_album", remove)
    response = client.post("/forget/current")
    assert response.status_code == 404
    assert sidecar.read(directory) is not None
    assert not client.app.state.forgotten_paths


def test_pending_form_alias_is_read_once_before_reserved_mutation(client, cfg, monkeypatch):
    directory = _make_album(cfg, "Purchase", mbid="release")
    sidecar.write(directory, sidecar.Sidecar(mb_release_id="release"))
    activity_store.record_alias("old-purchase", "release")
    pending_downloads.replace_all([_pp(45, url="https://x.bandcamp.com/album/y")])
    queries: list[str] = []
    original = activity_store.open_async_connection

    def connect():
        conn = original()
        conn.set_trace_callback(queries.append)
        return conn

    monkeypatch.setattr(activity_store, "open_async_connection", connect)
    forbidden = Mock(side_effect=AssertionError("routing may not return to sync SQL"))
    monkeypatch.setattr(activity_store, "resolve_alias", forbidden)
    response = client.post("/pending/45/match", data={"album_id": "old-purchase"})
    assert response.status_code == 200
    assert pending_downloads.get(45) is None
    assert sidecar.read(directory).bandcamp.item_id == 45
    assert sum("SELECT new_id FROM album_aliases" in sql for sql in queries) == 2
    forbidden.assert_not_called()


def test_current_registry_and_copy_routes_do_not_query_aliases(client, cfg, monkeypatch):
    directories = _two_copies_of_one_release(cfg)
    albums = scanner.scan(cfg.paths.music_dir)
    forbidden = Mock(side_effect=AssertionError("current identity must not read aliases"))
    monkeypatch.setattr(client.app.state.scan_runner.jobs.store, "resolve_alias", forbidden)
    for album in albums:
        response = client.get(f"/album/{album.id}/revision")
        assert response.status_code == 200 and response.json()["album_id"] == album.id
    for url in ("/album/rel-two-copies/revision", "/?album=rel-two-copies"):
        ambiguous = client.get(url)
        assert ambiguous.status_code == 409
        assert "open the copy" in ambiguous.text
    from harmonist import id_registry

    registry = id_registry.get_or_mint(directories[0])
    response = client.get(f"/album/{registry}/revision")
    assert response.status_code == 200
    assert response.json()["album_id"] == next(a.id for a in albums if a.path == directories[0])
    forbidden.assert_not_called()


def test_alias_to_multiple_copies_refuses_to_choose_then_recovers(client, cfg):
    directories = _two_copies_of_one_release(cfg)
    activity_store.record_alias("before-copies", "rel-two-copies")
    before = {p: p.read_bytes() for d in directories for p in d.iterdir() if p.is_file()}
    for method, url in (
        (client.get, "/album/before-copies/revision"),
        (client.get, "/?album=before-copies"),
        (client.post, "/forget/before-copies"),
    ):
        response = method(url)
        assert response.status_code == 409
        assert "open the copy" in response.text
    assert {p: p.read_bytes() for p in before} == before
    # Once there is a single copy, the same old link unambiguously names it.
    directories[1].rename(cfg.paths.config_dir / "removed-copy")
    response = client.get("/album/before-copies/revision")
    assert response.status_code == 200
    assert response.json()["album_id"] == "rel-two-copies"


def test_published_snapshot_routing_does_not_wait_for_file_workers(client, cfg, monkeypatch):
    directory = _make_album(cfg, "Published")
    sidecar.write(directory, sidecar.Sidecar(temp_uid="current"))
    albums = scanner.scan(cfg.paths.music_dir)
    runner = client.app.state.scan_runner
    monkeypatch.setattr(runner, "is_engaged", lambda: True)
    monkeypatch.setattr(runner, "albums", lambda: albums.copy())
    forbidden = Mock(side_effect=AssertionError("published routing needs no file worker"))
    monkeypatch.setattr(runner.jobs.io, "run", forbidden)
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/album/current",
            "headers": [],
            "app": client.app,
        }
    )
    assert asyncio.run(main._album_route_id(request, "current")) == "current"
    assert main._find_album(request, "current") is albums[0]
    forbidden.assert_not_called()


@pytest.mark.parametrize("memory", [False, True])
def test_owned_alias_walk_visibility_bounds_cycles_and_reset(tmp_path, memory):
    if memory:
        activity_store.init_memory()
    else:
        activity_store.init(tmp_path / "aliases.db")
    for old, new in (
        ("old", "middle"),
        ("middle", "current"),
        ("cycle-a", "cycle-b"),
        ("cycle-b", "cycle-a"),
    ):
        activity_store.record_alias(old, new)
    for i in range(25):
        activity_store.record_alias(f"hop-{i}", f"hop-{i + 1}")

    async def run():
        store = JobStore()
        try:
            assert await store.resolve_alias("old") == "current"
            assert await store.resolve_alias("current") is None
            assert await store.resolve_alias("cycle-a") == "cycle-b"
            assert await store.resolve_alias("hop-0") == "hop-20"
            activity_store.record_alias("current", "newest")
            assert await store.resolve_alias("old") == "newest"
            activity_store.init_memory()
            assert await store.resolve_alias("old") is None
            activity_store.record_alias("old", "reset")
            assert await store.resolve_alias("old") == "reset"
        finally:
            await store.close()

    asyncio.run(run())


@pytest.mark.parametrize("queued", [False, True], ids=["executing", "queued"])
def test_cancelled_routing_never_starts_mutation_and_shutdown_drains(
    client, cfg, monkeypatch, queued
):
    directory = _make_album(cfg, "CancelledRouting")
    sidecar.write(directory, sidecar.Sidecar(temp_uid="current"))
    activity_store.record_alias("old", "middle")
    activity_store.record_alias("middle", "current")
    before = {p: p.read_bytes() for p in directory.iterdir()}

    async def run():
        jobs = background.Jobs(workers=1)
        monkeypatch.setattr(client.app.state.scan_runner, "jobs", jobs)
        loop = asyncio.get_running_loop()
        entered, preparing, closing_started = (asyncio.Event() for _ in range(3))
        release = threading.Event()
        queries = []
        original_connect = activity_store.open_async_connection

        def trace(sql):
            queries.append(sql)
            if len(queries) == 1:
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(5), "test did not release SQLite"

        def connect():
            conn = original_connect()
            conn.set_trace_callback(trace)
            return conn

        monkeypatch.setattr(activity_store, "open_async_connection", connect)
        original_resolve = jobs.store.resolve_alias

        async def resolve(album_id):
            preparing.set()
            return await original_resolve(album_id)

        monkeypatch.setattr(jobs.store, "resolve_alias", resolve)

        async def close():
            closing_started.set()
            await jobs.close()

        blocker = reading = closing = None
        try:
            if queued:
                blocker = asyncio.create_task(original_resolve("blocker"))
                await asyncio.wait_for(entered.wait(), 5)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=client.app),
                base_url="http://testserver",
                headers={"HX-Request": "true"},
            ) as browser:
                reading = asyncio.create_task(browser.post("/forget/old"))
                await asyncio.wait_for(preparing.wait(), 5)
                await asyncio.wait_for(entered.wait(), 5)
                reading.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await reading
                assert await asyncio.wait_for(jobs.io.run(lambda: "available"), 5) == "available"
                closing = asyncio.create_task(close())
                await asyncio.wait_for(closing_started.wait(), 5)
                assert not closing.done()
        finally:
            if reading is not None:
                reading.cancel()
            release.set()
            await asyncio.wait_for(closing if closing else jobs.close(), 5)
            await asyncio.gather(
                *(t for t in (blocker, reading) if t is not None), return_exceptions=True
            )
        assert not client.app.state.forgotten_paths
        assert not jobs.store._db._pending and jobs.store._db._connection is None
        if queued:
            assert all("'old'" not in sql for sql in queries), (
                "cancelled queued routing executed SQL"
            )
        else:
            assert sum("FROM album_aliases" in sql for sql in queries) == 3, (
                "executing walk was abandoned"
            )

    asyncio.run(run())
    assert {p: p.read_bytes() for p in directory.iterdir()} == before
