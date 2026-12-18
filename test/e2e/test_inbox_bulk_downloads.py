"""Potential downloads decided together, in a browser (#1221).

The rung pytest can't reach: whether ticking a card enables both of the
heading's buttons, each saying how many it will decide, and whether what a
press sends is the ticked cards a library search found nothing for, and
never the one it found an album for, whose box can't be ticked. And whether
the ones downloaded, which stay listed until the sync, leave the selection,
so one undone comes back unticked.

After a sync the demo has three potential downloads, one of them (Mouse Rat's)
beside the album the library search found for it.

Opt-in: requires playwright and RUN_E2E=1. Run via `make e2e`."""

from __future__ import annotations

import os
import re
from urllib.parse import parse_qs, urlsplit

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_E2E") != "1", reason="e2e disabled (set RUN_E2E=1)"
)
pw = pytest.importorskip("playwright.sync_api")


def test_ticked_potential_downloads_are_downloaded_together(
    browser_factory, demo_server: str
) -> None:
    page = browser_factory("chromium").new_page(viewport={"width": 1280, "height": 900})
    page.goto(f"{demo_server}/")
    page.get_by_role("button", name="Sync Bandcamp").click()
    group = page.locator("#potential-download-group")
    cards = group.locator(".pending-card")
    pw.expect(cards).to_have_count(3, timeout=20_000)
    tools = group.locator(".inbox-fold__tools")
    download = tools.get_by_role("button", name=re.compile(r"^Download"))
    decline = tools.get_by_role("button", name=re.compile(r"^Don't download"))
    every = tools.get_by_role("checkbox", name="All shown")
    found = cards.filter(has_text="Mouse Rat — The Awesome Album").locator(".update-pick")
    tickable = group.locator(".update-pick:enabled")

    # Nothing ticked: both buttons there, neither pressable. The card whose
    # album the search found can't be ticked.
    pw.expect(download).to_be_disabled()
    pw.expect(decline).to_be_disabled()
    pw.expect(found).to_be_disabled()
    pw.expect(tickable).to_have_count(2)

    # One ticked: both say so.
    tickable.first.check()
    pw.expect(download).to_be_enabled()
    pw.expect(download).to_have_text("Download 1 purchase")
    pw.expect(decline).to_be_enabled()
    pw.expect(decline).to_have_text("Don't download 1 purchase")

    # All shown ticks what can be ticked, and leaves the found one alone.
    every.check()
    pw.expect(download).to_have_text("Download 2 purchases")
    pw.expect(decline).to_have_text("Don't download 2 purchases")
    pw.expect(found).not_to_be_checked()

    ticked = tickable.evaluate_all("boxes => boxes.map(box => box.value)")
    with page.expect_request(
        lambda r: r.method == "POST" and urlsplit(r.url).path == "/pending/download"
    ) as press:
        download.click()
    sent = parse_qs(press.value.post_data or "")
    assert sorted(sent["purchase"]) == sorted(ticked)
    assert found.get_attribute("value") not in sent["purchase"]

    # Those two stay, to download on the next sync, and can't be ticked;
    # nothing is.
    chosen = cards.filter(has_text="Will download on the next sync")
    pw.expect(cards).to_have_count(3)
    pw.expect(chosen).to_have_count(2)
    pw.expect(tickable).to_have_count(0)
    pw.expect(download).to_be_disabled()
    pw.expect(download).to_have_text("Download")
    pw.expect(decline).to_be_disabled()

    # Undone, one is to decide again, and isn't ticked.
    chosen.first.get_by_role("button", name="Undo").click()
    pw.expect(chosen).to_have_count(1)
    pw.expect(tickable).to_have_count(1)
    pw.expect(tickable).not_to_be_checked()
    pw.expect(download).to_be_disabled()
    pw.expect(download).to_have_text("Download")
    page.context.close()
