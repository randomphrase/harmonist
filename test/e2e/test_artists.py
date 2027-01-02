"""Artists navigation must work in real browsers, including HTMX and Back."""

import os
import re
import shutil
import time
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test.e2e.conftest import _run_demo_server, assert_hangs_from
from test.test_artist_web import ALICE, BOB, RELEASE, make_album
from test.test_nfo_inventory import write_nfo

from harmonist import demo
from harmonist.web.main import _local_stamp

pytestmark = pytest.mark.skipif(os.environ.get("RUN_E2E") != "1", reason="e2e disabled")
pw = pytest.importorskip("playwright.sync_api")


@pytest.fixture(scope="module")
def artists_root(tmp_path_factory):
    return tmp_path_factory.mktemp("artists")


@pytest.fixture(scope="module")
def artists_server(artists_root):
    # Exercise real watcher events and browser polls. Burst coalescing has
    # its own tests in test_dir_watcher.py.
    yield from _run_demo_server(
        artists_root,
        app_module="test.e2e.artists_app:app",
        config_toml="[library]\nwatch_settle_seconds = 0.25\n",
    )


@pytest.fixture(scope="module")
def artist_identity_server(tmp_path_factory):
    yield from _run_demo_server(
        tmp_path_factory.mktemp("artist-identity"),
        app_module="test.e2e.artist_identity_app:app",
    )


@pytest.mark.parametrize("engine,width", [("chromium", 1280), ("webkit", 390)])
def test_optional_artist_metadata_has_no_warning_badges(
    browser_factory, artists_server, engine, width
):
    page = browser_factory(engine).new_page(viewport={"width": width, "height": 900})
    try:
        for view in ("list", "cards"):
            page.goto(artists_server + f"/artists?view={view}&artist_q=Zed")
            card = page.locator(".artist-card")
            pw.expect(card).to_have_count(1)
            pw.expect(card.locator(".album-warning__badge")).to_have_count(0)
            page.get_by_role("button", name="NFO filters", exact=True).click()
            pw.expect(page.get_by_role("link", name=re.compile(r"Without NFO"))).to_be_visible()
            page.get_by_role("button", name="NFO filters", exact=True).click()
            page.get_by_role("button", name="Artwork filters", exact=True).click()
            pw.expect(page.get_by_role("link", name=re.compile(r"Missing artwork"))).to_be_visible()
    finally:
        page.context.close()


@pytest.mark.parametrize("engine,width", [("chromium", 1280), ("webkit", 390)])
def test_artist_card_geometry_keeps_long_names_and_badges_within_the_tile(
    browser_factory, artists_server, engine, width
):
    page = browser_factory(engine).new_page(viewport={"width": width, "height": 900})
    page.goto(artists_server + "/artists?view=cards&artist_q=ZZ%20artist%2000")
    card = page.locator(".artist-card")
    pw.expect(card).to_have_count(1)
    name = card.locator("span.text-sm.font-bold.text-ink")
    name_box = name.bounding_box()
    assert name_box is not None
    line_height = name.evaluate("e => parseFloat(getComputedStyle(e).lineHeight)")
    assert name_box["height"] <= max(40, line_height * 2) + 1
    pw.expect(name).to_have_attribute("title", name.inner_text())
    picture = card.locator("span.aspect-square").bounding_box()
    assert picture is not None
    assert abs(picture["width"] - picture["height"]) <= 1
    assert picture["width"] > 120
    assert name_box["y"] >= picture["y"] + picture["height"]
    for badge in card.locator(".album-warning__badge").all():
        box = badge.bounding_box()
        assert box is not None
        assert box["x"] >= picture["x"]
        assert box["x"] + box["width"] <= picture["x"] + picture["width"] + 1
        assert box["y"] + box["height"] <= picture["y"] + picture["height"] + 1
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.context.close()


@pytest.mark.parametrize("engine,width", [("chromium", 1280), ("webkit", 390)])
def test_artist_views_preserve_page_filters_cookie_and_background_refresh(
    browser_factory, artists_server, htmx_ready, engine, width
):
    page = browser_factory(engine).new_page(viewport={"width": width, "height": 900})
    page.goto(artists_server + "/artists?artist_page=2")
    panel = page.locator("#artists-rows")
    state = panel.locator("#artists-page")
    expect = pw.expect
    expect(state).to_have_attribute("data-view", "list")
    with page.expect_response(lambda r: "/artists?" in r.url and r.ok):
        htmx_ready(panel.get_by_role("link", name="Cards", exact=True)).click()
    expect(state).to_have_attribute("data-view", "cards")
    expect(state).to_have_attribute("data-page", "2")
    assert {c["name"]: c["value"] for c in page.context.cookies()}[
        "harmonist-artists-view"
    ] == "cards"
    page.goto(artists_server + "/artists?artist_q=alice")
    expect(state).to_have_attribute("data-view", "cards")
    card = panel.locator(".artist-card")
    expect(card).to_have_count(1)
    expect(card).to_contain_text("2 albums")
    expect(card.get_by_text("New", exact=True)).to_have_count(1)
    for title, option in (("NFO", "With NFO"), ("Artwork", "With artwork")):
        htmx_ready(panel.get_by_role("button", name=title + " filters", exact=True)).click()
        with page.expect_response(lambda r: "/artists?" in r.url and r.ok):
            htmx_ready(panel.get_by_role("link", name=re.compile("^" + option))).click()
        expect(panel.get_by_role("button", name=title + " filters")).to_contain_text(option)
        expect(state).to_have_attribute("data-view", "cards")
    with page.expect_response(lambda r: "/artists?" in r.url and r.ok):
        htmx_ready(panel.get_by_role("button", name=re.compile("New"))).click()
    expect(panel.get_by_role("button", name=re.compile("New"))).to_have_attribute(
        "aria-pressed", "true"
    )
    card.click()
    expect(page.get_by_role("heading", name="Álice", exact=True)).to_be_visible()
    page.locator('#library-grid a[id^="lib-"]').first.click()
    page.get_by_role("link", name="← Back to artist", exact=True).click()
    page.get_by_role("link", name="← Back to artists", exact=True).click()
    expect(state).to_have_attribute("data-view", "cards")
    expect(panel.get_by_role("searchbox", name="Search artists")).to_have_value("alice")
    expect(panel.get_by_role("button", name="NFO filters")).to_contain_text("With NFO")
    with page.expect_response(lambda r: "/artists?" in r.url and r.ok):
        htmx_ready(panel.get_by_role("link", name="Clear filters", exact=True)).click()
    expect(state).to_have_attribute("data-view", "cards")
    expect(panel.get_by_role("button", name="NFO filters")).to_have_text("NFO")
    expect(htmx_ready(panel.get_by_role("link", name="List", exact=True))).to_be_visible()
    state.evaluate("e => e.dataset.beforeRefresh = 'yes'")
    with page.expect_response(lambda r: "/artists?" in r.url and r.ok):
        page.evaluate("htmx.trigger(document.body, 'library-refresh')")
    expect(state).not_to_have_attribute("data-before-refresh", "yes")
    expect(state).to_have_attribute("data-view", "cards")
    with page.expect_response(lambda r: "/artists?" in r.url and r.ok):
        htmx_ready(panel.get_by_role("link", name="List", exact=True)).click()
    expect(state).to_have_attribute("data-view", "list")
    expect(panel.locator(".artist-card")).to_have_count(1)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.context.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_a_background_refresh_keeps_the_cards_it_did_not_change(
    browser_factory, artists_server, htmx_complete, engine
):
    """Artists refreshes on the same signals as the Library, so the work after a
    start refreshed it at every status poll too, and a rebuilt page flickered
    for as long as that work ran (#1081)."""
    page = browser_factory(engine).new_page()
    page.goto(artists_server + "/artists?view=cards")
    card = page.locator("#artists-rows .artist-card").first
    pw.expect(card).to_be_visible()
    card.evaluate("el => { window.cardBefore = el; }")
    # The control: the server's render has replaced what was on screen.
    page.evaluate("document.getElementById('artists-page').dataset.stale = '1'")
    with htmx_complete(page, "artists-rows"):
        page.evaluate("document.body.dispatchEvent(new Event('tasks-changed'))")
    pw.expect(page.locator("#artists-page[data-stale]")).to_have_count(0)
    assert card.evaluate("el => el === window.cardBefore"), "the refresh rebuilt the card"
    page.context.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_artist_view_choices_work_without_javascript(browser_factory, artists_server, engine):
    page = browser_factory(engine).new_page(java_script_enabled=False)
    page.goto(artists_server + "/artists?artist_q=alice")
    page.get_by_role("link", name="Cards", exact=True).focus()
    page.get_by_role("link", name="Cards", exact=True).press("Enter")
    pw.expect(page.locator("#artists-page")).to_have_attribute("data-view", "cards")
    assert "remember_view" not in page.url
    page.goto(artists_server + "/artists?artist_q=alice")
    pw.expect(page.locator("#artists-page")).to_have_attribute("data-view", "cards")
    page.get_by_role("link", name="List", exact=True).click()
    pw.expect(page.locator("#artists-page")).to_have_attribute("data-view", "list")
    assert {c["name"]: c["value"] for c in page.context.cookies()}[
        "harmonist-artists-view"
    ] == "list"
    page.context.close()


