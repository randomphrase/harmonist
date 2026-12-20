"""Only the album's explicit AcoustID control may request a lookup."""

import os
import re
from ctypes.util import find_library

import pytest
from test.e2e.conftest import _run_demo_server

pytestmark = pytest.mark.skipif(os.environ.get("RUN_E2E") != "1", reason="e2e disabled")
playwright_sync = pytest.importorskip("playwright.sync_api")


@pytest.fixture
def audio_server(tmp_path):
    yield from _run_demo_server(
        tmp_path,
        app_module="test.e2e.acoustid_app:app",
        config_toml='[acoustid]\nuser_key="simulated"\napp_key="simulated"\n',
    )


def test_only_explicit_checks_send_fingerprints(browser_factory, audio_server, htmx_ready):
    page = browser_factory("chromium").new_page()
    posts = []
    page.on(
        "request",
        lambda r: (
            posts.append(r.url) if r.method == "POST" and r.url.endswith("/acoustid") else None
        ),
    )
    page.goto(f"{audio_server}/album/demo-rel-dingoes")
    section = page.locator("#album-acoustid")
    page.locator("#album-tracks .tracklist").wait_for()
    check = section.get_by_role("button", name="Check audio", exact=True)
    htmx_ready(check).click()
    expect = playwright_sync.expect
    table = section.get_by_role("table")
    expect(table).to_be_visible()
    expect(section.locator("summary")).to_have_count(0)
    expect(section).to_contain_text("AcoustID lists the assigned recording for 2 of 3 files.")
    expect(table.get_by_role("columnheader")).to_have_text(
        [
            "Local track",
            "Linked by AcoustID",
            "Expected on MusicBrainz",
        ]
    )
    expect(section.locator("tbody")).to_have_count(3)
    expect(section.locator(".audio-score").first).to_contain_text("0.983")
    changed = section.locator(".audio-different")
    expect(changed).to_have_count(1)
    local = changed.locator(".audio-track")
    linked = changed.locator(".audio-detected")
    expected = changed.locator(".audio-expected")
    expect(local).to_contain_text("02 Hellmouth Lullaby")
    expect(linked.get_by_role("link", name="Hellmouth Lullaby (live)")).to_be_visible()
    expect(expected.get_by_role("link", name="Hellmouth Lullaby", exact=True)).to_be_visible()
    assert local.bounding_box()["x"] < linked.bounding_box()["x"] < expected.bounding_box()["x"]
    if find_library("chromaprint"):
        expect(section.get_by_role("img", name=re.compile("Local fingerprint"))).to_have_count(3)
    identifiers = section.get_by_label("Show identifiers")
    assert not re.search(r"[a-f0-9]{8}…", section.inner_text())
    identifiers.check()
    for cell in (".audio-expected", ".audio-recording", ".audio-score"):
        link = changed.locator(f"{cell} .audio-uuid")
        expect(link).to_be_visible()
        assert link.inner_text() == link.get_attribute("title")[:8] + "…"
    page.set_viewport_size({"width": 390, "height": 820})
    assert section.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert local.bounding_box()["y"] < linked.bounding_box()["y"]
    assert linked.bounding_box()["x"] < expected.bounding_box()["x"]
    identifiers.uncheck()
    expect(expected.locator(".audio-uuid")).to_be_hidden()
    page.set_viewport_size({"width": 1200, "height": 860})
    assert len(posts) == 1
    page.reload()
    page.locator("#album-tracks .tracklist").wait_for()
    refresh = section.get_by_role("button", name="Check audio again with AcoustID")
    htmx_ready(refresh).wait_for()
    expect(table).to_be_visible()
    # Hold a passive read after the MB refresh. A real click should take
    # precedence even if a slow file server hasn't returned the cache yet.
    held = []

    def hold_cache(route):
        if route.request.method == "GET":
            held.append(route)
        else:
            route.continue_()

    page.route("**/acoustid", hold_cache)
    with page.expect_request(lambda r: r.method == "GET" and r.url.endswith("/acoustid")):
        htmx_ready(page.locator(".mb-reread").first).click()
    playwright_sync.expect(refresh).to_be_visible()
    assert len(posts) == 1
    with page.expect_response(
        lambda r: r.request.method == "POST" and r.url.endswith("/acoustid")
    ) as refresh_response:
        htmx_ready(refresh).click()
    assert refresh_response.value.ok
    expect(section.get_by_role("alert")).to_contain_text("Showing the result from")
    expect(changed.get_by_role("link", name="Hellmouth Lullaby (live)")).to_be_visible()
    expect(table).to_be_visible()
    assert len(held) == 1
    held.pop().continue_()
    assert len(posts) == 2
    page.context.close()
