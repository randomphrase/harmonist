"""Manual album checks and the independent opt-in for background lookups."""

import os
import re
from ctypes.util import find_library
from itertools import pairwise

import pytest
from test.e2e.conftest import _run_demo_server

pytestmark = pytest.mark.skipif(os.environ.get("RUN_E2E") != "1", reason="e2e disabled")
playwright_sync = pytest.importorskip("playwright.sync_api")


@pytest.fixture
def audio_server(tmp_path, request):
    scenario = getattr(request, "param", "simulated")
    yield from _run_demo_server(
        tmp_path,
        app_module="test.e2e.acoustid_app:app",
        config_toml=f'[acoustid]\nuser_key="{scenario}"\n',
    )


@pytest.fixture
def damage_server(tmp_path):
    yield from _run_demo_server(
        tmp_path,
        app_module="test.e2e.audio_damage_app:app",
        config_toml='[acoustid]\nuser_key="simulated"\n',
        child_env={"HARMONIST_TEST_DIGITAL_CONTRIBUTION": "linked"},
    )


def test_audio_warning_stacks_and_can_be_restored(browser_factory, damage_server, htmx_ready):
    page = browser_factory("chromium").new_page()
    expect = playwright_sync.expect
    _open_album(page, damage_server)
    mismatch = page.locator(".release-accepted")
    warning = page.locator(".album-page > #album-audio-warning")
    box = warning.get_by_role("checkbox")
    evidence = warning.get_by_text("0:12.571", exact=False)
    expect(mismatch).to_be_visible()
    expect(warning).to_be_hidden()
    check = page.locator("#album-acoustid").get_by_role("button", name="Check audio", exact=True)
    htmx_ready(check).click()
    expect(evidence).to_be_visible()
    expect(page.locator("#album-audio-warning")).to_have_count(1)
    section = page.locator("#album-acoustid")
    expect(section.locator(".audio-detected [role=alert]")).to_have_count(2)
    expect(section.get_by_role("alert")).to_have_count(2)
    expect(section.locator("tbody:visible")).to_have_count(3)
    expect(section.get_by_text("AcoustID checked", exact=True)).to_be_visible()
    expect(section.locator('a[href="#album-audio-warning"]')).to_have_count(0)
    expect(section).not_to_contain_text("0:12.571")
    first, second = warning.locator(".audio-gaps li").all()
    expect(first.get_by_text("0:45.000", exact=False)).to_be_visible()
    expect(second.get_by_text("0:12.932", exact=False)).to_be_visible()
    expect(warning.locator("summary")).to_have_count(1)
    more = first.locator("summary")
    expect(more).to_have_text("2 more intervals")
    last = first.get_by_text("0:55.000–1:07.935", exact=False)
    expect(last).to_be_hidden()
    more.press("Enter")
    expect(last).to_be_visible()
    expect(last).to_contain_text("(≈13 s)")
    more.click()
    expect(last).to_be_hidden()

    def inbox():
        page.goto(damage_server + "/?tab=inbox")
        return page.locator("#group-AUDIO-DAMAGE")

    card = inbox()
    expect(card.get_by_role("checkbox")).to_have_count(0)
    card.get_by_role("link", name="Dingoes", exact=False).click()
    expect(evidence).to_be_visible()
    for width in (1280, 390):
        page.set_viewport_size({"width": width, "height": 850})
        expect(mismatch).to_be_visible()
        assert warning.evaluate("e => e.scrollWidth <= e.clientWidth")
        assert section.evaluate("e => e.scrollWidth <= e.clientWidth")
    with page.expect_response(lambda r: r.url.endswith("/audio-warning")) as saved:
        box.check()
    assert saved.value.ok
    expect(evidence).to_be_hidden()
    expect(mismatch).not_to_be_checked()
    expect(inbox()).to_have_count(0)
    # Dismissal clears the Inbox task but the album remains findable.
    page.goto(damage_server + "/?tab=library")
    audio = page.locator("#library-format-button")
    htmx_ready(audio).press("Enter")
    errors = page.get_by_role("button", name="Decoding errors only", exact=True)
    htmx_ready(errors).press("Space")
    expect(audio).to_contain_text("Audio: Decoding errors")
    expect(page.locator("#library-page")).to_have_attribute("data-total-shown", "1")
    expect(page.locator("#lib-demo-rel-dingoes")).to_be_visible()
    page.reload()
    htmx_ready(audio).click()
    expect(errors).to_have_attribute("aria-pressed", "true")
    htmx_ready(errors).click()
    expect(audio).to_have_text("Audio")
    _open_album(page, damage_server)
    expect(box).to_be_checked()
    expect(evidence).to_be_hidden()
    with page.expect_response(lambda r: r.url.endswith("/audio-warning")) as restored:
        box.uncheck()
    assert restored.value.ok
    expect(evidence).to_be_visible()
    with page.expect_response(lambda r: r.url.endswith("/release-accepted")):
        mismatch.check()
    expect(evidence).to_be_visible()
    expect(inbox()).to_be_visible()
    page.context.close()


