"""Choosing an artist's image on their page, in a browser (#1400).

The section shares the album picker's markup and script. What only a browser can
say is that they reach it here: that opening it is what asks, that the image
shown is the one used and applied, and that the page redrawing itself leaves the
section alone until the image itself is another.
"""

from __future__ import annotations

import os
import re
from itertools import combinations

import pytest

from harmonist import demo

pytestmark = pytest.mark.skipif(os.environ.get("RUN_E2E") != "1", reason="e2e disabled")
pw = pytest.importorskip("playwright.sync_api")

#: Neither service has an image of theirs, and they have no NFO yet.
STILLWATER = demo.MB_RELEASES["demo-rel-fever-std"]["artist-credit"][0]["artist"]["id"]
#: Wikimedia Commons has two images of theirs, and their folder none.
SATELLITES = demo._demo_mbid("art", "demo-unplayed-satellites")
#: fanart.tv has three images of theirs.
(WYLD,) = (mbid for mbid, name in demo._known_artists().items() if name == "Wyld Stallion")
MINE = (demo.ASSETS_DIR / "barry.png").read_bytes()


@pytest.fixture
def sections_open():
    """As a new reader meets the page: every section folded."""
    return False


@pytest.fixture
def folder(public_demo_server, reset_public_demo_server):
    """The Satellites' folder, with an image of the user's own in it, so none is
    filled in behind the test."""
    _base, root = public_demo_server
    (found,) = root.rglob("The Unplayed Satellites")
    (found / "artist.png").write_bytes(MINE)
    return found


def _open_section(page, summary):
    # The page reads its artist behind itself, and what that finds is drawn above
    # the section, which would move its heading out from under the click.
    pw.expect(page.locator("#artist-check")).to_have_count(0)
    summary.click()
    section = page.locator("#artist-images")
    # Once the services have been asked, which the section does by itself.
    pw.expect(section.get_by_text("just now", exact=True)).to_be_visible()
    return section


def _open_satellites(page, base):
    page.goto(f"{base}/artist/{SATELLITES}")
    # The reset scan can finish before the folder fixture adds artist.png.
    # Wait for the watcher and the page refresh before opening the picker.
    summary = page.locator("#artist-image-section > summary")
    pw.expect(summary).to_contain_text("artist.png", timeout=20_000)
    return _open_section(page, summary)


def _asked(page) -> list[str]:
    """Every request for the section, as it is made."""
    asked: list[str] = []
    page.on(
        "request",
        lambda r: asked.append(r.url) if re.search(r"/images(\?|$)", r.url) else None,
    )
    return asked


def test_nothing_is_asked_until_the_section_opens_and_then_once(
    browser_factory, reset_public_demo_server
):
    page = browser_factory("chromium").new_page(viewport={"width": 1280, "height": 900})
    asked = _asked(page)
    page.goto(f"{reset_public_demo_server}/artist/{STILLWATER}")
    # The section comes with the NFO: it's what says which folder is theirs.
    pw.expect(page.locator("#artist-image-section")).to_have_count(0)
    page.get_by_role("button", name="Create NFO").click()
    summary = page.locator("#artist-image-section > summary")
    pw.expect(summary).to_contain_text("no image")
    pw.expect(page.locator("#artist-check")).to_have_count(0)
    assert asked == []

    section = _open_section(page, summary)
    # Neither service has any of theirs.
    pw.expect(section.get_by_text("No images", exact=True)).to_be_visible()
    pw.expect(section.get_by_role("link", name=re.compile("Add on fanart.tv"))).to_have_attribute(
        "href", f"https://fanart.tv/artist/{STILLWATER}/"
    )
    assert [url.rpartition("/")[2] for url in asked] == ["images", "images?check=1"]

    summary.click()
    pw.expect(section).to_be_hidden()
    summary.click()
    pw.expect(section.get_by_text("No images", exact=True)).to_be_visible()
    assert len(asked) == 2
    page.context.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_the_heading_lines_controls_never_cover_each_other(
    browser_factory, reset_public_demo_server, folder, engine
):
    """They share the line with the section's own heading from 40rem up, where
    what the heading says and the controls are laid out separately."""
    page = browser_factory(engine).new_page(viewport={"width": 1280, "height": 900})
    section = _open_satellites(page, reset_public_demo_server)
    summary = page.locator("#artist-image-section > summary")
    line = {
        "heading": summary.locator("h2"),
        "file": summary.locator(".album-fold__digest"),
        "embiggen": section.get_by_role("button", name="Embiggen"),
        "add": section.get_by_role("link", name=re.compile("Add on fanart.tv")),
        "checked": section.locator(".caa-status"),
    }
    # The longest the date gets in the week a check is kept.
    date = section.locator(".caa-last")
    date.evaluate("e => { e.textContent = '59 minutes ago'; }")
    for width in (1280, 768, 640, 390):
        page.set_viewport_size({"width": width, "height": 900})
        label = section.get_by_text("Images checked", exact=True)
        assert label.bounding_box()["height"] < 24, f"the date's label wraps at {width}px"
        boxes = {}
        for name, part in line.items():
            pw.expect(part).to_be_visible()
            boxes[name] = part.bounding_box()
        for (a, one), (b, other) in combinations(boxes.items(), 2):
            apart = (
                one["x"] + one["width"] <= other["x"]
                or other["x"] + other["width"] <= one["x"]
                or one["y"] + one["height"] <= other["y"]
                or other["y"] + other["height"] <= one["y"]
            )
            assert apart, f"{a} and {b} overlap at {width}px: {one} {other}"
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
    page.context.close()