@pytest.mark.parametrize("engine,width", [("chromium", 1280), ("webkit", 390)])
def test_artist_nfo_sections_and_disclosures_survive_background_refresh(
    browser_factory, artists_server, engine, width
):
    page = browser_factory(engine).new_page(viewport={"width": width, "height": 900})
    page.goto(artists_server + f"/artist/{ALICE}")
    # The passive read replaces Artist info. Measure the settled element, not
    # a handle detached between Playwright resolving it and evaluating layout.
    pw.expect(page.locator("#artist-check")).to_have_count(0)
    info = page.get_by_role("region", name="Artist info")
    row = info.locator("#artist-biography")
    pw.expect(row.locator("dt")).to_have_text("Biography")
    # The first lines show, and Show all shows the rest (#1025).
    text = row.locator(".artist-bio__text")
    biography = row.locator("details.artist-bio__more")
    clamped = "e => e.scrollHeight > e.clientHeight + 1"
    pw.expect(text).to_be_visible()
    pw.expect(biography).to_have_js_property("open", False)
    pw.expect(biography.locator("summary")).to_have_text("Show all", use_inner_text=True)
    assert text.evaluate(clamped)
    biography.locator("summary").focus()
    biography.locator("summary").press("Enter")
    pw.expect(biography).to_have_js_property("open", True)
    pw.expect(biography.locator("summary")).to_have_text("Show less", use_inner_text=True)
    assert not text.evaluate(clamped)
    pw.expect(info.get_by_role("list", name="Artist genres").locator("li")).to_have_text(
        ["Rock", "Alternative"]
    )
    pw.expect(info.locator("dt", has_text="Style").locator("+ dd")).to_have_text("Indie")
    pw.expect(info.locator("dt", has_text="Formed").locator("+ dd")).to_have_text("2001")
    pw.expect(page.get_by_role("region", name="Albums 2").locator(".lib-tile")).to_have_count(2)
    detail = page.locator("#artist-detail")
    detail.evaluate("e => e.dataset.beforeRefresh = 'yes'")
    with page.expect_response(lambda r: f"/artist/{ALICE}" in r.url and r.ok):
        page.evaluate("htmx.trigger(document.body, 'tasks-changed')")
    pw.expect(detail).not_to_have_attribute("data-before-refresh", "yes")
    pw.expect(biography).to_have_js_property("open", True)
    biography.locator("summary").click()
    detail.evaluate("e => e.dataset.beforeRefresh = 'yes'")
    with page.expect_response(lambda r: f"/artist/{ALICE}" in r.url and r.ok):
        page.evaluate("htmx.trigger(document.body, 'tasks-changed')")
    pw.expect(detail).not_to_have_attribute("data-before-refresh", "yes")
    pw.expect(biography).to_have_js_property("open", False)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.context.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_background_refreshes_keep_what_they_did_not_change_on_the_artist_page(
    browser_factory, artists_server, htmx_complete, engine
):
    """An artist's page refreshes on the same signal as the Library, so the tag
    check refreshed it at every status poll too, and a rebuilt page flickered for
    as long as the check ran (#1183). More than one refresh, since the container
    redraws itself: each has to leave it asking once for the next."""
    page = browser_factory(engine).new_page()
    page.goto(artists_server + f"/artist/{ALICE}")
    # The read behind the page draws Artist info again; let it finish first.
    pw.expect(page.locator("#artist-check")).to_have_count(0)
    images = page.locator("#artist-detail img")
    # The artist's picture, its full-size view, and each of the two albums' covers.
    pw.expect(images).to_have_count(4)
    page.evaluate(
        """() => {
            window.imagesBefore = [...document.querySelectorAll('#artist-detail img')];
            window.signals = window.refreshes = 0;
            document.body.addEventListener('tasks-changed', () => window.signals++);
            document.addEventListener('htmx:beforeRequest', e => {
                if (e.detail.target.id === 'artist-detail') window.refreshes++;
            });
        }"""
    )
    for _ in range(3):
        # The control: the server's render has replaced what was on screen.
        page.evaluate("document.getElementById('artist-detail').dataset.stale = '1'")
        with htmx_complete(page, "artist-detail"):
            page.evaluate("document.body.dispatchEvent(new Event('tasks-changed'))")
        pw.expect(page.locator("#artist-detail[data-stale]")).to_have_count(0)
    assert page.evaluate(
        """() => {
            const now = [...document.querySelectorAll('#artist-detail img')];
            return now.length === window.imagesBefore.length
                && now.every((img, i) => img === window.imagesBefore[i]);
        }"""
    ), "the refresh rebuilt the page's images"
    assert page.evaluate("window.refreshes === window.signals"), "a signal was asked after twice"
    page.context.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_the_artist_page_looks_the_same_while_a_background_refresh_is_in_flight(
    browser_factory, artists_server, engine
):
    """A request in flight dims the element that sent it, for work the user is
    waiting on (#118). The artist page sends its own background refresh, so the
    whole page dimmed and came back at every status poll while the tag check
    ran, though the refresh itself changed nothing (#1183). The refresh is held,
    so what's measured is the page during it, not before or after."""
    look = """() => [...document.querySelectorAll('main, main *')].map(e => {
        const s = getComputedStyle(e);
        return [e.tagName, e.id, s.display, s.visibility, s.opacity, s.cursor].join(' ');
    })"""
    page = browser_factory(engine).new_page()
    page.goto(artists_server + f"/artist/{ALICE}")
    # The read behind the page draws Artist info again; let it finish first.
    pw.expect(page.locator("#artist-check")).to_have_count(0)
    for cover in page.locator('#library-grid img[src^="/cover/"]').all():
        cover.scroll_into_view_if_needed()  # they load lazily, and hide when missing
        pw.expect(cover).to_have_css("visibility", "hidden")
    before = page.evaluate(look)
    held: list = []
    page.route(re.compile(f"/artist/{ALICE}\\?"), lambda route: held.append(route))
    with page.expect_request(re.compile(f"/artist/{ALICE}\\?")):
        page.evaluate("document.body.dispatchEvent(new Event('tasks-changed'))")
    # The control: htmx has marked the page as the one asking.
    detail = page.locator("#artist-detail.htmx-request")
    pw.expect(detail).to_have_count(1)
    assert page.evaluate(look) == before
    for route in held:
        route.continue_()
    pw.expect(detail).to_have_count(0)
    page.context.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