def _open_album(page, server):
    """Open the album and wait for its comparison, which fills the sections above
    AcoustID and pushes it down the page. If that lands between a mouse press and
    its release, the button has moved away and isn't clicked."""
    page.goto(f"{server}/album/demo-rel-dingoes")
    page.locator("#album-tracks .tracklist").wait_for()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_personal_key_alone_controls_album_checks(
    browser_factory, audio_server, htmx_ready, engine
):
    page = browser_factory(engine).new_page()
    expect = playwright_sync.expect
    album = f"{audio_server}/album/demo-rel-dingoes"
    settings = f"{audio_server}/settings"
    section = page.get_by_role("region", name="Services")
    save = page.get_by_role("button", name="Save settings")
    page.goto(settings)
    fanart = section.get_by_role("textbox", name="fanart.tv personal key", exact=True)
    field = section.get_by_role("textbox", name="AcoustID personal key", exact=True)
    expect(field).to_have_attribute("type", "text")
    expect(field).to_have_value("simulated")
    expect(field).to_have_attribute("autocomplete", "off")
    checks = section.get_by_role("combobox")
    expect(checks).to_have_count(3)
    for width in (1024, 390):
        page.set_viewport_size({"width": width, "height": 860})
        assert section.evaluate("el => el.scrollWidth <= el.clientWidth")
        boxes = [control.bounding_box() for control in checks.all()]
        assert len({(box["x"], box["width"]) for box in boxes}) == 1
        for name, box in zip(("MusicBrainz", "LRCLIB", "AcoustID"), boxes, strict=True):
            label = section.get_by_text(name, exact=True).bounding_box()
            assert box["y"] <= label["y"] + label["height"] / 2 <= box["y"] + box["height"]
        audio, art = field.bounding_box(), fanart.bounding_box()
        assert audio["x"] == art["x"] and audio["width"] == art["width"]
        assert audio["y"] < art["y"]
        if width == 1024:
            assert audio["y"] == boxes[-1]["y"]
        else:
            assert audio["y"] >= boxes[-1]["y"] + boxes[-1]["height"]

    fanart.fill("artExample")
    field.clear()
    htmx_ready(save).click()
    expect(page.get_by_text("Settings saved", exact=True)).to_be_visible()
    page.goto(album)
    expect(page.locator("#album-acoustid")).to_have_count(0)

    page.goto(settings)
    expect(fanart).to_have_value("artExample")
    expect(field).to_have_value("")
    fanart.clear()
    field.fill("newPersonalKey")
    htmx_ready(save).click()
    expect(page.get_by_text("Settings saved", exact=True)).to_be_visible()
    page.reload()
    expect(fanart).to_have_value("")
    expect(field).to_have_value("newPersonalKey")
    page.goto(album)
    expect(page.get_by_role("button", name="Check audio", exact=True)).to_be_visible()
    page.context.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_audio_title_filename_switch_survives_refresh(
    browser_factory, audio_server, htmx_ready, htmx_complete, engine
):
    page = browser_factory(engine).new_page(viewport={"width": 390, "height": 860})
    _open_album(page, audio_server)
    tracks = page.locator("#album-track-view")
    section = page.locator("#album-acoustid")
    expect = playwright_sync.expect
    expect(tracks.get_by_role("radio", name="Title")).to_be_checked()
    htmx_ready(section.get_by_role("button", name="Check audio", exact=True)).click()
    section.locator("tbody.audio-different").wait_for()

    header = section.locator("thead th").first
    expect(header.get_by_role("radiogroup")).to_be_visible()
    titles = header.get_by_role("radio", name="Title", exact=True)
    filenames = header.get_by_role("radio", name="Filename", exact=True)
    local = section.locator(".audio-different .audio-track")
    local_title = local.get_by_text("Hellmouth Lullaby", exact=True)
    expect(titles).to_be_checked()
    expect(local_title).to_be_visible()
    expect(local.locator(".track-filename")).to_be_hidden()
    filenames.press("Space")
    identifiers = section.get_by_label("Show identifiers")
    identifiers.check()
    expect(section.locator("tbody:visible")).to_have_count(3)
    expect(local.locator(".track-filename")).to_be_visible()
    expect(local.locator(".track-filename")).to_have_text("02 Hellmouth Lullaby.m4a")
    expect(local_title).to_be_hidden()
    assert local.inner_text().count("02") == 1
    expect(tracks.get_by_role("radio", name="Title")).to_be_checked()
    expect(section.get_by_role("link", name="Hellmouth Lullaby (live)")).to_be_visible()
    assert section.evaluate("el => el.scrollWidth <= el.clientWidth")

    # Filename is already selected. Check it after the cached result has been redrawn.
    with (
        page.expect_response(lambda r: r.request.method == "GET" and r.url.endswith("/acoustid")),
        htmx_complete(page, "acoustid-results"),
    ):
        htmx_ready(page.locator(".mb-reread").first).click()
    refresh = section.get_by_role("button", name="Check audio again with AcoustID")
    expect(filenames).to_be_checked()
    htmx_ready(refresh).click()
    expect(section.get_by_role("alert")).to_contain_text("Showing the result from")
    expect(filenames).to_be_checked()
    expect(identifiers).to_be_checked()
    expect(section.locator("tbody:visible")).to_have_count(3)
    expect(local.locator(".track-filename")).to_be_visible()
    titles.press("Space")
    expect(local_title).to_be_visible()
    expect(local.locator(".track-filename")).to_be_hidden()
    page.context.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
