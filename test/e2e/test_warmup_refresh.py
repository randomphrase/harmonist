"""Count the Library requests caused by real warm-up results across polls (#1341)."""

import asyncio
import os
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from test.test_gardener import _release, _store, _tagged
from test.test_web import cfg

from harmonist import gardener
from harmonist.web.main import create_app

__all__ = ["cfg"]
pytestmark = pytest.mark.skipif(os.environ.get("RUN_E2E") != "1", reason="e2e disabled")
pw = pytest.importorskip("playwright.sync_api")


def test_warm_up_refreshes_the_grid_once_across_several_polls(
    browser_factory, htmx_complete, cfg, monkeypatch
):
    cfg.paths.config_dir.mkdir()
    app = create_app(cfg)
    for name in ("one", "two", "three"):
        _tagged(cfg.paths.music_dir, _release(mbid=name), name=name)
        _store(_release("Changed", mbid=name))

    # Let exactly one changed album through between polls.
    paused, resume = asyncio.Event(), asyncio.Event()
    refresh = gardener._refresh_cached_album

    async def pause(*args):
        paused.set()
        await asyncio.wait_for(resume.wait(), 10)
        resume.clear()
        return await refresh(*args)

    async def advance(last=False):
        paused.clear()
        resume.set()
        jobs = app.state.scan_runner.jobs
        await asyncio.wait_for(jobs.wait_idle() if last else paused.wait(), 5)

    monkeypatch.setattr(gardener, "_refresh_cached_album", pause)
    page = browser_factory().new_page()
    requests = []

    with TestClient(app, headers={"HX-Request": "true"}) as client:
        client.portal.call(asyncio.wait_for, paused.wait(), 5)
        client.headers.pop("hx-request")

        def forward(route):
            url = urlsplit(route.request.url)
            if url.path == "/library":
                requests.append(url.query)
            response = client.get(route.request.url, headers=route.request.headers)
            route.fulfill(
                status=response.status_code, headers=dict(response.headers), body=response.content
            )

        page.route("http://127.0.0.1/**", forward)
        page.goto("http://127.0.0.1/?tab=library")
        pw.expect(page.locator("#library-grid a[id^=lib-]")).to_have_count(3)
        badges = page.locator("#library-grid .sev--identity")
        pw.expect(badges).to_have_count(0)
        for _ in range(2):
            client.portal.call(advance)
            with htmx_complete(page, "app-status"):
                pass
        with htmx_complete(page, "library-rows"):
            client.portal.call(advance, True)
        pw.expect(badges).to_have_count(3)
        assert len(requests) == 1
        page.context.close()
