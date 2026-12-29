"""The image at the head of an album's or artist's page opens full size (#1396).

It opens in the Artwork section's viewer. What only a browser can say is that the
page's own button reaches it, that the whole image is there where the page shows
a square of it, and that an artist page redrawing itself underneath neither
closes it nor makes it jump.
"""

from __future__ import annotations

import os
import re

import pytest
from test.test_artwork import png_bytes

from harmonist import demo

pytestmark = pytest.mark.skipif(os.environ.get("RUN_E2E") != "1", reason="e2e disabled")
pw = pytest.importorskip("playwright.sync_api")

RELEASE = "demo-rel-barryjive"
ARTIST = demo.MB_RELEASES[RELEASE]["artist-credit"][0]["artist"]["id"]
#: Landscape, as artist images often are, and larger than the window.
WIDTH, HEIGHT = 1800, 1000
PAGES = {"album": f"/album/{RELEASE}", "artist": f"/artist/{ARTIST}"}


@pytest.fixture
def base(public_demo_server):
    """The public demo: the one whose artist has an image."""
    return public_demo_server[0]


def _open_page(browser_factory, engine, base, which, viewport):
    page = browser_factory(engine).new_page(viewport=viewport)
    image = png_bytes(WIDTH, HEIGHT)
    for pattern in ("**/cover/*", "**/artist/*/image*"):
        page.route(pattern, lambda route: route.fulfill(body=image, content_type="image/png"))
    page.goto(base + PAGES[which])
    return page, page.locator(f"#{which}-identity button.main-image")


def _drawn(viewer):
    box = viewer.locator(".art-full__stage img").bounding_box()
    return box["width"], box["height"]


@pytest.mark.parametrize("which", PAGES)
@pytest.mark.parametrize("engine,width", [("chromium", 1280), ("webkit", 390)])
def test_the_main_image_opens_whole_and_zooms(browser_factory, base, which, engine, width):
    page, button = _open_page(browser_factory, engine, base, which, {"width": width, "height": 900})
    thumb = button.locator("img").bounding_box()
    assert thumb["width"] == pytest.approx(thumb["height"], abs=1), "the page's image is a square"

    button.click()
    viewer = page.locator(".art-full:popover-open")
    pw.expect(viewer).to_have_count(1)
    # Fitted to the window, in its own proportions: nothing is cropped.
    pw.expect(viewer.locator("[data-art-zoom]")).to_contain_text("Fit · ")
    drawn = _drawn(viewer)
    assert drawn[0] / drawn[1] == pytest.approx(WIDTH / HEIGHT, rel=0.01)
    assert thumb["width"] < drawn[0] <= width
    size = viewer.locator(".art-full__meta")
    pw.expect(size).to_have_text(f"{WIDTH}×{HEIGHT}")
    # Beside a long name on a phone, it's the name that is cut short.
    assert size.evaluate("e => e.scrollWidth <= e.clientWidth"), "the image's size is cut short"
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    viewer.locator(".art-full__stage img").click()
    pw.expect(viewer.locator("[data-art-zoom]")).to_have_text("100%")
    assert _drawn(viewer) == (WIDTH, HEIGHT)

    page.keyboard.press("Escape")
    pw.expect(viewer).to_have_count(0)
    pw.expect(button).to_be_focused()
    page.context.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_an_artist_page_redraw_leaves_the_open_image_alone(
    browser_factory, base, htmx_complete, engine
):
    """The page redraws itself at every status poll while the tag check runs."""
    page, button = _open_page(
        browser_factory, engine, base, "artist", {"width": 900, "height": 700}
    )
    # A visit can read behind itself, and draws the page again when it answers.
    pw.expect(page.locator("#artist-check")).to_have_count(0)
    detail = page.locator("#artist-detail")

    def redraw():
        # The control: the server's render has replaced what was on screen.
        detail.evaluate("e => { e.dataset.beforeRedraw = '1'; }")
        with htmx_complete(page, "artist-detail"):
            page.evaluate("htmx.trigger(document.body, 'tasks-changed')")
        pw.expect(page.locator("#artist-detail[data-before-redraw]")).to_have_count(0)

    button.click()
    viewer = page.locator(".art-full:popover-open")
    viewer.locator("[data-art-zoom]").click()
    pw.expect(viewer.locator("[data-art-zoom]")).to_have_text("100%")
    stage = viewer.get_by_role("region", name="Artwork detail")
    stage.evaluate("e => { e.scrollLeft = 200; e.scrollTop = 150; }")
    stage.focus()
    # Every change to it, not how it ends up: the script used to put back what a
    # redraw had taken, and the image jumped to another size in between.
    viewer.evaluate("""e => {
        window.changes = [];
        new MutationObserver(records => window.changes.push(
            ...records.map(r => `${r.type} ${r.attributeName} ${r.target.className}`)
        )).observe(e, {attributes: true, childList: true, characterData: true, subtree: true});
    }""")
    redraw()
    redraw()
    assert page.evaluate("window.changes") == []
    pw.expect(stage).to_be_focused()
    assert stage.evaluate("e => [e.scrollLeft, e.scrollTop]") == [200, 150]

    # Dismissed, it stays dismissed.
    page.keyboard.press("Escape")
    pw.expect(viewer).to_have_count(0)
    pw.expect(button).to_be_focused()
    redraw()
    pw.expect(viewer).to_have_count(0)

    # A new image, though, is shown by the viewer as well as the page.
    button.click()
    pw.expect(viewer).to_have_count(1)

    def changed(route):
        answer = route.fetch()
        route.fulfill(response=answer, body=answer.text().replace("/image?v=", "/image?v=new"))

    page.route(lambda url: PAGES["artist"] in url and "/image" not in url, changed)
    redraw()
    for image in (button.locator("img"), viewer.locator(".art-full__stage img")):
        pw.expect(image).to_have_attribute("src", re.compile(r"/image\?v=new"))
    page.context.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_an_album_without_a_cover_has_nothing_to_open(browser_factory, demo_server, engine):
    page = browser_factory(engine).new_page()
    asked = []
    page.on("request", lambda r: asked.append(r.url) if "/cover/" in r.url else None)
    with page.expect_response(lambda r: "/cover/" in r.url) as answer:
        page.goto(f"{demo_server}/album/demo-rel-otis-day")
    assert answer.value.status == 404
    button = page.locator("#album-identity button.main-image")
    pw.expect(button).to_have_count(1)
    pw.expect(button).to_be_hidden()
    # Looking for a cover can mean reading a track, so it's looked for once.
    pw.expect(page.locator("#album-artwork .art-row").first).to_be_visible()
    assert len(asked) == 1
    page.context.close()