@pytest.mark.parametrize("audio_server", ["agreement"], indirect=True)
@pytest.mark.parametrize("sections_open", [False])
def test_consistent_album_folds_to_its_summary(
    browser_factory, audio_server, htmx_ready, engine, sections_open
):
    page = browser_factory(engine).new_page()
    _open_album(page, audio_server)
    section = page.locator("#album-acoustid")
    expect = playwright_sync.expect
    heading = section.locator(".album-fold__head")
    heading.click()
    htmx_ready(section.get_by_role("button", name="Check audio", exact=True)).click()
    consistent = "All 3 tracks are consistent with their MusicBrainz recordings."
    expect(section.get_by_role("status").filter(has_text=consistent)).to_be_visible()
    # Opening the section is the one step to the details (#1277).
    table = section.locator("table")
    expect(table.locator("tbody:visible")).to_have_count(3)
    expect(section.get_by_label("Show identifiers")).to_be_visible()
    first, second, third = table.locator("tbody").all()
    demo = third.get_by_text("Cordelia’s Theme (demo)")
    live = second.get_by_text("Hellmouth Lullaby (live)")
    expect(demo).to_be_hidden()
    expect(live).to_be_hidden()
    expect(first.locator("summary")).to_have_count(0)
    scores = third.locator(".audio-score a:visible")
    expect(scores).to_have_text(["0.976 ↗"])
    expect(third.locator(".audio-recording:visible")).to_have_count(1)
    expect(third.locator(".audio-detected:visible")).to_contain_text("Same recording")
    more = third.locator("summary")
    expect(more).to_contain_text("1 other linked recording · 2 other fingerprint matches")
    more.press("Space")
    expect(demo).to_be_visible()
    expect(live).to_be_hidden()
    expect(scores).to_have_text(["0.976 ↗", "0.913 ↗", "0.908 ↗"])
    expect(third.get_by_text("Fingerprint matched, no recording linked")).to_be_visible()
    page.set_viewport_size({"width": 390, "height": 860})
    assert section.evaluate("el => el.scrollWidth <= el.clientWidth")
    more.click()
    expect(demo).to_be_hidden()
    expect(third.locator("tr:visible")).to_have_count(1)
    second.locator("summary").click()
    expect(live).to_be_visible()
    expect(demo).to_be_hidden()
    heading.click()
    expect(table).to_be_hidden()
    expect(section.locator("#acoustid-digest")).to_have_text(consistent)
    page.context.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
