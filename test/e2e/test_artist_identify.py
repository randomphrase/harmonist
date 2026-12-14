"""Filling in an artist NFO from its page, in a browser (#981).

The rung pytest can't reach: whether Search, Look up and Identify land anywhere
at all. The page's own refresh container carries `hx-select`, and a request from
inside it that inherits that picks nothing out of its answer and shows
nothing."""

import os
import re

import pytest

from harmonist import demo

pytestmark = pytest.mark.skipif(os.environ.get("RUN_E2E") != "1", reason="e2e disabled")
pw = pytest.importorskip("playwright.sync_api")


def test_an_empty_nfo_is_found_identified_and_undone(browser_factory, reset_public_demo_server):
    base = reset_public_demo_server
    wyld = demo.MB_RELEASES["demo-rel-wyld"]["artist-credit"][0]["artist"]["id"]
    page = browser_factory("chromium").new_page(viewport={"width": 1280, "height": 900})
    page.goto(f"{base}/artists?artist_q=Wyld")
    rows = page.get_by_role("list", name="Artists", exact=True)
    rows.get_by_role("link").filter(has_text="Not identified").click()
    pw.expect(page.get_by_role("heading", name="Wyld Stallion", exact=True)).to_be_visible()
    empty_page = page.url.split("?")[0]

    finder = page.locator(".find-mode")
    finder.get_by_role("button", name="Search").click()
    candidates = finder.get_by_role("list", name="Artist candidates")
    candidate = candidates.get_by_role("listitem").filter(has_text="San Dimas rock duo")
    pw.expect(candidate.get_by_role("link", name=re.compile("Wyld Stallion"))).to_have_attribute(
        "href", f"https://musicbrainz.org/artist/{wyld}"
    )

    candidate.get_by_role("button", name="Identify").click()
    pw.expect(page).to_have_url(re.compile(rf"/artist/{wyld}"))
    history = page.locator(".album-history")
    pw.expect(history).to_contain_text("Identified")

    page.once("dialog", lambda prompt: prompt.accept())
    history.get_by_role("button", name="Undo this write's NFO changes").click()
    pw.expect(page).to_have_url(re.compile(rf"^{re.escape(empty_page)}"))
    pw.expect(page.locator(".album-warning__badge")).to_have_text("Not identified")
    page.context.close()


def test_an_nfo_is_created_from_the_artists_page_and_undone(
    browser_factory, reset_public_demo_server
):
    """Found by the filter, created in the folder named after the artist, and
    removed again (#1181). The rung pytest can't reach: that the button and the
    Undo post at all from inside the page's refresh container, that the page
    shows the request is running, and that it's drawn again after each."""
    base = reset_public_demo_server
    page = browser_factory("chromium").new_page(viewport={"width": 1280, "height": 900})
    held: list = []
    page.route("**/create-nfo", lambda route: held.append(route))
    page.goto(f"{base}/artists")
    page.get_by_role("button", name="NFO filters", exact=True).click()
    page.get_by_role("link", name=re.compile("Can create NFO")).click()
    rows = page.get_by_role("list", name="Artists", exact=True)
    pw.expect(rows.get_by_text("Mouse Rat", exact=True)).to_have_count(0)
    rows.get_by_role("link").filter(has_text="Stillwater").first.click()

    button = page.get_by_role("button", name="Create NFO")
    pw.expect(button).to_have_attribute("title", "Create Stillwater/artist.nfo from MusicBrainz")
    reading = page.locator("#artist-creating-nfo")
    pw.expect(reading).to_be_hidden()
    with page.expect_request("**/create-nfo"):
        button.click()
    pw.expect(reading).to_be_visible()
    pw.expect(button).to_be_disabled()
    held[0].continue_()

    panel = page.locator("#artist-identity")
    pw.expect(panel).to_contain_text("Stillwater/artist.nfo")
    pw.expect(button).to_have_count(0)
    history = page.locator(".album-history")
    pw.expect(history).to_contain_text("Created NFO")

    page.once("dialog", lambda prompt: prompt.accept())
    history.get_by_role("button", name="Undo creating this NFO").click()
    pw.expect(history).to_contain_text("Removed NFO")
    pw.expect(button).to_be_enabled()
    page.context.close()


