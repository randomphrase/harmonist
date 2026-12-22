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
import re

import pytest
from test.e2e.conftest import _reset_demo_library

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_E2E") != "1", reason="e2e disabled (set RUN_E2E=1)"
)
playwright_sync = pytest.importorskip("playwright.sync_api")
expect = playwright_sync.expect

# The CSRF middleware wants this on every write, the test server's own included.
HTMX = {"HX-Request": "true"}


@pytest.fixture
def sync_inbox(browser_factory, sync_progress_server: str, htmx_complete):
    """Open the reset Inbox and let its initial reconciliation finish."""
    _reset_demo_library(sync_progress_server)
    page = browser_factory("chromium").new_page()
    page.goto(sync_progress_server)
    # The first /status can report idle before /tasks starts reconciliation.
    # Only a poll started after that Inbox render can tell us it is safe to sync.
    expect(page.locator("#task-list")).not_to_contain_text("Loading…")
    with htmx_complete(page, "app-status"):
        pass
    expect(page.locator("#app-status")).to_have_attribute("data-reconcile", "idle", timeout=15_000)
    return page, sync_progress_server


def test_a_sync_holds_only_its_own_sections_and_says_how_far_along_it_is(
    sync_inbox,
) -> None:
    page, base = sync_inbox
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


def test_potential_downloads_cannot_be_decided_in_bulk_during_a_sync(
    sync_inbox,
) -> None:
    """The heading's All shown and its two buttons sit outside the held cards.
    They must stay off for the whole sync, whether or not something was ticked
    before it began, and a selection made before it comes back after it."""
    page, base = sync_inbox
    # A sync lists the demo's potential downloads; the Inbox redraws as it ends.
    assert page.request.post(f"{base}/sync", headers=HTMX).ok
    group = page.locator("#potential-download-group")
    picks = group.locator(".update-pick:enabled")
    expect(picks.first).to_be_attached(timeout=15000)
    expect(page.locator("#harmonist-status")).not_to_contain_text("Syncing", timeout=15000)

    all_shown = group.locator(".update-group__all")
    download = group.locator(".update-group__apply[hx-post='/pending/download']")
    dont = group.locator(".update-group__apply[hx-post='/pending/skip']")
    # A selection made before the sync starts.
    pick = picks.first.get_attribute("data-pick")
    ticked = group.locator(f'.update-pick[data-pick="{pick}"]')
    ticked.check()
    expect(download).to_be_enabled()

    bulk: list[str] = []
    page.on(
        "request",
        lambda request: (
            bulk.append(request.url)
            if request.method == "POST" and re.search(r"/pending/(download|skip)$", request.url)
            else None
        ),
    )
    assert page.request.post(f"{base}/test/sync/hold", headers=HTMX).ok
    try:
        assert page.request.post(f"{base}/sync", headers=HTMX).ok
        expect(page.locator("#harmonist-status")).to_contain_text("2/7")
        for control in (all_shown, download, dont, ticked):
            expect(control).to_be_disabled()
        # Nothing ticked can be ticked, so neither button can be enabled.
        all_shown.click(force=True)
        expect(download).to_be_disabled()
        expect(dont).to_be_disabled()
    finally:
        assert page.request.post(f"{base}/test/sync/release", headers=HTMX).ok

    expect(page.locator("#harmonist-status")).not_to_contain_text("Syncing", timeout=15000)
    # Usable again, with the selection from before the sync.
    expect(all_shown).to_be_enabled()
    expect(ticked).to_be_checked()
    expect(download).to_be_enabled()
    assert bulk == [], "a bulk decision was sent during the sync"