@pytest.mark.parametrize(
    ("path", "target", "root"),
    [
        (f"/artist/{ALICE}", "artist-detail", "artist-detail"),
        ("/?tab=library&q=alice", "library-rows", "library-page"),
    ],
)
def test_a_missing_cover_stays_hidden_through_a_background_refresh(
    browser_factory, artists_server, htmx_complete, engine, path, target, root
):
    """A cover that can't be loaded hides itself when the load fails. A refresh
    that morphs keeps the image, so nothing loads or fails again, and a morph
    that dropped the hiding left an empty frame in its place (#1183)."""
    page = browser_factory(engine).new_page()
    page.goto(artists_server + path)
    covers = page.locator('#library-grid img[src^="/cover/"]')
    pw.expect(covers).to_have_count(2)
    for cover in covers.all():
        cover.scroll_into_view_if_needed()  # they load lazily
        pw.expect(cover).to_have_css("visibility", "hidden")
    page.evaluate("id => { document.getElementById(id).dataset.stale = '1'; }", root)
    with htmx_complete(page, target):
        page.evaluate("document.body.dispatchEvent(new Event('tasks-changed'))")
    pw.expect(page.locator(f"#{root}[data-stale]")).to_have_count(0)
    assert covers.evaluate_all("els => els.map(e => getComputedStyle(e).visibility)") == [
        "hidden",
        "hidden",
    ]
    page.context.close()


@pytest.mark.parametrize("engine,width", [("chromium", 1280), ("webkit", 390)])
def test_library_cards_link_artists_independently_after_paging(
    browser_factory, artists_server, htmx_ready, engine, width
):
    page = browser_factory(engine).new_page(viewport={"width": width, "height": 900})
    page.goto(artists_server + "/?tab=library&limit=1&q=alice")
    panel = page.locator("#panel-library")
    with page.expect_response(lambda r: "/library?" in r.url and r.ok):
        htmx_ready(panel.get_by_role("link", name="Next →", exact=True)).click()
    pw.expect(page.locator("#library-page")).to_have_attribute("data-page", "2")
    origin = page.url
    tile = page.locator("#library-grid .lib-tile")
    pw.expect(tile.locator("div.text-xs")).to_have_text("Álice feat. Zed")
    album = page.locator('#library-grid a[id^="lib-"]')
    album_url = album.get_attribute("href")
    pw.expect(album.locator("img")).to_have_count(1)
    artist_link = tile.get_by_role("link", name="Álice", exact=True)
    pw.expect(artist_link).to_have_attribute("href", f"/artist/{ALICE}")
    muted = tile.locator(".text-xs").evaluate("e => getComputedStyle(e).color")
    pw.expect(artist_link).to_have_css("color", muted)
    artist_link.hover()
    hover_color = artist_link.evaluate("e => getComputedStyle(e).color")
    assert hover_color != muted
    artist_link.focus()
    artist_link.press("Enter")
    page.wait_for_url(f"**/artist/{ALICE}")
    pw.expect(page.get_by_role("heading", name="Álice", exact=True)).to_be_visible()
    page.go_back()
    pw.expect(page).to_have_url(origin)
    album.click()
    page.wait_for_url(artists_server + album_url)
    back = page.get_by_role("link", name="← Back to library", exact=True)
    back.hover()
    pw.expect(back).to_have_css("color", hover_color)
    back.click()
    pw.expect(page.locator("#library-page")).to_have_attribute("data-page", "2")
    pw.expect(panel.get_by_role("searchbox", name="Search the library")).to_have_value("alice")
    pw.expect(panel.locator('#library-grid a[id^="lib-"]')).to_have_count(1)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.context.close()


@pytest.mark.parametrize("engine,width", [("chromium", 1280), ("webkit", 390)])
def test_album_heading_links_each_artist_with_muted_solid_underlines(
    browser_factory, artists_server, engine, width
):
    # Solid, not dotted: a dotted underline is a link out to MusicBrainz (#935).
    page = browser_factory(engine).new_page(viewport={"width": width, "height": 900})
    page.goto(artists_server + f"/album/{RELEASE}")
    heading = page.locator("#album-identity h1")
    pw.expect(heading).to_have_text("Unstructured collaboration — Álice feat. Zed")
    muted = heading.locator(".text-muted").evaluate("e => getComputedStyle(e).color")
    # Demo MusicBrainz has no such release, so when the comparison lands it puts
    # an alert above the album and moves the heading down. A hover before that
    # is left under the pointer at the old place, and the link loses it: CI
    # caught it there once. Wait for the alert each time the page is drawn.
    gone = page.get_by_text("This release is gone from MusicBrainz", exact=True)
    for name, identity in (("Álice", ALICE), ("Zed", BOB)):
        pw.expect(gone).to_be_visible()
        link = heading.get_by_role("link", name=name, exact=True)
        pw.expect(link).to_have_attribute("href", f"/artist/{identity}")
        page.mouse.move(0, 0)
        pw.expect(link).to_have_css("text-decoration-line", "underline")
        pw.expect(link).to_have_css("text-decoration-style", "solid")
        pw.expect(link).to_have_css("color", muted)
        link.hover()
        pw.expect(link).not_to_have_css("color", muted)
        link.focus()
        link.press("Enter")
        page.wait_for_url(f"**/artist/{identity}")
        pw.expect(page.get_by_role("heading", name=name, exact=True)).to_be_visible()
        page.go_back()
        pw.expect(heading).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.context.close()


