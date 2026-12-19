"""The Inbox during a sync (#1260).

The Inbox used to dim and lock itself for the whole of a sync, and the status
bar let one album's write hide the sync. Now the sync owns only what it works
on, the purchases, and says how far along it is. The Python suite can render
the held sections, but not whether the status poll redraws the Inbox as a sync
starts and ends, whether a card outside them can really be used meanwhile, or
what the bar shows: that is the browser's.

On a server of its own (`sync_progress_server`), whose sync a test can hold
partway (`sync_progress_app`).
"""

from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_E2E") != "1", reason="e2e disabled (set RUN_E2E=1)"
)
playwright_sync = pytest.importorskip("playwright.sync_api")
expect = playwright_sync.expect

# The CSRF middleware wants this on every write, the test server's own included.
HTMX = {"HX-Request": "true"}


def test_a_sync_holds_only_its_own_sections_and_says_how_far_along_it_is(
    browser_factory, sync_progress_server: str
) -> None:
    base = sync_progress_server
    page = browser_factory("chromium").new_page()
    page.goto(base)
    linking = page.locator("#group-NEEDS_SYNC .grid").first
    expect(linking).to_be_attached()
    expect(linking).not_to_have_attribute("inert", "")

    assert page.request.post(f"{base}/test/sync/hold", headers=HTMX).ok
    try:
        assert page.request.post(f"{base}/sync", headers=HTMX).ok

        # The bar says which purchase the sync is on, and of how many.
        status = page.locator("#harmonist-status")
        expect(status).to_contain_text("Syncing")
        expect(status).to_contain_text("2/7 · Held Band / Held Album")

        # The status poll redraws the Inbox as the sync starts: Needs Linking
        # is the sync's, and waits for it.
        expect(linking).to_have_attribute("inert", "")

        # A card outside the sync's sections can still be used: its search
        # reaches the server while the sync runs.
        card = page.locator("#group-NEEDS_MBID [id^='task-']").first
        card.get_by_text("By name").click(timeout=2000)
        search = card.locator("form[hx-post$='/search'] button[type=submit]")
        with page.expect_request("**/manual/*/search", timeout=5000) as request:
            search.click(timeout=2000)
        assert request.value.method == "POST"
        expect(status).to_contain_text("Syncing")  # still the same sync
    finally:
        assert page.request.post(f"{base}/test/sync/release", headers=HTMX).ok

    # ...and redraws it as the sync ends: whatever Needs Linking still holds
    # can be acted on again.
    expect(page.locator("#harmonist-status")).not_to_contain_text("Syncing", timeout=15000)
    expect(page.locator("#group-NEEDS_SYNC .grid[inert]")).to_have_count(0)
