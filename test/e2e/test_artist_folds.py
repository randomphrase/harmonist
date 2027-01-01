"""The artist page's sections fold as the album page's do (#1438).

They share its heading and script, so what only a browser can say here is what
the artist page adds: it redraws itself, whole or in part, and no redraw may
open or close a section its reader has set.
"""

import os
import re

import pytest

from harmonist import demo

pytestmark = pytest.mark.skipif(os.environ.get("RUN_E2E") != "1", reason="e2e disabled")
pw = pytest.importorskip("playwright.sync_api")

#: Identified and never read, and MusicBrainz has four fields their NFO doesn't.
BARRY = demo.MB_RELEASES["demo-rel-barryjive"]["artist-credit"][0]["artist"]["id"]


@pytest.fixture
def sections_open():
    """As a new reader meets the page."""
    return False


def _open(page):
    return page.locator(".album-fold[data-fold][open]").evaluate_all(
        "folds => folds.map(f => f.dataset.fold)"
    )


def _heading(page, name):
    return page.locator(f'[data-fold="{name}"] > summary h2')


def _redraw(page):
    """The page's own background refresh, seen through to the end."""
    detail = page.locator("#artist-detail")
    detail.evaluate("e => e.dataset.beforeRedraw = '1'")
    page.evaluate("htmx.trigger(document.body, 'tasks-changed')")
    pw.expect(page.locator("#artist-detail[data-before-redraw]")).to_have_count(0)


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_sections_open_for_a_finding_and_otherwise_stay_as_left(
    browser_factory, reset_public_demo_server, engine
):
    page = browser_factory(engine).new_page(viewport={"width": 1280, "height": 900})
    expect = pw.expect
    held: list = []
    # Only the first: the album page below has a read of its own, and closing
    # the browser waits for good on one that's never let go.
    page.route(re.compile(r"[?&]check=1"), lambda route: held.append(route), times=1)
    with page.expect_request(re.compile(r"[?&]check=1")):
        page.goto(f"{reset_public_demo_server}/artist/{BARRY}")
    info = page.locator('[data-fold="artist-info"]')
    digest = info.locator("> summary .album-fold__digest")
    # Nothing is known to differ until the read behind the page answers.
    expect(digest).to_have_text(re.compile(r"^\d+ fields$"))
    expect(page.locator("#artist-checked")).to_be_visible()
    assert _open(page) == ["artist-albums"]
    held[0].continue_()
    expect(digest).to_have_text("4 of 8 fields differ")
    expect(info).to_have_js_property("open", True)
    assert _open(page) == ["artist-info", "artist-albums"]

    # A heading works from the keyboard. Once folded or opened by hand, a
    # section stays that way through each way the page redraws itself: its
    # background refresh, and the finder opening and closing.
    _heading(page, "artist-info").click()
    _heading(page, "artist-albums").click()
    page.locator('[data-fold="artist-history"] > summary').press("Enter")
    left = ["artist-history"]
    assert _open(page) == left
    expect(digest).to_be_visible()
    expect(page.locator("#artist-reread")).to_be_visible()
    _redraw(page)
    assert _open(page) == left
    page.get_by_role("link", name=re.compile("Change the MusicBrainz artist")).click()
    finder = page.locator("#artist-find")
    expect(finder).to_be_visible()
    assert _open(page) == left
    finder.get_by_role("link", name="Cancel").click()
    expect(finder).to_have_count(0)
    assert _open(page) == left

    # The next visit opens the finding again, and has the rest as left. Applying
    # it loads the page anew, with nothing found and every section as left. The
    # answer refreshes the page in place too, and that can be drawn first.
    page.reload()
    expect(info).to_have_js_property("open", True)
    assert _open(page) == ["artist-info", "artist-history"]
    with page.expect_navigation():
        page.get_by_role("button", name="Apply updates").click()
    expect(digest).to_have_text(re.compile(r"^\d+ fields$"))
    assert _open(page) == ["artist-history"]

    # An album's sections are remembered apart from these.
    page.goto(f"{reset_public_demo_server}/album/demo-rel-barryjive")
    expect(_heading(page, "history")).to_be_visible()
    assert "history" not in _open(page)
    assert "tracks" in _open(page)
    page.context.close()


def test_a_section_put_in_anothers_place_is_as_that_one_was(
    browser_factory, reset_public_demo_server
):
    """The read behind the page draws Artist info as a new element, with a
    finding this time. Folded away meanwhile, it stays so."""
    page = browser_factory("chromium").new_page(viewport={"width": 1280, "height": 900})
    held: list = []
    page.route(re.compile(r"[?&]check=1"), lambda route: held.append(route), times=1)
    with page.expect_request(re.compile(r"[?&]check=1")):
        page.goto(f"{reset_public_demo_server}/artist/{BARRY}")
    info = page.locator('[data-fold="artist-info"]')
    for is_open in (True, False):
        _heading(page, "artist-info").click()
        pw.expect(info).to_have_js_property("open", is_open)
    held[0].continue_()
    pw.expect(info.locator("> summary [data-finding]")).to_have_text("4 of 8 fields differ")
    pw.expect(info).to_have_js_property("open", False)

    # Nor is one closed that the browser opened, as its find-in-page does: the
    # finder replaces every section, and nobody clicked this one.
    page.locator('[data-fold="artist-history"]').evaluate("fold => { fold.open = true }")
    page.get_by_role("link", name=re.compile("Change the MusicBrainz artist")).click()
    pw.expect(page.locator("#artist-find")).to_be_visible()
    assert _open(page) == ["artist-albums", "artist-history"]
    page.context.close()


@pytest.mark.parametrize("width", [1280, 390])
def test_a_sections_controls_share_its_heading_line_without_folding_it(
    browser_factory, reset_public_demo_server, width
):
    page = browser_factory("chromium").new_page(viewport={"width": width, "height": 900})
    page.goto(f"{reset_public_demo_server}/artist/{BARRY}")
    checked, details = page.locator("#artist-checked"), page.get_by_text("Show details")

    def level(name, control):
        head, box = _heading(page, name).bounding_box(), control.bounding_box()
        return abs((head["y"] + head["height"] / 2) - (box["y"] + box["height"] / 2)) < 8

    # MB checked stays beside a folded Artist info, clear of what that says.
    digest = page.locator('[data-fold="artist-info"] > summary [data-finding]')
    pw.expect(digest).to_have_text("4 of 8 fields differ")
    _heading(page, "artist-info").click()
    pw.expect(digest).to_be_visible()
    assert level("artist-info", checked)
    said, box = digest.bounding_box(), checked.bounding_box()
    assert said["x"] + said["width"] <= box["x"] or said["y"] >= box["y"] + box["height"]
    checked.locator("dt").click()
    assert _open(page) == ["artist-albums"]

    # A write gives the artist a history. Its control has the line below where
    # there's no room beside the heading.
    with page.expect_navigation():
        page.get_by_role("button", name="Apply updates").click()
    pw.expect(page.locator(".album-history h2")).to_contain_text(re.compile(r"·\s*[1-9]"))
    _heading(page, "artist-history").click()
    assert level("artist-history", details) == (width == 1280)
    details.click()
    assert _open(page) == ["artist-albums", "artist-history"]
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.context.close()