@pytest.mark.parametrize("engine,width", [("chromium", 1280), ("webkit", 390)])
def test_artist_search_paging_details_and_album_return(
    browser_factory, artists_server, htmx_ready, engine, width
):
    base = artists_server
    page = browser_factory(engine).new_page(viewport={"width": width, "height": 900})
    page.goto(base + "/?tab=library")
    page.get_by_role("navigation", name="Main navigation").locator('a[href="/artists"]').click()
    page.wait_for_url("**/artists")
    panel = page.locator("#artists-rows")
    pw.expect(panel).to_be_visible()
    count = page.locator("#artists-count")
    total_artists = count.inner_text()
    assert int(total_artists) > 30
    cards = panel.get_by_role("list", name="Artists").locator("li > a")
    heights = cards.evaluate_all("cards => cards.map(c => c.getBoundingClientRect().height)")
    assert len(heights) > 3
    assert max(heights) - min(heights) < 1
    names = panel.get_by_role("list", name="Artists").locator("li a .font-bold").all_text_contents()
    assert names[0] == "Álice"
    thumbnail = panel.locator(f'img[src^="/artist/{ALICE}/image"]')
    pw.expect(thumbnail).to_be_visible()
    page.wait_for_function(
        "src => document.querySelector(`img[src^='${src}']`)?.naturalWidth > 0",
        arg=f"/artist/{ALICE}/image",
    )
    # An artist without a local image keeps the icon without making a doomed request.
    missing = panel.locator('a[href^="/artist/22222222-2222-4222-8222-222222222222?"]')
    pw.expect(missing.locator("svg")).to_be_visible()
    with page.expect_response(lambda r: "/artists?" in r.url and r.ok):
        htmx_ready(panel.get_by_role("link", name="Next →")).click()
    pw.expect(panel.locator("#artists-page")).to_have_attribute("data-page", "2")
    page.reload()
    pw.expect(panel).to_be_visible()
    pw.expect(panel.locator("#artists-page")).to_have_attribute("data-page", "2")
    search = panel.get_by_role("searchbox", name="Search artists")
    search.fill("alice")
    with page.expect_response(lambda r: "/artists?" in r.url and r.ok):
        htmx_ready(panel.get_by_role("button", name="Search", exact=True)).click()
    pw.expect(panel.get_by_role("list", name="Artists").locator("li")).to_have_count(1)
    pw.expect(count).to_have_text(total_artists)
    link = panel.get_by_role("link", name="Álice 2 albums", exact=False)
    link.focus()
    link.press("Enter")
    page.wait_for_url(f"**/artist/{ALICE}?**")
    pw.expect(page.get_by_role("heading", name="Álice", exact=True)).to_be_visible()
    pw.expect(page.locator("#artist-biography")).to_contain_text("A locally stored biography.")
    pw.expect(page.locator("#library-grid .lib-tile")).to_have_count(2)
    image = page.get_by_role("img", name="Álice", exact=True)
    pw.expect(image).to_be_visible()
    page.wait_for_function("document.querySelector('img[alt=\"Álice\"]').naturalWidth > 0")
    page.locator('#library-grid a[id^="lib-"]').first.click()
    page.get_by_role("link", name="← Back to artist", exact=True).click()
    pw.expect(page.get_by_role("heading", name="Álice", exact=True)).to_be_visible()
    page.get_by_role("link", name="← Back to artists", exact=True).click()
    pw.expect(panel).to_be_visible()
    pw.expect(panel.get_by_role("searchbox", name="Search artists")).to_have_value("alice")
    pw.expect(panel.get_by_role("list", name="Artists").locator("li")).to_have_count(1)
    # The browser's history path must also retain the artist and query.
    page.go_back()
    pw.expect(page.get_by_role("heading", name="Álice", exact=True)).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.context.close()


def test_artist_count_refreshes_when_the_watcher_discovers_an_artist(
    browser_factory, artists_server, artists_root
):
    page = browser_factory("chromium").new_page()
    page.goto(artists_server + "/artists?artist_q=alice")
    count = page.locator("#artists-count")
    total = int(count.inner_text())
    pw.expect(page.get_by_role("list", name="Artists").locator("li")).to_have_count(1)
    make_album(
        artists_root / "harmonist-demo",
        "New counted artist",
        "77777777-7777-4777-8777-777777777777",
        ["New counted artist"],
        ["66666666-6666-4666-8666-666666666666"],
    )
    pw.expect(count).to_have_text(str(total + 1), timeout=20000)
    pw.expect(page.get_by_role("list", name="Artists").locator("li")).to_have_count(1)
    page.context.close()


def test_a_scan_that_lands_before_the_first_poll_still_refreshes_the_page(
    browser_factory, artists_server, artists_root
):
    """A scan can publish between the page being drawn and the page first asking
    for the status (#1013). The page's first poll is held here until the
    watcher's scan is serving the new artist, which is that order made certain."""
    identity = "bbbbbbbb-bbbb-4bbb-8bbb-333333333333"
    address = artists_server + "/artists?artist_q=First+poll"
    page = browser_factory("chromium").new_page()
    held = []
    page.route("**/status", lambda route: held.append(route), times=1)
    with page.expect_request("**/status"):
        page.goto(address)
    link = page.locator(f'a[href^="/artist/{identity}?"]')
    pw.expect(link).to_have_count(0)
    assert held, "the page's first status poll was not held"

    make_album(
        artists_root / "harmonist-demo",
        "First poll artist/Album",
        "aaaaaaaa-aaaa-4aaa-8aaa-333333333333",
        ["First poll artist"],
        [identity],
    )
    # Asked of the server, not through the page: its poll is still held.
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        with urllib.request.urlopen(address, timeout=10) as response:
            if f"/artist/{identity}?" in response.read().decode():
                break
    else:
        pytest.fail("the watcher's scan did not find the new artist")

    held.pop().continue_()
    pw.expect(link).to_be_visible(timeout=10000)
    page.context.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_nfo_watcher_refreshes_conflicts_and_metadata(
    browser_factory, artists_server, artists_root, engine
):
    root = artists_root / "harmonist-demo"
    page = browser_factory(engine).new_page(viewport={"width": 390, "height": 900})
    page.goto(artists_server + f"/artist/{ALICE}")
    metadata = page.locator("#artist-biography")
    pw.expect(metadata).to_contain_text("A locally stored biography.")
    duplicate = write_nfo(root, f"metadata/{engine}/duplicate", ALICE)
    conflicts = page.get_by_role("list", name="Conflicting NFO files")
    pw.expect(conflicts.locator("li")).to_have_count(2, timeout=20000)
    pw.expect(conflicts).to_contain_text(f"metadata/{engine}/duplicate/artist.nfo")
    duplicate.unlink()
    pw.expect(conflicts).to_have_count(0, timeout=20000)
    pw.expect(metadata).to_contain_text("A locally stored biography.")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.context.close()