def test_an_update_read_behind_the_page_is_applied_from_it(
    browser_factory, reset_public_demo_server
):
    """An identified artist never read is read behind its page, which then
    shows what MusicBrainz says that the file doesn't, and Apply writes it
    (#1054). The rung pytest can't reach: that the read fires on its own and
    draws the section again, and that Apply posts at all from inside the
    page's refresh container, whose own attributes aren't inherited."""
    base = reset_public_demo_server
    barry = demo.MB_RELEASES["demo-rel-barryjive"]["artist-credit"][0]["artist"]["id"]
    page = browser_factory("chromium").new_page(viewport={"width": 1280, "height": 900})
    page.goto(f"{base}/artist/{barry}")
    info = page.locator("#artist-info")
    update = info.locator(".artist-update")

    pw.expect(update).to_contain_text("4 of 8 fields differ")
    pw.expect(info.locator("#artist-checked")).to_contain_text("just now")
    pw.expect(page.locator("#artist-check")).to_have_count(0)
    pw.expect(update.locator(".sev")).to_contain_text("Identity")

    update.get_by_role("button", name="Apply updates").click()
    pw.expect(page.locator(".album-history")).to_contain_text("Updated")
    pw.expect(update).to_have_count(0)
    pw.expect(info).to_contain_text("Group")
    page.context.close()


def test_an_identified_nfos_edit_button_opens_and_closes_its_finder(
    browser_factory, reset_public_demo_server
):
    """As an album's edit button opens its release search (#938). The rung
    pytest can't reach: that the press swaps the page in place and the finder
    then works, since the container's own refresh attributes aren't inherited."""
    base = reset_public_demo_server
    barry = demo.MB_RELEASES["demo-rel-barryjive"]["artist-credit"][0]["artist"]["id"]
    page = browser_factory("chromium").new_page(viewport={"width": 1280, "height": 900})
    page.goto(f"{base}/artist/{barry}")
    panel = page.locator("#artist-identity")
    finder = page.locator("#artist-find")
    pw.expect(panel).to_be_visible()
    pw.expect(finder).to_have_count(0)

    # In place: the document isn't reloaded, so the page stays where it was.
    page.evaluate("window.beforeFind = true")
    panel.get_by_role("link", name=re.compile("Change the MusicBrainz artist")).click()
    pw.expect(finder.get_by_role("heading", name="Find this artist")).to_be_visible()
    pw.expect(page).to_have_url(re.compile(r"[?&]find="))
    assert page.evaluate("window.beforeFind") is True
    pw.expect(finder.get_by_label("By MBID")).to_be_checked()
    pw.expect(finder.get_by_label("MusicBrainz artist URL or MBID")).to_have_value(barry)

    finder.get_by_role("button", name="Look up").click()
    candidate = finder.get_by_role("list", name="Artist candidates").get_by_role("listitem")
    pw.expect(candidate.get_by_role("button", name="Identify")).to_be_visible()

    # The page redraws itself when a scan publishes: the finder was opened by
    # the address, so it and what it found are still there.
    page.locator("#artist-detail").evaluate(
        "detail => { detail.dataset.beforeRedraw = '1'; htmx.trigger(document.body, 'tasks-changed') }"
    )
    pw.expect(page.locator("#artist-detail[data-before-redraw]")).to_have_count(0)
    pw.expect(candidate.get_by_role("button", name="Identify")).to_be_visible()

    finder.get_by_role("link", name="Cancel").click()
    pw.expect(finder).to_have_count(0)
    pw.expect(page).not_to_have_url(re.compile(r"[?&]find="))
    page.context.close()


def test_a_pasted_mbid_shows_who_it_is_and_writes_nothing(
    browser_factory, reset_public_demo_server
):
    base = reset_public_demo_server
    wyld = demo.MB_RELEASES["demo-rel-wyld"]["artist-credit"][0]["artist"]["id"]
    page = browser_factory("chromium").new_page(viewport={"width": 1280, "height": 900})
    page.goto(f"{base}/artists?artist_q=Wyld")
    page.get_by_role("list", name="Artists", exact=True).get_by_role("link").filter(
        has_text="Not identified"
    ).click()
    finder = page.locator(".find-mode")
    finder.get_by_label("By MBID").check()
    finder.get_by_label("MusicBrainz artist URL or MBID").fill(
        f"https://musicbrainz.org/artist/{wyld}"
    )
    finder.get_by_role("button", name="Look up").click()
    candidate = finder.get_by_role("list", name="Artist candidates").get_by_role("listitem")
    pw.expect(candidate).to_contain_text("San Dimas rock duo")
    pw.expect(candidate.get_by_role("button", name="Identify")).to_be_visible()
    pw.expect(page.locator(".album-warning__badge")).to_have_text("Not identified")

    # The page redraws itself when a scan publishes: the choice of how to find,
    # and what was found, have to survive it.
    page.locator("#artist-detail").evaluate(
        "detail => { detail.dataset.beforeRedraw = '1'; htmx.trigger(document.body, 'tasks-changed') }"
    )
    pw.expect(page.locator("#artist-detail[data-before-redraw]")).to_have_count(0)
    pw.expect(finder.get_by_label("By MBID")).to_be_checked()
    pw.expect(finder.get_by_role("button", name="Look up")).to_be_visible()
    pw.expect(candidate).to_contain_text("San Dimas rock duo")
    page.context.close()
