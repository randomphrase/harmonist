"""Album outcomes must leave local status capacity available (#1173)."""

import asyncio
import json

import httpx
import pytest
from starlette.requests import Request
from starlette.responses import Response

from harmonist import activity_store, retag, scanner, sidecar
from harmonist.activity import Level
from harmonist.models import Sidecar
from harmonist.web import main
from test.test_async_recording import HeldIO
from test.test_web import _make_album, cfg

__all__ = ["cfg"]


def test_recorded_album_responses_leave_local_status_free_and_use_current_identity(
    cfg, monkeypatch
):
    app = main.create_app(cfg)
    jobs = app.state.scan_runner.jobs
    folders = [_make_album(cfg, name) for name in ("First", "Second")]
    for index, folder in enumerate(folders):
        sidecar.write(folder, Sidecar(temp_uid=f"before-{index}"))
    albums = scanner.scan(cfg.paths.music_dir)
    current = {folder: f"release-{index}" for index, folder in enumerate(folders)}
    for folder, mbid in current.items():
        sidecar.write(folder, Sidecar(mb_release_id=mbid))
    assert all(album.id != current[album.path] for album in albums)

    async def run():
        jobs.attach_loop()
        held = {album.path: HeldIO(main._live_album_ref) for album in albums}
        monkeypatch.setattr(main, "_live_album_ref", lambda album: held[album.path](album))
        request = Request({"type": "http", "app": app})
        with activity_store.action() as action_id:
            responses = [
                asyncio.create_task(
                    main._flash_response_async(
                        request,
                        "Matched",
                        "reviewed release",
                        album=album,
                        level=Level.WARNING,
                        tasks_changed=False,
                        status_code=409,
                        extra_triggers={"review-finished": True},
                        oob="<aside>Reviewed</aside>",
                    )
                )
                for album in albums
            ]
        try:
            await asyncio.gather(*(read.reached() for read in held.values()))
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
            ) as browser:
                status = await asyncio.wait_for(browser.get("/debug/memory"), 1)
                assert status.status_code == 200
                assert "rss_mb" in status.json()
            for read in held.values():
                read.release.set()
            completed = await asyncio.wait_for(asyncio.gather(*responses), 5)
        finally:
            for read in held.values():
                read.release.set()
            await asyncio.gather(*responses, return_exceptions=True)
            await jobs.close()
        for album, response in zip(albums, completed, strict=True):
            assert response.status_code == 409
            assert bytes(response.body).endswith(b"<aside>Reviewed</aside>")
            assert json.loads(response.headers["HX-Trigger"]) == {
                "harmonist-status": {
                    "verb": "Matched",
                    "details": "reviewed release",
                    "level": "warning",
                    "album": album.label,
                },
                "review-finished": True,
            }
            assert len(held[album.path].on_loop) == 1
        recorded = [
            e for e in activity_store.recent(20) if e.message == "Matched — reviewed release"
        ]
        assert {e.album_id for e in recorded} == set(current.values())
        assert len(recorded) == 2
        assert all(e.action_id == action_id for e in recorded)

    asyncio.run(run())


def test_stale_retag_identity_reads_leave_local_status_free(cfg, monkeypatch):
    app = main.create_app(cfg)
    jobs = app.state.scan_runner.jobs
    for index, name in enumerate(("First", "Second")):
        folder = _make_album(cfg, name)
        sidecar.write(folder, Sidecar(mb_release_id=f"release-{index}"))
    albums = scanner.scan(cfg.paths.music_dir)

    async def changed(*args, **kwargs):
        raise retag.ConfirmationChanged("the reviewed release changed")

    monkeypatch.setattr(retag, "prepare_tagging_async", changed)

    async def run():
        jobs.attach_loop()
        held = {album.path: HeldIO(main._retagged_trigger) for album in albums}
        monkeypatch.setattr(main, "_retagged_trigger", lambda album: held[album.path](album))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
            headers={"HX-Request": "true"},
        ) as browser:
            responses = [
                asyncio.create_task(browser.post(f"/retag/{album.id}")) for album in albums
            ]
            try:
                await asyncio.gather(*(read.reached() for read in held.values()))
                status = await asyncio.wait_for(browser.get("/debug/memory"), 1)
                assert status.status_code == 200
                for read in held.values():
                    read.release.set()
                completed = await asyncio.wait_for(asyncio.gather(*responses), 5)
            finally:
                for read in held.values():
                    read.release.set()
                await asyncio.gather(*responses, return_exceptions=True)
                await jobs.close()
        for album, response in zip(albums, completed, strict=True):
            assert response.status_code == 200
            triggers = json.loads(response.headers["HX-Trigger"])
            assert triggers["album-retagged"] == {"album_id": album.id}
            assert triggers["harmonist-status"]["verb"] == "Not re-tagged"

    asyncio.run(run())


@pytest.mark.parametrize("response_kind", ["async", "sync", "accepted", "refused"])
def test_unrecorded_album_responses_render_without_reading_the_library(
    cfg, monkeypatch, response_kind
):
    app = main.create_app(cfg)
    _make_album(cfg, "Album")
    album = scanner.scan(cfg.paths.music_dir)[0]
    jobs = app.state.scan_runner.jobs
    reads = []

    def identity(current):
        reads.append(current)
        return current.id, current.label

    monkeypatch.setattr(main, "_live_album_ref", identity)

    async def run():
        jobs.attach_loop()
        request = Request({"type": "http", "app": app})

        async def start(folders, write):
            assert tuple(folders) == album.folders
            return "Already writing" if response_kind == "refused" else None

        async def write():
            raise AssertionError("this test only renders the admission response")

        monkeypatch.setattr(jobs, "start_write_async", start)
        response: Response
        try:
            if response_kind == "async":
                response = await main._flash_response_async(
                    request, "Matching", album=album, record_activity=False
                )
            elif response_kind == "sync":
                response = main._flash_response("Matching", album=album, record_activity=False)
            else:
                response = await main._accept_album_write_async(request, album, "Matching", write)
        finally:
            await jobs.close()
        triggers = json.loads(response.headers["HX-Trigger"])
        assert triggers["harmonist-status"]["album"] == album.label
        assert triggers["harmonist-status"]["verb"] == (
            "Not started" if response_kind == "refused" else "Matching"
        )
        if response_kind == "accepted":
            assert triggers["album-write-accepted"] == {"album_id": album.id}
        assert reads == [], "a display-only response read the album's sidecar"
        assert not any(e.message.startswith("Matching") for e in activity_store.recent(20))

    asyncio.run(run())