@pytest.mark.parametrize("engine,width", [("chromium", 1280), ("webkit", 390)])
def test_artist_filters_survive_reload_and_the_album_round_trip(
    browser_factory, artists_server, htmx_ready, engine, width
):
    page = browser_factory(engine).new_page(viewport={"width": width, "height": 900})
    page.goto(artists_server + "/artists?artist_q=alice")
    for title, choice in (("NFO", "With NFO"), ("Artwork", "With artwork")):
        button = page.get_by_role("button", name=title + " filters", exact=True)
        button.click()
        option = page.get_by_role("link", name=re.compile("^" + choice))
        with page.expect_response(lambda response: "/artists?" in response.url and response.ok):
            htmx_ready(option).click()
        pw.expect(button).to_contain_text(choice)
    new = page.get_by_role("button", name=re.compile("^New"))
    with page.expect_response(lambda response: "/artists?" in response.url and response.ok):
        htmx_ready(new).click()
    pw.expect(page.get_by_role("button", name=re.compile("New"))).to_have_attribute(
        "aria-pressed", "true"
    )
    page.reload()
    pw.expect(page.get_by_role("button", name="NFO filters")).to_contain_text("With NFO")
    pw.expect(page.get_by_role("button", name="Artwork filters")).to_contain_text("With artwork")
    pw.expect(page.get_by_role("searchbox", name="Search artists")).to_have_value("alice")
    page.locator(f'a[href^="/artist/{ALICE}?"]').click()
    pw.expect(page.get_by_role("heading", name="Álice", exact=True)).to_be_visible()
    page.locator('#library-grid a[id^="lib-"]').first.click()
    page.get_by_role("link", name="← Back to artist", exact=True).click()
    page.get_by_role("link", name="← Back to artists", exact=True).click()
    pw.expect(page.get_by_role("button", name="NFO filters")).to_contain_text("With NFO")
    pw.expect(page.get_by_role("button", name="Artwork filters")).to_contain_text("With artwork")
    pw.expect(page.get_by_role("button", name=re.compile("New"))).to_have_attribute(
        "aria-pressed", "true"
    )
    search = page.get_by_role("searchbox", name="Search artists")
    search.fill("no such artist")
    with page.expect_response(lambda response: "/artists?" in response.url and response.ok):
        htmx_ready(page.get_by_role("button", name="Search", exact=True)).click()
    pw.expect(page.get_by_role("list", name="Artists").locator("li > a")).to_have_count(0)
    page.get_by_role("link", name="Clear filters", exact=True).click()
    pw.expect(page.get_by_role("button", name="NFO filters")).to_contain_text("NFO")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.context.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_artwork_filter_and_open_menu_follow_local_picture_changes(
    browser_factory, artists_server, artists_root, engine
):
    root = artists_root / "harmonist-demo"
    # Named as the tags name the artist: an NFO's name is the one the list
    # searches (#1001).
    nfo = write_nfo(
        root, f"metadata/artwork-live/{engine}", "22222222-2222-4222-8222-222222222222", "Zed"
    )
    page = browser_factory(engine).new_page(viewport={"width": 390, "height": 900})
    page.goto(artists_server + "/artists?artwork=with&artist_q=zed")
    rows = page.get_by_role("list", name="Artists").locator("li > a")
    pw.expect(rows).to_have_count(0)
    image = nfo.parent / "artist.png"
    shutil.copy(Path(demo.ASSETS_DIR) / "wyld.png", image)
    pw.expect(rows).to_have_count(1, timeout=20000)
    picture = rows.locator("img")
    pw.expect(picture).to_be_visible()
    page.wait_for_function("document.querySelector('#artists-page img')?.naturalWidth > 0")
    trigger = page.get_by_role("button", name="Artwork filters", exact=True)
    trigger.click()
    menu = page.locator("#artists-artwork-menu:popover-open")
    pw.expect(menu).to_be_visible()
    assert_hangs_from(menu, trigger)
    image.unlink()
    pw.expect(rows).to_have_count(0, timeout=20000)
    pw.expect(menu).to_be_visible()
    assert_hangs_from(menu, trigger)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    nfo.unlink()
    page.context.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_declared_thumb_and_profile_fallbacks_refresh_without_an_nfo_edit(
    browser_factory, artists_server, artists_root, engine
):
    root = artists_root / "harmonist-demo"
    number = "1" if engine == "chromium" else "2"
    identity = "bbbbbbbb-bbbb-4bbb-8bbb-" + number * 12
    release = "aaaaaaaa-aaaa-4aaa-8aaa-" + number * 12
    name = "Picture fixture " + engine
    make_album(root, name + "/Album", release, [name], [identity])
    nfo = write_nfo(root, name, identity)
    nfo.write_text(
        f"<artist><musicbrainzartistid>{identity}</musicbrainzartistid><thumb>photos/portrait.png</thumb></artist>"
    )
    before = nfo.read_bytes(), nfo.stat().st_mtime_ns
    preferred = nfo.parent / "photos" / "portrait.png"
    preferred.parent.mkdir()
    fallback = nfo.parent / "artist.png"
    generic = nfo.parent / "folder.png"
    preferred_bytes = (Path(demo.ASSETS_DIR) / "wyld.png").read_bytes()
    fallback_bytes = (Path(demo.ASSETS_DIR) / "mouse.png").read_bytes()
    preferred.write_bytes(preferred_bytes)
    fallback.write_bytes(fallback_bytes)
    generic.write_bytes(preferred_bytes)
    page = browser_factory(engine).new_page()
    page.goto(artists_server + "/artists?artist_q=Picture+fixture")
    link = page.locator(f'a[href^="/artist/{identity}?"]')
    pw.expect(link).to_be_visible(timeout=20000)
    link.click()
    image_url = artists_server + f"/artist/{identity}/image"
    picture = page.get_by_role("img", name=name, exact=True)
    pw.expect(picture).to_be_visible()
    page.wait_for_function(
        "name => { const image = [...document.images].find(i => i.alt === name); "
        "return image?.complete && image.naturalWidth > 0; }",
        arg=name,
    )
    initial = page.request.get(image_url)
    assert initial.body() == preferred_bytes
    assert (
        page.request.get(image_url, headers={"If-None-Match": initial.headers["etag"]}).status
        == 304
    )
    for path, expected in ((preferred, fallback_bytes), (fallback, preferred_bytes)):
        with page.expect_response(
            lambda response: response.url.partition("?")[0] == image_url and response.status == 200,
            timeout=20000,
        ) as replacement:
            path.unlink()
        assert replacement.value.body() == expected
    generic.unlink()
    pw.expect(picture).to_have_count(0, timeout=20000)
    assert (nfo.read_bytes(), nfo.stat().st_mtime_ns) == before
    page.context.close()


def _page_redraw(response):
    """ALICE's page redrawn in place, not the read behind it."""
    return f"/artist/{ALICE}" in response.url and "check=1" not in response.url and response.ok


