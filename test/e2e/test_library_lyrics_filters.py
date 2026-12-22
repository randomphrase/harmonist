"""The lyrics menu replaces its selection and preserves other filters (#1301)."""

import os
import re
from urllib.parse import parse_qs, urlsplit

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("RUN_E2E") != "1", reason="e2e disabled")
pw = pytest.importorskip("playwright.sync_api")


@pytest.mark.parametrize(("engine", "width"), [("chromium", 1280), ("webkit", 390)])
def test_lyrics_menu(browser_factory, library_filters_server, htmx_ready, engine, width):
    browser = browser_factory(engine)
    page = browser.new_page(viewport={"width": width, "height": 900})
    page.goto(f"{library_filters_server}/?tab=library&filter=new")
    trigger = page.locator("#library-lyrics-button")
    menu = page.get_by_role("navigation", name="Lyrics filters")
    pw.expect(trigger).to_have_text("Lyrics")
    page.evaluate("window.lyricsNoReload = true")
    htmx_ready(trigger).press("Enter")
    pw.expect(menu).to_be_visible()
    box = menu.bounding_box()
    assert box and 0 <= box["x"] and box["x"] + box["width"] <= width
    htmx_ready(menu.get_by_role("link", name=re.compile("^Has lyrics"))).click()
    pw.expect(trigger).to_have_text(re.compile(r"Has lyrics\s+1"))
    pw.expect(page.locator("#lib-demo-rel-rural-juror")).to_be_visible()
    htmx_ready(trigger).click()
    htmx_ready(menu.get_by_role("link", name=re.compile("^Can upgrade lyrics"))).click()
    pw.expect(trigger).to_have_text(re.compile(r"Can upgrade lyrics\s+1"))
    assert parse_qs(urlsplit(page.url).query)["filter"] == ["new,can-upgrade-lyrics"]
    assert page.evaluate("window.lyricsNoReload === true")
    page.get_by_role("searchbox").fill("no-such-album")
    htmx_ready(page.get_by_role("button", name="Search", exact=True)).click()
    pw.expect(trigger).to_have_text(re.compile(r"Can upgrade lyrics\s+0"))
    htmx_ready(trigger).click()
    htmx_ready(menu.get_by_role("link", name="Any lyrics status")).click()
    pw.expect(trigger).to_have_text("Lyrics")
    assert parse_qs(urlsplit(page.url).query)["filter"] == ["new"]
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.context.close()