@pytest.mark.parametrize("engine,width", [("chromium", 1280), ("webkit", 390)])
def test_an_image_is_looked_at_applied_and_undone(
    browser_factory, reset_public_demo_server, folder, htmx_ready, engine, width
):
    page = browser_factory(engine).new_page(viewport={"width": width, "height": 900})
    section = _open_satellites(page, reset_public_demo_server)
    slide = section.locator(".art-pick__picker .art-pick__slide:visible")
    pw.expect(slide).to_have_count(1)
    first = slide.locator("input[name='candidate']").get_attribute("value")
    htmx_ready(section.get_by_role("button", name="Next image")).click()
    second = slide.locator("input[name='candidate']").get_attribute("value")
    assert second != first

    # Full size, beside the image the artist has now.
    slide.get_by_role("button", name=re.compile("full size$")).click()
    panel = section.locator(".art-pick__picker:popover-open")
    for stage in ("Current image", "Available images"):
        shown = panel.get_by_role("region", name=stage).locator("img:visible")
        pw.expect(shown).to_have_count(1)
        pw.expect(shown).to_have_js_property("complete", True)
        assert shown.evaluate("image => image.naturalWidth") > 0
    page.keyboard.press("Escape")
    pw.expect(panel).to_have_count(0)

    after = section.locator(".art-row__side--after")
    pw.expect(after).to_have_text("Unchanged")
    section.get_by_role("button", name=re.compile("^Use for")).click()
    pw.expect(after).to_contain_text("Wikimedia Commons")
    pw.expect(after.locator("img")).to_have_attribute("src", re.compile(rf"/images/{second}$"))
    assert (folder / "artist.png").read_bytes() == MINE
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    # Taken back, and used again.
    after.get_by_role("button", name="Don't use this image").click()
    pw.expect(after).to_have_text("Unchanged")
    section.get_by_role("button", name=re.compile("^Use for")).click()
    section.get_by_role("button", name="Apply the chosen image").click()

    history = page.locator(".album-history")
    pw.expect(history).to_contain_text("Image replaced")
    pw.expect(section.get_by_role("button", name="Apply the chosen image")).to_have_count(0)
    # The section is still open, on the image it was on.
    pw.expect(slide.locator("input[name='candidate']")).to_have_value(second)
    applied = (folder / "artist.jpg").read_bytes()
    assert applied == (demo.ASSETS_DIR / "cover-2.jpg").read_bytes()
    assert not (folder / "artist.png").exists()

    if not history.get_by_role("button", name=re.compile("^Undo")).is_visible():
        history.locator("summary").first.click()
    page.once("dialog", lambda prompt: prompt.accept())
    history.get_by_role("button", name=re.compile("^Undo")).click()
    pw.expect(history).to_contain_text("Image put back")
    assert (folder / "artist.png").read_bytes() == MINE
    assert not (folder / "artist.jpg").exists()
    page.context.close()


@pytest.fixture
def wyld(public_demo_server, reset_public_demo_server):
    """Wyld Stallion's folder, once identified by a Harmonist that wrote no
    address: fanart.tv's first image of them, which their NFO doesn't mention."""
    _base, root = public_demo_server
    folder = root / "Wyld Stallion"
    (folder / "artist.png").write_bytes((demo.ASSETS_DIR / "wyld.png").read_bytes())
    (folder / "artist.nfo").write_text(
        f"<artist>\n  <name>Wyld Stallion</name>\n"
        f"  <musicbrainzartistid>{WYLD}</musicbrainzartistid>\n</artist>\n"
    )
    return folder


