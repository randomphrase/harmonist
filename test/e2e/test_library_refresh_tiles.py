"""The Library's grid behind the Inbox while an update is applied, in a browser.

The Library lists albums newest tagged first, and its page was redrawn on every
`tasks-changed`, shown or not (#1242). So each album a bulk Apply writes jumped
to the top of a Library nobody was looking at. To move one tile up, the morph
takes every tile it passes out of the page and puts it back: a new node to
anything watching the page, a session recorder among them, and a cover drawn
again. A Safari session that had shown the Library asked for those covers again
after every redraw. The rung pytest can't reach: which elements a swap keeps.

Opt-in: requires playwright and RUN_E2E=1. Run via `make e2e`."""

from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_E2E") != "1", reason="e2e disabled (set RUN_E2E=1)"
)
pw = pytest.importorskip("playwright.sync_api")

#: Albums with an update on the server, as in `test_inbox_bulk_apply`.
ALBUMS = ("demo-rel-blues-brothers", "demo-rel-barryjive", "demo-rel-sex-bob-omb")

# Every tile's cover image as it is now, and which of them the page takes out
# and puts back from here on, by the album its tile shows.
WATCH = """() => {
    const rows = document.getElementById('library-rows');
    const before = new Set(rows.querySelectorAll('img'));
    const moved = window.__reinserted = new Set();
    new MutationObserver(records => {
        for (const record of records) for (const node of record.addedNodes) {
            if (node.nodeType !== Node.ELEMENT_NODE) continue;
            const images = node.tagName === 'IMG' ? [node] : [...node.querySelectorAll('img')];
            for (const image of images) {
                if (before.has(image)) moved.add(image.closest('a[id^="lib-"]').id.slice(4));
            }
        }
    }).observe(rows, {childList: true, subtree: true});
}"""

# The value an Inbox card's checkbox sends for an album's tag update.
PICK = """album => document.querySelector(`[data-pick="tags:${album}"]`)?.value ?? null"""

# A hidden Library can finish a redraw independently of the Inbox and status polls.
LIBRARY_IDLE = """() => {
    const rows = document.getElementById('library-rows');
    const busy = '.htmx-request, .htmx-swapping, .htmx-settling';
    return rows && !rows.matches(busy) && !rows.querySelector(busy);
}"""


def test_a_hidden_library_keeps_its_tiles_while_an_update_is_applied(
    browser_factory, bulk_apply_server: str
) -> None:
    base = bulk_apply_server
    page = browser_factory("chromium").new_page(viewport={"width": 1280, "height": 900})
    nav = page.get_by_role("navigation", name="Main navigation")

    # Every level to the Inbox, and the albums looked at, so their updates
    # wait there to be applied.
    page.goto(f"{base}/settings")
    page.locator(
        '.update-routing__row[data-level="settings"] label:has(.update-routing__review)'
    ).click()
    with page.expect_response(lambda r: r.url.endswith("/settings") and r.request.method == "POST"):
        page.get_by_role("button", name="Save settings", exact=True).click()
    for album in ALBUMS:
        page.request.get(f"{base}/library/{album}/compare", headers={"HX-Request": "true"})

    # The Library looked at first, so its covers are loaded.
    page.goto(f"{base}/?tab=library")
    tiles = page.locator("#library-grid a[id^='lib-']")
    pw.expect(tiles.first).to_be_visible()
    order = tiles.evaluate_all("links => links.map(link => link.id.slice(4))")
    # The lowest of them, so the tiles above it have to make way when it
    # comes to the top.
    album = max((a for a in ALBUMS if a in order), key=order.index)
    assert order.index(album) >= 2, order

    nav.get_by_role("button", name="Inbox").click()
    card = page.locator(f"#task-{album}")
    pw.expect(card).to_be_visible()
    pick = card.locator(".update-pick").get_attribute("value")
    assert pick and pick.startswith(f"{album}:"), pick

    page.evaluate(WATCH)
    applied = page.request.post(
        f"{base}/updates/apply", form={"album": pick}, headers={"HX-Request": "true"}
    )
    assert applied.ok, applied.status
    # Written: its card leaves on the same `tasks-changed` that redraws the
    # Library, which would have asked for its page by then.
    pw.expect(card).to_have_count(0, timeout=30_000)
    page.wait_for_function(LIBRARY_IDLE)

    reinserted = sorted(page.evaluate("[...window.__reinserted]"))
    assert reinserted in ([], [album]), f"{len(reinserted)} tiles left the page: {reinserted}"

    # Nor when a sync, a reconcile or the artwork read finishes, which the
    # status bar announces with `library-refresh`: the Library is still behind.
    page.evaluate("document.body.dispatchEvent(new Event('library-refresh'))")
    page.wait_for_function(LIBRARY_IDLE)
    reinserted = sorted(page.evaluate("[...window.__reinserted]"))
    assert reinserted in ([], [album]), f"{len(reinserted)} tiles left the page: {reinserted}"

    # Shown again, the Library is up to date: the album written is first.
    nav.get_by_role("button", name="Library").click()
    pw.expect(tiles.first).to_have_id(f"lib-{album}")
    pw.expect(tiles).to_have_count(len(order))
    page.context.close()