@pytest.mark.parametrize("audio_server", ["agreement"], indirect=True)
def test_opened_results_survive_a_later_comparison(
    browser_factory, audio_server, tmp_path, htmx_ready, htmx_complete, engine
):
    page = browser_factory(engine).new_page()
    held = []

    def hold(route):
        # The server finishes, which stores the release the tracks are compared with.
        held.append((route, route.fetch()))
        page.evaluate("window.comparisonHeld = true")

    page.route("**/library/demo-rel-dingoes/compare", hold)
    page.goto(f"{audio_server}/album/demo-rel-dingoes")
    page.wait_for_function("window.comparisonHeld === true")
    section = page.locator("#album-acoustid")
    expect = playwright_sync.expect
    htmx_ready(section.get_by_role("button", name="Check audio", exact=True)).click()
    third = section.locator("tbody").nth(2)
    demo = third.get_by_text("Cordelia’s Theme (demo)")
    expect(demo).to_be_hidden()
    third.locator("summary").click()
    expect(demo).to_be_visible()

    route, response = held.pop()
    with htmx_complete(page, "acoustid-results"):
        route.fulfill(response=response)
    expect(demo).to_be_visible()

    # Without the first file the others move up a row. The open list goes with its track.
    [first] = (tmp_path / "harmonist-demo").glob("Dingoes Ate My Baby/*/01 *")

    # Wait for the recheck to leave the page. Otherwise a status poll can
    # notice the missing file and reload the whole page before the click.
    def remove_first(route):
        if route.request.method == "POST":
            first.unlink()
        route.continue_()

    page.route("**/album/demo-rel-dingoes/acoustid", remove_first)
    htmx_ready(section.get_by_role("button", name="Check audio again with AcoustID")).click()
    expect(section.locator("tbody")).to_have_count(2)
    second, third = section.locator("tbody").all()
    expect(second.locator("summary")).to_contain_text("02 Hellmouth Lullaby.m4a")
    expect(second.get_by_text("Hellmouth Lullaby (live)")).to_be_hidden()
    expect(third.locator("summary")).to_contain_text("03 Cordelia")
    expect(third.locator("summary")).to_contain_text(
        "1 other linked recording · 1 other fingerprint match"
    )
    expect(third.locator(".audio-score a:visible")).to_have_text(["0.976 ↗", "0.913 ↗"])
    expect(third.get_by_text("Cordelia’s Theme (demo)")).to_be_visible()
    page.context.close()


@pytest.mark.parametrize("audio_server", ["unlinked"], indirect=True)
def test_missing_recording_links_stay_visible(browser_factory, audio_server, htmx_ready):
    page = browser_factory("chromium").new_page()
    _open_album(page, audio_server)
    section = page.locator("#album-acoustid")
    expect = playwright_sync.expect
    htmx_ready(section.get_by_role("button", name="Check audio", exact=True)).click()
    row = section.locator("tbody").nth(1)
    expect(row.get_by_text("Fingerprint matched, no recording linked")).to_be_visible()
    expect(row.get_by_role("link", name="View fingerprints")).to_be_visible()
    expect(row.locator("summary")).to_have_count(0)
    expect(section).to_contain_text("1 track couldn’t be compared.")
    expect(section.locator("tbody:visible")).to_have_count(3)
    expect(section.locator(".audio-different")).to_have_count(0)
    page.context.close()


