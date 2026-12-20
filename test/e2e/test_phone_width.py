"""The header and the Tracks heading row fit a phone-width screen (#710).

Both rows were `flex justify-between` with no wrap, so at 375px the Sync Bandcamp
button ran ~7px off the right edge and Show identifiers ~130px — the page scrolled
sideways. Whether a row wraps is decided by layout, which only a browser does;
`test_web.py` sees the same class list either way.

Scoped to the two rows rather than the whole page: the History field list (#708)
is not what this measures, and a whole-page assertion would be measuring it.
"""

from __future__ import annotations

import os
from typing import Any

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_E2E") != "1", reason="e2e disabled (set RUN_E2E=1)"
)
playwright_sync = pytest.importorskip("playwright.sync_api")

# Has identifier columns, so the Tracks row carries Show identifiers and its
# summary — the widest thing that row holds.
ALBUM_ID = "demo-rel-rural-juror"

ROWS = ("header > div", "#album-track-view > div:first-child")

# The right edge of the furthest-reaching visible element in each row.
_RIGHT_EDGES = """(rows) => rows.map(sel => {
    const row = document.querySelector(sel);
    return Math.max(...[row, ...row.querySelectorAll('*')]
        .filter(e => e.checkVisibility())
        .map(e => e.getBoundingClientRect().right));
})"""


def _tops(page, selectors: list[str]) -> list[float]:
    tops = []
    for sel in selectors:
        box = page.locator(sel).bounding_box()
        assert box, sel
        tops.append(box["y"] + box["height"] / 2)
    return tops


def test_header_and_tracks_heading_fit_a_phone(browser_factory, demo_server: str) -> None:
    browser = browser_factory("chromium")
    page = browser.new_page(viewport={"width": 375, "height": 812})
    page.goto(f"{demo_server}/album/{ALBUM_ID}")
    page.wait_for_load_state("networkidle")
    page.locator("label:has-text('Show identifiers')").wait_for(timeout=10_000)

    width = page.evaluate("document.documentElement.clientWidth")
    for sel, right in zip(ROWS, page.evaluate(_RIGHT_EDGES, list(ROWS)), strict=True):
        assert right <= width, f"{sel} reaches {right}px on a {width}px screen"

    page.context.close()


def test_from_sm_up_each_row_stays_on_one_line(browser_factory, demo_server: str) -> None:
    """Wrapping is for phones: from `sm` up the nav sits beside the logo, and
    Show identifiers beside Edit track assignments, as before #710.

    At `sm` itself because that is where it can go wrong. A plain `flex-wrap`
    on the Tracks row wraps at 640 and 768 too — flex wraps on an item's
    max-content width, long before anything overflows — while every wider
    screen still looks right."""
    browser = browser_factory("chromium")
    page = browser.new_page(viewport={"width": 640, "height": 900})
    page.goto(f"{demo_server}/album/{ALBUM_ID}")
    page.wait_for_load_state("networkidle")
    page.locator("label:has-text('Show identifiers')").wait_for(timeout=10_000)

    logo, nav = _tops(page, ["header a[href='/']", "header nav"])
    assert abs(logo - nav) < 2, "the nav dropped below the logo"
    edit, label = _tops(
        page,
        [
            "#album-track-view button[aria-label='Edit track assignments']",
            "label:has-text('Show identifiers')",
        ],
    )
    assert abs(edit - label) < 2, "Show identifiers dropped below the heading"

    page.context.close()


# Each potential download's title, and the top of its Download button.
_PENDING_TITLES = """cards => cards.map(card => {
    const title = card.querySelector('.font-semibold');
    const button = [...card.querySelectorAll('button')]
        .find(b => b.textContent.trim() === 'Download');
    const t = title.getBoundingClientRect(), b = button.getBoundingClientRect();
    return {text: title.textContent, scroll: title.scrollWidth, client: title.clientWidth,
            titleMid: t.top + t.height / 2, buttonMid: b.top + b.height / 2};
})"""


def _pending_cards(browser, demo_server: str, width: int, htmx_complete) -> list[dict[str, Any]]:
    page = browser.new_page(viewport={"width": width, "height": 900})
    page.goto(f"{demo_server}/")
    playwright_sync.expect(page.locator("#task-list")).not_to_contain_text("Loading…")
    cards = page.locator("#potential-download-group .pending-card")
    if not cards.count():
        # Loading the inbox can start reconciliation after the first status
        # poll. Let the next poll update the Sync button before clicking it.
        with htmx_complete(page, "app-status"):
            pass
        with page.expect_response(f"{demo_server}/sync") as sync:
            page.get_by_role("button", name="Sync Bandcamp").click()
        assert sync.value.status == 200
    playwright_sync.expect(cards).to_have_count(3, timeout=20_000)
    found: list[dict[str, Any]] = cards.evaluate_all(_PENDING_TITLES)
    page.context.close()
    return found


def test_potential_download_titles_are_whole_on_a_phone(
    browser_factory, demo_server: str, htmx_complete
) -> None:
    """At 375px the Download and Don't download buttons shared the title's row
    and left it a few characters: "Autoba…" (#1230). On a phone they go under
    the title, which keeps the card's width."""
    browser = browser_factory("chromium")
    for card in _pending_cards(browser, demo_server, 375, htmx_complete):
        assert card["scroll"] <= card["client"], f"{card['text']!r} is cut short"


def test_from_sm_up_potential_download_buttons_stay_beside_the_title(
    browser_factory, demo_server: str, htmx_complete
) -> None:
    """From `sm` up there is room for both, and the buttons stay on the title's
    row, as before #1230."""
    browser = browser_factory("chromium")
    for width in (640, 1280):
        for card in _pending_cards(browser, demo_server, width, htmx_complete):
            assert abs(card["buttonMid"] - card["titleMid"]) < 12, (
                f"at {width}px the buttons left {card['text']!r}'s row"
            )
