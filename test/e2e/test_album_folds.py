"""The album page's sections fold, open for a finding, and stay as left (#1277)."""

import os

import pytest
from mutagen.mp4 import MP4
from test.e2e.conftest import _run_demo_server

pytestmark = pytest.mark.skipif(os.environ.get("RUN_E2E") != "1", reason="e2e disabled")
pw = pytest.importorskip("playwright.sync_api")


@pytest.fixture
def sections_open():
    return False


@pytest.fixture
def demo(tmp_path):
    """The demo, with an album that fills all seven sections. Its album tags
    match, its tracks differ, and one of them has no artwork."""
    for base in _run_demo_server(
        tmp_path,
        app_module="test.e2e.acoustid_app:app",
        config_toml='[acoustid]\nuser_key="simulated"\n',
    ):
        folder = next((tmp_path / "harmonist-demo").glob("Dingoes*/Little*"))
        audio = MP4(folder / "01 Pavlov's Bell.m4a")
        audio["©lyr"] = ["[00:01.00]A bell rings"]
        audio.save()
        yield base, folder


def _open(page):
    return page.locator(".album-fold[open]").evaluate_all("folds => folds.map(f => f.dataset.fold)")


def _heading(page, name):
    return page.locator(f'[data-fold="{name}"] > summary h2')


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_sections_open_for_a_finding_and_otherwise_stay_as_left(
    browser_factory, demo, htmx_ready, htmx_complete, engine
):
    base, _ = demo
    page = browser_factory(engine).new_page(viewport={"width": 1280, "height": 900})
    expect = pw.expect
    page.goto(f"{base}/album/demo-rel-dingoes")
    # Artwork's finding arrives with the comparison; Tracks starts open.
    expect(page.locator("#artwork-digest")).to_have_text("1 image · 1 gap")
    expect(page.locator(".album-fold")).to_have_count(7)
    assert _open(page) == ["tracks", "artwork"]
    expect(page.locator("#album-digest")).to_have_text("All 18 album tags match")
    expect(page.locator('[data-fold="lyrics"] .album-fold__digest')).to_have_text(
        "1 track · 1 synced"
    )
    digest = page.locator("#acoustid-digest")
    expect(digest).to_have_text("Not checked")

    # A heading works from the keyboard, and AcoustID's finding is reported on
    # it once a check has made one.
    words = page.locator("#album-lyrics [data-line]", has_text="A bell rings")
    page.locator('[data-fold="lyrics"] > summary').press("Enter")
    expect(words).to_be_visible()
    _heading(page, "acoustid").click()
    htmx_ready(page.locator("#check-audio")).click()
    mismatch = page.locator(".audio-different")
    expect(mismatch).to_be_visible()

    # Folded away, a finding stays away while the page is up, even as a newer
    # comparison redraws the sections, and its heading still reports it.
    _heading(page, "acoustid").click()
    _heading(page, "tracks").click()
    expect(digest).to_contain_text("1 possible mismatch.")
    expect(page.locator("#tracks-digest")).to_contain_text("3 of 3 tracks differ")
    with htmx_complete(page, "acoustid-results"):
        htmx_ready(page.get_by_role("button", name="Read this release from MusicBrainz")).click()
    assert _open(page) == ["lyrics", "artwork"]

    # The next visit opens the findings again. Lyrics has none: it is open
    # because it was left open, though it arrives with a later response.
    page.reload()
    expect(mismatch).to_be_visible()
    expect(words).to_be_visible()
    assert _open(page) == ["tracks", "lyrics", "artwork", "acoustid"]
    page.context.close()


def test_a_section_left_folded_stays_folded_without_a_finding(browser_factory, demo):
    base, _ = demo
    page = browser_factory("chromium").new_page()
    page.goto(base)
    # An album MusicBrainz has nothing to say about yet.
    href = page.locator('#panel-inbox a[href^="/album/"]').first.get_attribute("href")
    page.goto(f"{base}{href}")
    assert "tracks" in _open(page)
    _heading(page, "tracks").click()
    page.reload()
    pw.expect(page.locator("#artwork-digest")).not_to_have_text("Reading artwork…")
    assert "tracks" not in _open(page)
    page.context.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_what_leads_into_a_folded_section_opens_it(browser_factory, demo, engine):
    base, folder = demo
    page = browser_factory(engine).new_page()
    expect = pw.expect
    page.goto(f"{base}/album/demo-rel-dingoes")
    row = page.locator("#album-artwork .art-row").first
    expect(row).to_be_visible()
    _heading(page, "artwork").click()
    expect(row).to_be_hidden()

    # The tracklist's mark for a track with no artwork links to its row.
    page.locator('#album-tracks a[href^="#art-row-"]').first.click()
    expect(row).to_be_visible()

    # Apply sits above the sections, and a refusal is explained in this one.
    _heading(page, "artwork").click()
    expect(row).to_be_hidden()

    # Change the file after submission, before the server checks the preview.
    # A status poll could otherwise reload the page with a fresh preview first.
    def change_cover(route):
        audio = MP4(folder / "01 Pavlov's Bell.m4a")
        del audio["covr"]
        audio.save()
        route.continue_()

    page.route("**/album/demo-rel-dingoes/artwork/update", change_cover, times=1)
    page.locator(".album-artwork-apply").evaluate("form => form.requestSubmit()")
    expect(page.locator("#album-artwork")).to_contain_text("nothing was written")
    expect(page.locator("#album-artwork").get_by_text("changed after the page")).to_be_visible()
    page.context.close()


def test_a_link_to_a_folded_section_opens_it(browser_factory, album_formats_server):
    # Unlike a link to something inside it, which some browsers open alone.
    page = browser_factory("chromium").new_page()
    page.goto(f"{album_formats_server}/album/demo-rel-electric-mayhem")
    table = page.locator("#album-tracks .track-diff")
    pw.expect(table).to_be_visible()
    _heading(page, "tracks").click()
    pw.expect(table).to_be_hidden()
    page.locator('#album-identity a[href="#album-tracks"]').click()
    pw.expect(table).to_be_visible()
    page.context.close()


@pytest.mark.parametrize("width", [1280, 390])
def test_a_sections_controls_share_its_heading_line_without_folding_it(
    browser_factory, demo, htmx_ready, width
):
    base, _ = demo
    page = browser_factory("chromium").new_page(viewport={"width": width, "height": 900})
    expect = pw.expect
    page.goto(f"{base}/album/demo-rel-dingoes")
    expect(page.locator("#album-artwork .art-embiggen")).to_be_visible()
    for name in ("album", "history", "acoustid"):
        _heading(page, name).click()
    controls = {
        "tracks": page.locator("#album-tracks").get_by_text("Show identifiers"),
        "artwork": page.locator(".art-embiggen"),
        "acoustid": page.locator("#check-audio"),
        "history": page.get_by_text("Show details"),
    }
    if width == 1280:
        controls["album"] = page.locator("#album-tags .mb-reread")
    for name, control in controls.items():
        head, box = _heading(page, name).bounding_box(), control.bounding_box()
        level = abs((head["y"] + head["height"] / 2) - (box["y"] + box["height"] / 2)) < 8
        assert level == (width == 1280), name
    for name in ("tracks", "history"):
        controls[name].click()
        assert name in _open(page)
    # The rest of the line is still the heading's: a click there folds it.
    for name in controls:
        page.locator(f'[data-fold="{name}"] > summary').click(position={"x": 160, "y": 26})
        assert name not in _open(page), name
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.context.close()