def test_only_explicit_checks_send_fingerprints(browser_factory, audio_server, htmx_ready):
    page = browser_factory("chromium").new_page()
    posts = []
    page.on(
        "request",
        lambda r: (
            posts.append(r.url) if r.method == "POST" and r.url.endswith("/acoustid") else None
        ),
    )
    _open_album(page, audio_server)
    section = page.locator("#album-acoustid")
    check = section.get_by_role("button", name="Check audio", exact=True)
    expect = playwright_sync.expect
    identifiers = section.get_by_label("Show identifiers")
    expect(identifiers).to_have_count(0)
    htmx_ready(check).click()
    table = section.get_by_role("table")
    expect(table).to_be_visible()
    expect(table.locator("tbody:visible")).to_have_count(3)
    expect(identifiers).to_have_attribute("aria-controls", "audio-table")
    expect(section).to_contain_text("2 of 3 tracks agree with MusicBrainz.")
    expect(section).to_contain_text("1 possible mismatch.")
    headers = [
        "Title Filename",
        "Fingerprint similarity",
        "Linked by AcoustID",
        "Expected on MusicBrainz",
    ]
    previews = find_library("chromaprint")
    if previews:
        headers.insert(1, "File fingerprint")
    expect(table.get_by_role("columnheader")).to_have_text(headers)
    changed = section.locator(".audio-different")
    expect(changed).to_be_visible()
    expect(table.locator("tbody .audio-score").first).to_contain_text("0.983")
    local = changed.locator(".audio-track")
    linked = changed.locator(".audio-detected")
    expected = changed.locator(".audio-expected")
    expect(local).to_contain_text("02 Hellmouth Lullaby")
    expect(local.get_by_text("File length 0:01", exact=True)).to_be_visible()
    expect(expected.get_by_text("Release track length 0:01", exact=True)).to_be_visible()
    expect(linked.get_by_text("Expected recording not listed")).to_be_visible()
    expect(linked.get_by_role("link", name="Hellmouth Lullaby (live)")).to_be_visible()
    expect(expected.get_by_role("link", name="Hellmouth Lullaby", exact=True)).to_be_visible()
    score = changed.locator(".audio-score")
    expect(score.get_by_role("link", name="0.951 fingerprint match with AcoustID")).to_be_visible()
    cells = [local, score, linked, expected]
    if previews:
        expect(section.get_by_role("img", name=re.compile("Local fingerprint"))).to_have_count(3)
        cells.insert(1, changed.get_by_role("img"))
    for width in (1536, 1000, 815):
        page.set_viewport_size({"width": width, "height": 900})
        refresh_y = section.locator("#check-audio").bounding_box()["y"]
        assert refresh_y < identifiers.bounding_box()["y"] < table.bounding_box()["y"]
        boxes = [cell.bounding_box() for cell in cells]
        assert all(a["x"] + a["width"] <= b["x"] for a, b in pairwise(boxes))
        assert section.evaluate("el => el.scrollWidth <= el.clientWidth")
        number = local.get_by_text("02", exact=True)
        assert number.evaluate("""el => {
            const digits = document.createRange()
            digits.selectNodeContents(el)
            return digits.getClientRects().length === 1
        }""")
    assert not re.search(r"[a-f0-9]{8}…", section.inner_text())
    identifiers.check()
    for cell in (".audio-expected", ".audio-recording", ".audio-score"):
        link = changed.locator(f"{cell} .audio-uuid")
        expect(link).to_be_visible()
        assert link.inner_text() == link.get_attribute("title")[:8] + "…"
    page.set_viewport_size({"width": 390, "height": 820})
    assert section.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert local.bounding_box()["y"] < score.bounding_box()["y"] < linked.bounding_box()["y"]
    assert linked.bounding_box()["x"] < expected.bounding_box()["x"]
    identifiers.uncheck()
    expect(expected.locator(".audio-uuid")).to_be_hidden()
    page.set_viewport_size({"width": 1200, "height": 860})
    assert len(posts) == 1
    page.reload()
    page.locator("#album-tracks .tracklist").wait_for()
    refresh = section.get_by_role("button", name="Check audio again with AcoustID")
    htmx_ready(refresh).wait_for()
    expect(table).to_be_visible()
    # Hold a passive read after the MB refresh. A real click should take
    # precedence even if a slow file server hasn't returned the cache yet.
    held = []

    def hold_cache(route):
        if route.request.method == "GET":
            held.append(route)
        else:
            route.continue_()

    page.route("**/acoustid", hold_cache)
    with page.expect_request(lambda r: r.method == "GET" and r.url.endswith("/acoustid")):
        htmx_ready(page.locator(".mb-reread").first).click()
    playwright_sync.expect(refresh).to_be_visible()
    assert len(posts) == 1
    with page.expect_response(
        lambda r: r.request.method == "POST" and r.url.endswith("/acoustid")
    ) as refresh_response:
        htmx_ready(refresh).click()
    assert refresh_response.value.ok
    expect(section.get_by_role("alert")).to_contain_text("Showing the result from")
    expect(changed.get_by_role("link", name="Hellmouth Lullaby (live)")).to_be_visible()
    expect(table).to_be_visible()
    assert len(held) == 1
    held.pop().continue_()
    assert len(posts) == 2
    page.context.close()