def test_album_artwork_warning_mutes_independently_and_keeps_its_label_together(
    browser_factory, artists_server, artists_root, htmx_ready
):
    from mutagen.mp4 import MP4

    root = artists_root / "harmonist-demo"
    artist = "aaaa1111-bbbb-4ccc-8ddd-111111111111"
    write_nfo(root, "Orbital", artist, "Orbital")
    shutil.copy(Path(demo.ASSETS_DIR) / "wyld.png", root / "Orbital/artist.png")
    make_album(root, "Orbital/First", "abababab-bbbb-4ccc-8ddd-000000000001", ["Orbital"], [artist])
    folder = make_album(
        root,
        "Various Artists/Back to Mine",
        "abababab-bbbb-4ccc-8ddd-000000000002",
        ["Orbital"],
        [artist],
    )
    audio = MP4(folder / "01.m4a")
    audio["trkn"] = [(1, 2)]
    audio.save()
    page = browser_factory("webkit").new_page(viewport={"width": 1280, "height": 920})
    try:
        page.goto(artists_server + "/artists?artist_q=Orbital")
        link = page.locator(f'.artist-card[href^="/artist/{artist}?"]')
        pw.expect(link).to_be_visible(timeout=20000)
        link.click()
        tile = page.locator(".lib-tile", has_text="Disrupts artist artwork")
        pw.expect(tile).to_be_visible(timeout=20000)
        tile.locator('a[href^="/album/"]').click()
        panel = page.locator("#navidrome-artwork")
        choice = panel.get_by_role("checkbox")
        pw.expect(choice).to_be_visible()
        label = panel.locator("label")
        pw.expect(label).to_have_css("white-space", "nowrap")
        for width in (1280, 390):
            page.set_viewport_size({"width": width, "height": 920})
            assert label.evaluate(
                "el => el.offsetHeight <= parseFloat(getComputedStyle(el).lineHeight) + 1"
            )
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        badges = page.locator("#album-identity .album-warning__badge")
        incomplete = page.locator(
            '#album-identity [id^="album-completeness-"] .album-warning__badge'
        )
        artwork = badges.filter(has_text="Disrupts artist artwork")
        pw.expect(incomplete).to_be_visible()
        active = incomplete.evaluate("el => getComputedStyle(el).color")
        pw.expect(artwork).to_have_css("color", active)
        with page.expect_response("**/navidrome-warning") as saved:
            htmx_ready(choice).check()
        assert saved.value.ok
        pw.expect(artwork).not_to_have_css("color", active)
        pw.expect(incomplete).to_have_css("color", active)
        page.reload()
        pw.expect(choice).to_be_checked()
        pw.expect(artwork).not_to_have_css("color", active)
        with page.expect_response("**/navidrome-warning") as restored:
            htmx_ready(choice).uncheck()
        assert restored.value.ok
        pw.expect(artwork).to_have_css("color", active)
    finally:
        page.context.close()


def test_navidrome_warning_can_be_restored_after_reload(
    browser_factory, artist_identity_server, htmx_ready
):
    page = browser_factory("chromium").new_page()
    try:
        page.goto(artist_identity_server + f"/artist/{ALICE}")
        pw.expect(page.locator("#artist-check")).to_have_count(0)
        panel = page.locator("#navidrome-artwork")
        choice = panel.get_by_role("checkbox", name="Don’t warn me about this")
        reason = panel.locator(".navidrome-evidence > p")
        badge = page.locator("#artist-identity").get_by_text("Inaccessible artwork", exact=True)
        pw.expect(badge).to_be_visible()
        pw.expect(reason).to_be_visible()
        paths = panel.locator("dl")
        pw.expect(paths).to_be_hidden()
        panel.get_by_text("Why moving this album helps", exact=True).press("Enter")
        pw.expect(paths).to_be_visible()
        with page.expect_response(_page_redraw):
            htmx_ready(choice).check()
        pw.expect(badge).to_have_count(0)
        page.reload()
        pw.expect(choice).to_be_checked()
        pw.expect(badge).to_have_count(0)
        pw.expect(reason).to_be_hidden()
        with page.expect_response(_page_redraw):
            htmx_ready(choice).uncheck()
        pw.expect(badge).to_be_visible()
        pw.expect(choice).not_to_be_checked()
        pw.expect(reason).to_be_visible()
    finally:
        page.close()


@pytest.mark.parametrize("engine,width", [("chromium", 1280), ("webkit", 390)])
def test_artist_identity_panel_and_title(browser_factory, artist_identity_server, engine, width):
    page = browser_factory(engine).new_page(viewport={"width": width, "height": 900})
    try:
        page.goto(artist_identity_server + f"/artist/{ALICE}")
        # The read behind the page (#1054) draws Artist info again when it
        # answers; nothing below may hold an element it's about to replace.
        pw.expect(page.locator("#artist-check")).to_have_count(0)
        panel = page.locator("#artist-identity")
        pw.expect(page).to_have_title("Local Álice — Harmonist")
        pw.expect(panel.get_by_role("heading", name="Local Álice", exact=True)).to_be_visible()
        pw.expect(
            panel.get_by_role("link", name="Canonical Álice (British singer)")
        ).to_have_attribute("href", f"https://musicbrainz.org/artist/{ALICE}")
        pw.expect(panel.locator("dt", has_text="Path").locator("+ dd")).to_have_text(
            "ArtistInfo/unrelated directory name/artist.nfo"
        )
        dates = panel.locator(".album-identity__dates")
        pw.expect(dates.locator("dt")).to_have_text("Modified")
        pw.expect(dates.locator("dd")).to_have_attribute(
            "title", _local_stamp(datetime(2020, 1, 2, 3, 4, 5, tzinfo=UTC))
        )
        pw.expect(panel.locator("button.main-image img")).to_be_visible()
        info = page.get_by_role("region", name="Artist info")
        pw.expect(info.locator("dt", has_text="Disambiguation").locator("+ dd")).to_have_text(
            "local project"
        )
        pw.expect(info.locator("dt", has_text="Mood").locator("+ dd")).to_have_text("Calm")
        biography = info.locator("#artist-biography details.artist-bio__more")
        biography.locator("summary").focus()
        biography.locator("summary").press("Enter")
        pw.expect(biography).to_have_js_property("open", True)
        detail = page.locator("#artist-detail")
        detail.evaluate("e => e.dataset.beforeRefresh = 'yes'")
        with page.expect_response(_page_redraw):
            page.evaluate("htmx.trigger(document.body, 'tasks-changed')")
        pw.expect(detail).not_to_have_attribute("data-before-refresh", "yes")
        pw.expect(biography).to_have_js_property("open", True)
        # Her picture is in ArtistInfo, outside the sole-credit album's
        # search. Both the warning and its evidence survive the redraw.
        pw.expect(panel.get_by_text("Inaccessible artwork", exact=True)).to_be_visible()
        pw.expect(page.locator("#navidrome-artwork")).to_contain_text(
            "ArtistInfo/unrelated directory name/artist.png"
        )
        headings = page.locator("#artist-detail > section h2")
        pw.expect(headings).to_have_text(
            ["Navidrome artist artwork", "Artist info", "Image", "Albums 2", re.compile(r"History")]
        )
        columns = info.locator("div.grid > .album-identity__fields")
        if width >= 768:
            assert (
                dates.bounding_box()["x"]
                > panel.locator(".album-identity__fields").bounding_box()["x"]
            )
            # Who the artist is beside what they sound like, on one line.
            assert columns.last.bounding_box()["x"] > columns.first.bounding_box()["x"]
            assert columns.last.bounding_box()["y"] == columns.first.bounding_box()["y"]
        else:
            assert columns.last.bounding_box()["y"] > columns.first.bounding_box()["y"]
        # The Biography row keeps the rows' rhythm (#1025): the gap above it is
        # the gap between any two rows, and its value lines up with theirs.
        rhythm = info.evaluate(
            """s => {
                const rows = [...s.querySelectorAll('.album-identity__fields dt')].map(dt => {
                    const a = dt.getBoundingClientRect();
                    const b = dt.nextElementSibling.getBoundingClientRect();
                    return {top: Math.min(a.top, b.top), bottom: Math.max(a.bottom, b.bottom),
                            value: Math.round(b.left)};
                });
                const bio = rows.pop();
                return {
                    rowGap: Math.round(rows[1].top - rows[0].bottom),
                    bioGap: Math.round(bio.top - Math.max(...rows.map(r => r.bottom))),
                    valueOffset: bio.value - rows[0].value,
                };
            }"""
        )
        assert rhythm["bioGap"] == rhythm["rowGap"], rhythm
        assert rhythm["valueOffset"] == 0, rhythm
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    finally:
        page.context.close()