@pytest.mark.parametrize("engine,width", [("chromium", 1280), ("webkit", 390)])
def test_the_image_an_artist_has_is_applied_for_its_address(
    browser_factory, reset_public_demo_server, wyld, htmx_ready, engine, width
):
    """What says an image is the artist's already hides its Use button, by a
    style that only a browser applies (#1433)."""
    page = browser_factory(engine).new_page(viewport={"width": width, "height": 900})
    page.goto(f"{reset_public_demo_server}/artist/{WYLD}")
    summary = page.locator("#artist-image-section > summary")
    pw.expect(summary).to_contain_text("artist.png", timeout=20_000)
    section = _open_section(page, summary)
    slide = section.locator(".art-pick__picker .art-pick__slide:visible")
    first = f"{demo._DEMO_FANART_ASSETS}wyld.png"
    # What it is, and whether it's the artist's, is asked once it's on screen.
    slide.locator(".art-row__facts").scroll_into_view_if_needed()
    pw.expect(slide.locator(".art-row__meta")).to_contain_text("PNG")
    htmx_ready(section.get_by_role("button", name=re.compile("^Use for"))).click()
    after = section.locator(".art-row__side--after")
    pw.expect(after).to_contain_text("adds image URL")
    section.get_by_role("button", name="Apply the chosen image").click()

    history = page.locator(".album-history")
    pw.expect(history).to_contain_text("Image URL added")
    assert f"<thumb>{first}</thumb>" in (wyld / "artist.nfo").read_text()
    # There's nothing more to add, so it can't be used again.
    pw.expect(after).to_have_text("Unchanged")
    pw.expect(section.get_by_role("button", name=re.compile("^Use for"))).to_have_count(0)

    if not history.locator(".tag-changes").first.is_visible():
        history.locator("summary").first.click()
    shown = history.locator(".tag-changes dd").first
    pw.expect(shown).to_have_text(first)
    # An address has no spaces to wrap at.
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert shown.evaluate("e => e.scrollWidth <= e.clientWidth")

    page.once("dialog", lambda prompt: prompt.accept())
    history.get_by_role("button", name=re.compile("^Undo")).click()
    pw.expect(history).to_contain_text("Image URL removed")
    assert "<thumb>" not in (wyld / "artist.nfo").read_text()
    assert (wyld / "artist.png").exists()
    page.context.close()


def test_an_answer_leaves_the_picker_on_the_image_stepped_to_meanwhile(
    browser_factory, reset_public_demo_server, folder, htmx_ready
):
    page = browser_factory("chromium").new_page(viewport={"width": 1280, "height": 900})
    section = _open_satellites(page, reset_public_demo_server)
    shown = section.locator(".art-pick__picker .art-pick__slide:visible input[name='candidate']")
    first = shown.get_attribute("value")

    held: list = []
    page.route(re.compile(r"/images\?.*reread=1"), lambda route: held.append(route))
    again = section.get_by_role("button", name="Ask fanart.tv and Wikimedia Commons again")
    with page.expect_request(re.compile(r"/images\?.*reread=1")):
        htmx_ready(again).click()
    section.get_by_role("button", name="Next image").click()
    second = shown.get_attribute("value")
    assert second != first

    # What the answer replaces: the section as it was while the request ran.
    section.locator("form.art-compare").evaluate("form => { form.dataset.before = '1'; }")
    held[0].continue_()
    pw.expect(section.locator("form.art-compare:not([data-before])")).to_have_count(1)
    pw.expect(shown).to_have_value(second)
    page.context.close()


def test_the_section_is_drawn_again_only_when_the_image_is_another(
    browser_factory, reset_public_demo_server, folder, htmx_complete, htmx_ready
):
    """The page redraws itself at every status poll while work runs, and leaves
    the section as it is. An image changed in the folder reaches it all the
    same, with the choice made in it still there."""
    page = browser_factory("chromium").new_page(viewport={"width": 1280, "height": 900})
    asked = _asked(page)
    section = _open_satellites(page, reset_public_demo_server)
    htmx_ready(section.get_by_role("button", name=re.compile("^Use for"))).click()
    after = section.locator(".art-row__side--after")
    pw.expect(after).to_contain_text("Wikimedia Commons")
    now = section.locator(".art-rows .art-row__side").first.locator("img")
    before = now.get_attribute("src")

    asked.clear()
    page.locator("#artist-detail").evaluate("e => { e.dataset.beforeRedraw = '1'; }")
    with htmx_complete(page, "artist-detail"):
        page.evaluate("htmx.trigger(document.body, 'tasks-changed')")
    pw.expect(page.locator("#artist-detail[data-before-redraw]")).to_have_count(0)
    pw.expect(after).to_contain_text("Wikimedia Commons")
    assert asked == []

    (folder / "artist.png").write_bytes((demo.ASSETS_DIR / "wyld.png").read_bytes())
    # Once the folder has been still for a while, and been read again.
    pw.expect(now).not_to_have_attribute("src", before, timeout=30_000)
    pw.expect(after).to_contain_text("Wikimedia Commons")
    assert len(asked) == 1

    # So Apply is about the image there is now.
    htmx_ready(section.get_by_role("button", name="Apply the chosen image")).click()
    pw.expect(page.locator(".album-history")).to_contain_text("Image replaced")
    assert not (folder / "artist.png").exists()
    page.context.close()
