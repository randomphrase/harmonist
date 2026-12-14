"""A failed database write restores the real checkbox and permits a retry.

Route tests cannot see HTMX's error event, checkbox rollback or its status flash.
The fault lives in SQLite, so this also exercises the real async write response.
"""

import os

import pytest
from test.e2e.conftest import _run_demo_server

from harmonist import demo

pytestmark = pytest.mark.skipif(os.environ.get("RUN_E2E") != "1", reason="e2e disabled")
pw = pytest.importorskip("playwright.sync_api")


@pytest.fixture
def bookmark_server(tmp_path):
    yield from _run_demo_server(tmp_path, app_module="test.e2e.bookmark_writes_app:app")


@pytest.mark.parametrize("kind", ["album", "artist"])
@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_ignore_failure_restores_checkbox_and_retry_saves(
    browser_factory, bookmark_server, htmx_ready, kind, engine
):
    base = bookmark_server
    artist = demo.MB_RELEASES["demo-rel-barryjive"]["artist-credit"][0]["artist"]["id"]
    path = "/album/demo-rel-dingoes" if kind == "album" else f"/artist/{artist}"
    page = browser_factory(engine).new_page()
    page.add_init_script("""window.bookmarkRequests = 0;
        document.addEventListener('htmx:beforeRequest', e => {
            if (e.detail.requestConfig.path.endsWith('/ignore-update')) {
                e.detail.xhr.addEventListener('loadend', () => window.bookmarkRequests++);
            }
        });""")
    page.goto(base + path)
    box = page.locator('input[hx-post$="/ignore-update"]')
    pw.expect(box).to_be_visible(timeout=20_000)
    pw.expect(box).not_to_be_checked()
    for count, (failed, checked) in enumerate(
        [(True, False), (False, True), (True, True), (False, False)], start=1
    ):
        response = page.request.post(
            f"{base}/_test/bookmark-store/{'failed' if failed else 'healthy'}",
            headers={"HX-Request": "true"},
        )
        assert response.ok
        if kind == "artist":
            page.locator("#artist-detail").evaluate("e => e.dataset.beforeRefresh = 'yes'")
        with page.expect_response(lambda r: r.url.endswith("/ignore-update")) as outcome:
            htmx_ready(box).click()
        assert outcome.value.status == (503 if failed else 200)
        page.wait_for_function("count => window.bookmarkRequests === count", arg=count)
        pw.expect(box).to_be_checked(checked=checked)
        pw.expect(box).to_be_enabled()
        pw.expect(page.locator("#harmonist-status")).to_contain_text(
            "Ignore not changed" if failed else "Ignored" if checked else "Listing updates again"
        )
        if kind == "artist" and not failed:
            # Success refreshes the artist page as well as its checkbox. Wait
            # for that response to be drawn, which drops a mark the server never
            # sent, before the next click; an OOB checkbox alone doesn't mean
            # the page refresh has finished.
            pw.expect(page.locator("#artist-detail[data-before-refresh]")).to_have_count(0)
    page.reload()
    pw.expect(box).to_be_visible()
    pw.expect(box).not_to_be_checked()
    page.context.close()