@pytest.mark.parametrize("audio_server", ["unlinked"], indirect=True)
@pytest.mark.parametrize(("engine", "width"), [("chromium", 1280), ("webkit", 390)])
def test_library_coverage_review_and_return(
    browser_factory, audio_server, htmx_ready, engine, width
):
    page = browser_factory(engine).new_page(viewport={"width": width, "height": 850})
    expect = playwright_sync.expect
    _open_album(page, audio_server)
    htmx_ready(page.get_by_role("button", name="Check audio", exact=True)).click()
    page.locator("#album-acoustid tbody").first.wait_for()
    page.goto(f"{audio_server}/?tab=library&q=Dingoes")
    menu = page.locator("#library-acoustid-menu")
    button = page.locator("#library-acoustid-button")
    htmx_ready(button).click()
    option = menu.get_by_role("link", name="All coverage gaps 1")
    expect(option).to_be_in_viewport()
    htmx_ready(option).click()
    tile = page.locator("#lib-demo-rel-dingoes")
    expect(tile).to_contain_text("1 file")
    expect(page.get_by_label("Library filters", exact=True)).to_contain_text(
        "Possible release mismatch"
    )
    order = page.get_by_role("combobox", name="Sort coverage gaps")
    htmx_ready(order).select_option(label="Fewest affected files")
    expect(page).to_have_url(re.compile("acoustid-fewest"))
    single = page.get_by_role("button", name="Just one gap", exact=True)
    htmx_ready(single).click()
    expect(single).to_have_attribute("aria-pressed", "true")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    tile.click()
    page.get_by_role("link", name="← Back to library", exact=True).click()
    expect(single).to_have_attribute("aria-pressed", "true")
    expect(order.locator("option:checked")).to_have_text("Fewest affected files")
    expect(page.locator("#library-search")).to_have_value("Dingoes")
    htmx_ready(button).click()
    htmx_ready(menu.get_by_role("link", name="No recording linked 1")).click()
    expect(button).to_contain_text("No recording linked")
    expect(single).to_have_attribute("aria-pressed", "true")
    htmx_ready(button).click()
    htmx_ready(menu.get_by_role("link", name="Any AcoustID status")).click()
    expect(page.locator("#library-coverage")).to_have_count(0)
    expect(page).not_to_have_url(re.compile("acoustid-"))
    expect(page.locator("#library-search")).to_have_value("Dingoes")
    page.context.close()


@pytest.mark.parametrize(("engine", "width"), [("chromium", 1280), ("webkit", 390)])
def test_library_acoustid_menu_and_return(browser_factory, audio_server, htmx_ready, engine, width):
    page = browser_factory(engine).new_page(viewport={"width": width, "height": 900})
    expect = playwright_sync.expect
    _open_album(page, audio_server)
    htmx_ready(page.get_by_role("button", name="Check audio", exact=True)).click()
    page.locator("#album-acoustid tbody.audio-different").wait_for()
    page.goto(f"{audio_server}/?tab=library&limit=1")
    button = page.locator("#library-acoustid-button")
    menu = page.locator("#library-acoustid-menu")
    expect(button).to_be_visible()
    htmx_ready(button).click()
    option = menu.get_by_role("link", name="Possible track mismatch 1")
    expect(option).to_be_in_viewport()
    htmx_ready(option).click()
    expect(button).to_contain_text("Possible track mismatch")
    expect(page.locator("#library-page")).to_have_attribute("data-total-shown", "1")
    page.locator("#lib-demo-rel-dingoes").click()
    page.get_by_role("link", name="← Back to library", exact=True).click()
    expect(button).to_contain_text("Possible track mismatch")
    htmx_ready(button).click()
    htmx_ready(menu.get_by_role("link", name="Any AcoustID status")).click()
    expect(button).not_to_contain_text("Possible track mismatch")
    expect(page.get_by_role("link", name="Next →", exact=True)).to_be_visible()
    page.context.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_background_audio_opt_in(browser_factory, audio_server, htmx_ready, engine):
    page = browser_factory(engine).new_page(viewport={"width": 390, "height": 880})
    page.goto(f"{audio_server}/settings")
    expect = playwright_sync.expect
    control = page.get_by_role("combobox", name="AcoustID background updates")
    key = page.get_by_role("textbox", name="AcoustID personal key")
    save = page.get_by_role("button", name="Save settings")
    status = page.locator("#acoustid-check-status")
    expect(control).to_have_value("off")
    expect(key).to_have_value("simulated")
    control.select_option(label="On")
    htmx_ready(save).click()
    expect(status).to_contain_text("files checked")
    expect(status).to_contain_text("Next")
    expect(page.get_by_role("combobox", name="MusicBrainz background updates")).to_have_value("off")
    page.reload()
    expect(control).to_have_value("on")
    key.clear()
    htmx_ready(save).click()
    expect(page.get_by_text("Settings saved", exact=True)).to_be_visible()
    expect(status).to_have_count(0)
    expect(control).to_have_value("off")
    expect(key).to_have_value("")
    page.context.close()
