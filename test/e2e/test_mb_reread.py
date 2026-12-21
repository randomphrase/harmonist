"""The "read again" control in the album panel actually fires (#127).

This is the #40 bug class, and the Python suite structurally cannot see it: it
asserts the right `hx-get` came back in the markup, which was also true of the
buttons in #40 that silently did nothing. Whether a click produces a *request*,
and whether the response lands in the panel rather than nowhere, is only
observable in a browser.

The stakes are specific here. The control is the escape hatch out of a stale
cached comparison (review-gate item 5). A dead one leaves the user with no way
to force a fresh read short of a re-tag — and it would look completely fine.
"""

from __future__ import annotations

import os

import pytest

# Opt-in like every other module here: `make check` stays browser-free.
pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_E2E") != "1", reason="e2e disabled (set RUN_E2E=1)"
)
playwright_sync = pytest.importorskip("playwright.sync_api")

ALBUM = "demo-rel-dingoes"

#: The MusicBrainz row's value, named by the one thing that distinguishes it from
#: the Cover Art Archive row beside it (#436): what its hover says it is about.
#: A bare `dd[title]` matched both and failed Playwright's strict mode.
_MB_VALUE = 'dd[title^="MusicBrainz release last read"]'


def test_read_again_issues_a_compare_request_and_refills_the_panel(
    browser_factory, demo_server: str, htmx_ready
) -> None:
    """Click it and a `reread=1` request must actually go out, then land."""
    browser = browser_factory("chromium")
    page = browser.new_page()

    requests: list[str] = []
    page.on("request", lambda r: requests.append(r.url))

    page.goto(f"{demo_server}/album/{ALBUM}")
    # The control ships with the page once anything has read this release
    # (#355), and arrives with the /compare fetch on the very first view.
    button = page.locator("#album-tags").get_by_role(
        "button", name="Read this release from MusicBrainz again"
    )
    # Either way, click once the page's own comparison has landed, so there
    # are fields to mark and the swap below can be told apart from it. A
    # click while that comparison is in flight is test_mb_reread_race.py's
    # case (#775).
    fields = page.locator(f"#compare-{ALBUM} .tag-fields")
    fields.wait_for(timeout=10_000)
    fields.evaluate("el => { el.dataset.before = '' }")

    assert not [u for u in requests if "reread=1" in u], "nothing forced yet"

    with page.expect_response(lambda r: "reread=1" in r.url, timeout=10_000) as got:
        htmx_ready(button).click()
    assert got.value.ok

    # ...and the response was SWAPPED IN, not merely received: the fields
    # marked above must be replaced. One response, several destinations
    # (#328, #355), and a mis-targeted swap would leave any of them behind:
    # the comparison itself lands in the Tags section in-band, while the
    # update section and the panel's Checked date land out-of-band.
    page.wait_for_selector(f"#compare-{ALBUM} .tag-fields:not([data-before])", timeout=10_000)
    assert page.locator(f"#album-update-{ALBUM} .album-update__legend").is_visible()
    # `dd[title]` is the VALUE. Since #358 the row holds a second <dd> for
    # the re-read control, in the grid's third column, and a bare `dd` here
    # matches both — and since #436 the block holds a Cover Art Archive date
    # with a title of its own, so the title has to name WHICH service.
    assert page.locator(f"#album-checked-{ALBUM} {_MB_VALUE}").is_visible()

    # Both service controls must survive each other's section swaps.
    caa = page.locator("#album-artwork header").get_by_role(
        "button", name="Ask the Cover Art Archive about this release again"
    )
    with page.expect_response(lambda r: "/artwork?reread=1" in r.url) as art:
        htmx_ready(caa).click()
    assert art.value.ok
    playwright_sync.expect(caa).to_be_enabled()
    with page.expect_response(lambda r: "/compare?reread=1" in r.url) as mb:
        htmx_ready(button).click()
    assert mb.value.ok
    playwright_sync.expect(button).to_be_enabled()
    playwright_sync.expect(caa).to_be_visible()
    playwright_sync.expect(page.locator("#album-tracks .tracklist")).to_be_visible()

    page.context.close()


def test_the_panel_reports_when_it_last_read_musicbrainz(browser_factory, demo_server: str) -> None:
    """The other half of the escape hatch: the user has to be able to SEE that
    what they are looking at may be old, or they never think to force a read."""
    browser = browser_factory("chromium")
    page = browser.new_page()

    page.goto(f"{demo_server}/album/{ALBUM}")
    when = page.locator(f"#album-checked-{ALBUM} {_MB_VALUE}")
    when.wait_for(timeout=10_000)

    # The elapsed time itself is the wrong thing to assert on: `ago` renders
    # a read seconds old as "just now", so a demo server that has only just
    # fetched says nothing containing "ago". What must hold on every run is
    # that the value states WHICH read it is reporting — that is the claim
    # the user checks a stale comparison against.
    #
    # `.first`: the block lists several dates, and this row is the first of
    # them (#355 put it there, #436 gave the archive one of its own below).
    assert page.locator(f"#album-checked-{ALBUM} dt").first.text_content() == "MB checked"
    assert "MusicBrainz release last read" in (when.get_attribute("title") or "")
    assert (when.text_content() or "").strip()

    page.context.close()
