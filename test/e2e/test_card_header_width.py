"""An Inbox card's link badges leave room for its title at phone width (#1229).

`_album_header.html` puts the MusicBrainz / store badges beside the cover and
title. Their wrapper never shrank, so at 375px the badge row kept its full width,
the title column (`min-w-0`) was squeezed to nothing and the badges ran over the
cover. Whether a flex item gives way is decided by layout, which only a browser
does; `test_web.py` sees the same class list either way.

Every card with badges is measured, not only Needs Linking's: each state's card
draws its header through the same partial.
"""

from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_E2E") != "1", reason="e2e disabled (set RUN_E2E=1)"
)
playwright_sync = pytest.importorskip("playwright.sync_api")

# Each visible card's header: the title heading, the cover beside it, and the
# boxes of every visible badge control. The header row is the title column's
# grandparent; whatever else it holds besides the cover-and-title block is the
# badge wrapper.
_HEADERS = """() => {
    const box = e => {
        const r = e.getBoundingClientRect();
        return {left: r.left, right: r.right, top: r.top, bottom: r.bottom,
                width: r.width, height: r.height};
    };
    return [...document.querySelectorAll('[id^="task-"]')]
        .filter(card => card.checkVisibility())
        .map(card => {
            const title = card.querySelector('h3:has(> a[href^="/album/"])');
            if (!title) return null;
            const left = title.parentElement.parentElement;
            const row = left.parentElement;
            const badges = [...row.children].filter(c => c !== left)
                .flatMap(w => [...w.querySelectorAll('a, button')])
                .filter(e => e.checkVisibility());
            return {id: card.id, title: box(title), cover: box(left.firstElementChild),
                    row: box(row), badges: badges.map(box)};
        })
        .filter(h => h && h.badges.length);
}"""


def _overlap(a: dict[str, float], b: dict[str, float]) -> bool:
    return (
        a["left"] < b["right"] - 1
        and b["left"] < a["right"] - 1
        and a["top"] < b["bottom"] - 1
        and b["top"] < a["bottom"] - 1
    )


def _headers(browser_factory, server: str, width: int) -> list[dict]:
    browser = browser_factory("chromium")
    page = browser.new_page(viewport={"width": width, "height": 900})
    page.goto(server)
    page.locator('[id^="task-"] h3 a[href^="/album/"]').first.wait_for(timeout=10_000)
    headers = page.evaluate(_HEADERS)
    page.context.close()
    # The demo Inbox has badged cards in Needs MBID (a store badge) and Needs
    # Linking (both badges and their controls); finding none would pass vacuously.
    assert len(headers) >= 2, headers
    return headers


def test_badges_leave_the_title_its_room_on_a_phone(browser_factory, demo_server: str) -> None:
    for h in _headers(browser_factory, demo_server, 375):
        assert h["title"]["width"] >= 150, f"{h['id']}: title squeezed to {h['title']['width']}px"
        for b in h["badges"]:
            assert not _overlap(b, h["title"]), f"{h['id']}: a badge covers the title"
            assert not _overlap(b, h["cover"]), f"{h['id']}: a badge covers the cover"
            assert b["right"] <= 375, f"{h['id']}: a badge reaches {b['right']}px"


def test_from_sm_up_badges_stay_beside_the_title(browser_factory, demo_server: str) -> None:
    """Wider screens keep the layout from before #1229: badges top-right, on
    the cover's row, to the right of the title."""
    for h in _headers(browser_factory, demo_server, 1280):
        for b in h["badges"]:
            assert b["top"] < h["cover"]["bottom"], f"{h['id']}: a badge dropped below the cover"
            assert b["left"] >= h["title"]["right"], f"{h['id']}: a badge sits under the title"