def test_the_read_behind_the_page_keeps_an_opened_biography_open(
    browser_factory, artist_identity_server
):
    """The read behind a page whose answer is missing or stale (#1054) draws
    Artist info again, and a biography opened before it answers stays open,
    as it does through the page's own redraws. The read is held until the
    biography is open, so the order isn't left to timing."""
    page = browser_factory("chromium").new_page(viewport={"width": 1280, "height": 900})
    held: list = []
    page.route(re.compile(r"[?&]check=1"), lambda route: held.append(route))
    try:
        page.goto(artist_identity_server + f"/artist/{ALICE}")
        for _ in range(50):
            if held:
                break
            page.wait_for_timeout(100)
        assert held, "the page didn't read the artist behind itself"
        biography = page.locator("#artist-info #artist-biography details.artist-bio__more")
        biography.locator("summary").click()
        pw.expect(biography).to_have_js_property("open", True)

        held[0].continue_()
        pw.expect(page.locator("#artist-check")).to_have_count(0)
        pw.expect(biography).to_have_js_property("open", True)
    finally:
        page.context.close()


def test_the_page_s_own_redraw_doesnt_read_the_artist_again(
    browser_factory, artist_identity_server
):
    """A read behind the page that fails, as it does here since the demo's
    MusicBrainz has no such artist, stores nothing, so the answer stays due.
    The page's own redraw on `tasks-changed` draws what's stored and doesn't
    read again, which would cost a request nobody asked for (#1054)."""
    page = browser_factory("chromium").new_page(viewport={"width": 1280, "height": 900})
    reads: list[str] = []
    page.on("request", lambda r: reads.append(r.url) if "check=1" in r.url else None)
    try:
        page.goto(artist_identity_server + f"/artist/{ALICE}")
        pw.expect(page.locator("#artist-check-failed")).to_be_visible()
        assert len(reads) == 1
        detail = page.locator("#artist-detail")
        detail.evaluate("e => e.dataset.beforeRefresh = 'yes'")
        with page.expect_response(_page_redraw):
            page.evaluate("htmx.trigger(document.body, 'tasks-changed')")
        pw.expect(detail).not_to_have_attribute("data-before-refresh", "yes")
        # The redrawn page carries no read; one it did carry would have fired
        # and answered before this passes.
        pw.expect(page.locator("#artist-check")).to_have_count(0)
        assert len(reads) == 1, reads
    finally:
        page.context.close()


@pytest.fixture
def rename_server(tmp_path):
    yield from _run_demo_server(
        tmp_path,
        config_toml="[library]\nwatch_settle_seconds = 0.25\n[artists]\ncreate_nfos = true\n",
    )


def test_folder_warning_review_and_undo(browser_factory, rename_server, tmp_path, htmx_ready):
    root = tmp_path / "harmonist-demo"
    key = "bbbbbbbb-bbbb-4bbb-8bbb-681453846149"
    release = "aaaaaaaa-aaaa-4aaa-8aaa-681453846149"
    old = make_album(root, "Angelique Kidjo/Celia", release, ["Angélique Kidjo"], [key])
    page = browser_factory().new_page(viewport={"width": 390, "height": 844})
    page.goto(rename_server + "/artists?artist_q=Kidjo")
    card = page.locator(".artist-card")
    pw.expect(card).to_contain_text("Folder name mismatch", timeout=20000)
    card.click()
    notice = page.locator("#navidrome-nfo")
    rename = notice.get_by_role("button", name="Rename folder")
    checkbox = notice.get_by_role("checkbox")
    pw.expect(rename).to_be_visible()
    panel = page.locator("#artist-identity")
    create = panel.get_by_role("button", name="Create NFO")
    queued = panel.get_by_text("Queued for creation", exact=True)
    pw.expect(create).to_be_disabled()
    label = notice.locator("label")
    pw.expect(label).to_have_css("white-space", "nowrap")
    assert label.evaluate(
        "el => el.offsetHeight <= parseFloat(getComputedStyle(el).lineHeight) + 1"
    )
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    htmx_ready(checkbox).check()
    pw.expect(rename).to_have_count(0)
    page.reload()
    pw.expect(checkbox).to_be_checked()
    pw.expect(rename).to_have_count(0)
    htmx_ready(checkbox).uncheck()
    htmx_ready(rename).click()
    dialog = page.get_by_role("dialog")
    pw.expect(dialog).to_contain_text("U+00E9")
    assert dialog.evaluate("d => d.clientHeight <= d.firstElementChild.offsetHeight + 2")
    dialog.get_by_role("button", name="Cancel").press("Enter")
    pw.expect(dialog).to_have_count(0)
    assert old.is_dir()
    htmx_ready(rename).click()
    with page.expect_response(
        lambda r: r.request.method == "POST" and r.url.endswith("/rename-folder"), timeout=5000
    ):
        htmx_ready(dialog.get_by_role("button", name="Confirm rename")).click()
    pw.expect(dialog).to_have_count(0)
    # The rename makes the artist eligible. The opt-out must still work
    # after the artist panel morphs, in both directions.
    pw.expect(queued).to_be_visible()
    pw.expect(create).to_have_count(0)
    leave = panel.get_by_role("checkbox", name="Don't create automatically")
    htmx_ready(leave).check()
    pw.expect(create).to_be_enabled()
    pw.expect(queued).to_have_count(0)
    htmx_ready(leave).uncheck()
    pw.expect(queued).to_be_visible()
    undo = page.get_by_role("button", name="Undo folder rename")
    htmx_ready(undo).click()
    assert (root / "Angélique Kidjo" / "Celia").is_dir()
    pw.expect(notice).to_have_count(0)
    htmx_ready(dialog.get_by_role("button", name="Confirm undo")).click()
    pw.expect(rename).to_be_visible()
    pw.expect(create).to_be_disabled()
    pw.expect(queued).to_have_count(0)
    assert old.is_dir()
    page.context.close()


def test_findability_inbox_refreshes_the_move_after_a_rename(
    browser_factory, rename_server, tmp_path, htmx_ready
):
    root = tmp_path / "harmonist-demo"
    key = "bbbbbbbb-bbbb-4bbb-8bbb-681453846149"
    name = "Angélique Kidjo"
    old = "Angelique Kidjo"
    write_nfo(root, old, key, name)
    shutil.copy(Path(demo.ASSETS_DIR) / "wyld.png", root / old / "artist.png")
    make_album(root, f"{old}/Celia", "aaaaaaaa-aaaa-4aaa-8aaa-681453846149", [name], [key])
    other = make_album(root, "Label/Other", "aaaaaaaa-aaaa-4aaa-8aaa-681453846150", [name], [key])
    page = browser_factory("webkit").new_page(viewport={"width": 390, "height": 844})
    try:
        page.goto(rename_server + "/settings")
        options = page.locator('[name="gardener_findability_review"]')
        pw.expect(options).to_have_count(2)
        options.last.check()
        pw.expect(options.first).not_to_be_checked()
        options.first.check()
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/settings")
        ):
            page.get_by_role("button", name="Save settings").click()
        page.goto(rename_server + "/?tab=inbox")
        group = page.locator("#group-FINDABILITY")
        rename = group.locator('[data-fix="artist-folder"]')
        move = group.locator('[data-fix="album-move"]')
        pw.expect(move).to_contain_text(f"{old}/Other", timeout=20000)
        pw.expect(rename).to_be_visible()
        pw.expect(group.locator("[name=ignore]")).to_have_count(0)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        apply = group.locator(".update-group__apply")
        pw.expect(apply).to_be_disabled()
        htmx_ready(group.get_by_label("All shown")).check()
        pw.expect(apply).to_contain_text("2 changes")
        htmx_ready(apply).click()
        pw.expect(rename).to_have_count(0, timeout=20000)
        pw.expect(move).to_contain_text(f"{name}/Other")
        pw.expect(move).not_to_contain_text(f"{old}/Other")
        pw.expect(move.get_by_role("checkbox")).not_to_be_checked()
        pw.expect(apply).to_be_disabled()
        assert other.is_dir()
        htmx_ready(move.get_by_role("checkbox")).check()
        htmx_ready(apply).click()
        pw.expect(move).to_have_count(0, timeout=20000)
        assert (root / name / "Other/01.m4a").is_file()
        page.goto(f"{rename_server}/artist/{key}")
        history = page.locator('.album-fold[data-fold="artist-history"]')
        if history.get_attribute("open") is None:
            history.locator("summary").press("Enter")
        htmx_ready(history.get_by_role("button", name="Undo album move")).click()
        pw.expect(page.locator("#navidrome-artwork")).to_be_visible()
        page.goto(rename_server + "/?tab=inbox")
        htmx_ready(move.get_by_role("link", name="Label/Other")).click()
        warning = page.locator("#navidrome-artwork")
        pw.expect(warning).to_be_visible()
        with page.expect_response("**/navidrome-warning") as dismissed:
            htmx_ready(warning.get_by_role("checkbox")).check()
        assert dismissed.value.ok
        page.goto(rename_server + "/?tab=inbox")
        pw.expect(page.locator("#task-list")).to_contain_text("need attention")
        pw.expect(group).to_have_count(0)
        assert other.is_dir()
    finally:
        page.context.close()


def test_move_immediately_from_either_page_and_undo_from_history(
    browser_factory, artists_server, artists_root, htmx_ready
):
    root = artists_root / "harmonist-demo"
    artist = "ced621a3-23bd-454d-bc71-4ffaf4b834cb"
    name = "The Travellers"
    write_nfo(root, name, artist, name)
    shutil.copy(Path(demo.ASSETS_DIR) / "wyld.png", root / name / "artist.png")
    make_album(root, f"{name}/Home", "11462613-9411-443c-9b94-f49345749a2d", [name], [artist])
    album = "dac43c97-884d-4c8f-83bd-26175d145c4a"
    original = make_album(root, "Various Artists/Away", album, [name], [artist])
    page = browser_factory("webkit").new_page(viewport={"width": 390, "height": 850})
    errors = []
    page.on("response", lambda r: errors.append(r.url) if r.status >= 500 else None)
    try:
        page.goto(artists_server + "/artists?artist_q=Travellers")
        link = page.locator(f'.artist-card[href^="/artist/{artist}?"]')
        pw.expect(link).to_be_visible(timeout=20000)
        link.click()
        tile = page.locator(".lib-tile", has_text="Disrupts artist artwork")
        pw.expect(tile).to_be_visible(timeout=20000)
        tile.locator('a[href^="/album/"]').click()
        finding = page.locator("#navidrome-artwork")
        action = finding.get_by_role("button", name="Move album")
        pw.expect(action).to_be_visible()
        # The demo comparison adds a banner above the finding. Wait for it
        # before clicking so the summary can't move under the pointer.
        pw.expect(
            page.get_by_text("This release is gone from MusicBrainz", exact=True)
        ).to_be_visible()
        disclosure = finding.get_by_text("Why moving this album helps", exact=True)
        disclosure.click()
        pw.expect(finding.locator("dd")).to_have_text(
            ["Various Artists/Away", "The Travellers/Away"]
        )
        pw.expect(finding.locator("dl")).to_be_visible()
        assert action.bounding_box()["y"] > finding.locator("dl").bounding_box()["y"]
        assert not action.get_attribute("hx-confirm")
        assert original.is_dir()
        with page.expect_response("**/move-albums") as saved:
            htmx_ready(action).click()
        assert saved.value.ok
        pw.expect(finding).to_have_count(0)
        pw.expect(page.locator("#album-identity")).to_contain_text("The Travellers/Away")
        assert not original.exists()
        undo = page.get_by_role("button", name="Undo album move")
        history = page.locator('.album-fold[data-fold="history"]')
        pw.expect(history.locator('button[hx-post$="/move-albums"]')).to_have_count(1)
        if history.get_attribute("open") is None:
            history.locator("summary").press("Enter")
        pw.expect(undo).to_be_visible()
        with page.expect_response("**/move-albums") as restored:
            htmx_ready(undo).click()
        assert restored.value.ok
        pw.expect(finding).to_be_visible()
        page.goto(f"{artists_server}/artist/{artist}")
        pw.expect(finding).to_be_visible()
        pw.expect(tile).to_have_count(1)
        assert (original / "01.m4a").exists()
        with page.expect_response("**/move-albums") as again:
            htmx_ready(action).click()
        assert again.value.ok
        pw.expect(undo).to_be_visible()
        pw.expect(tile).to_have_count(0)
        pw.expect(finding).to_have_count(0)
        with page.expect_response("**/move-albums") as back:
            htmx_ready(undo).click()
        assert back.value.ok
        pw.expect(tile).to_have_count(1)
        assert original.is_dir()
        assert not errors
    finally:
        page.context.close()
