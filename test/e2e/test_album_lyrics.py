"""The Lyrics section must land beside Tracks after the HTMX comparison."""

import os
import shutil

import pytest
from mutagen.flac import FLAC
from mutagen.id3 import ID3, USLT
from mutagen.mp4 import MP4
from test.e2e.conftest import _reset_demo_library, _run_demo_server

from harmonist.formats.m4a import ATOM_MB_RELEASE_TRACK_ID
from harmonist.formats.mp3 import TXXX_RELEASE_TRACK_ID

pytestmark = pytest.mark.skipif(os.environ.get("RUN_E2E") != "1", reason="e2e disabled")
pw = pytest.importorskip("playwright.sync_api")
LONG_TITLE = "Pavlov's Bell (Live at the Sunnydale High School Auditorium)"


@pytest.fixture
def lyrics_server(public_demo_server, reset_public_demo_server):
    """Keep edited tags, LRC files and preferences local to one browser case."""
    return reset_public_demo_server, public_demo_server[1]


@pytest.fixture(scope="module")
def record_links_server(tmp_path_factory):
    root = tmp_path_factory.mktemp("lyrics-links")
    for base in _run_demo_server(root, app_module="test.e2e.lyrics_links_app:app"):
        yield base, root / "harmonist-demo"


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_all_no_lyrics_folds_for_this_album_only(
    browser_factory, record_links_server, htmx_ready, engine
):
    base, _ = record_links_server
    _reset_demo_library(base)
    page = browser_factory(engine).new_page()
    album = f"{base}/album/demo-rel-blues-brothers"
    section = page.locator("#album-lyrics")
    digest = section.locator("#lyrics-digest")
    works = section.locator("[data-current] a.mbid")
    # The browser remembers Lyrics open. The work evidence arrives with the comparison.
    page.goto(album)
    pw.expect(htmx_ready(works)).to_have_count(3)
    pw.expect(digest).to_be_visible()
    pw.expect(digest).to_have_text("All tracks marked “No lyrics”")
    assert page.evaluate("localStorage.getItem('harmonist-album-fold-lyrics')") == "open"
    section.locator("summary").press("Enter")
    pw.expect(works.first).to_be_visible()
    pw.expect(section.get_by_role("button", name="Find lyrics")).to_have_count(0)
    # The keyboard focus ring around the heading must clear the first title.
    header = section.locator("summary").bounding_box()
    assert (
        section.locator(".lyric-heading").first.bounding_box()["y"] > header["y"] + header["height"]
    )

    # Don't fold a mixed album and then open it again as someone clicks.
    held = []
    compare = "**/library/demo-rel-dingoes/compare"
    page.route(compare, lambda route: held.append(route), times=1)
    with page.expect_request(compare):
        page.goto(f"{base}/album/demo-rel-dingoes")
    pw.expect(section.locator("#lyrics-local")).to_be_visible()
    held.pop().continue_()
    pw.expect(section.get_by_role("button", name="Find lyrics")).to_be_visible()
    # An explicit link takes precedence over folding when the comparison arrives.
    page.goto(album + "#album-lyrics")
    pw.expect(htmx_ready(works.last)).to_be_visible()
    page.context.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_record_links_follow_the_excerpt_and_keep_the_draft(
    browser_factory, record_links_server, engine
):
    base, root = record_links_server
    _reset_demo_library(base)
    audio = MP4(next(root.glob("Dingoes*/Little*/01 Pavlov's Bell.m4a")))
    audio["©lyr"] = ["Local words"]
    audio.save()
    context = browser_factory(engine).new_context()
    page = context.new_page()
    visits = []

    def record_page(route):
        visits.append(route.request.url)
        route.fulfill(content_type="text/html", body="Record")

    context.route("https://lrclib.net/**", record_page)
    page.goto(f"{base}/album/demo-rel-dingoes")
    section = page.locator("#album-lyrics")
    section.get_by_role("button", name="Find lyrics").click()
    row = section.locator("[data-lyric-row]").first
    draft = row.locator("[data-next]")
    picker = section.locator("[data-lyric-panel]:visible")
    pw.expect(draft.locator("[data-read]")).to_be_visible()
    picker.get_by_role("button", name="Next version").click()
    offered = picker.locator("[data-version]:visible")
    pw.expect(offered.locator("[data-read]")).to_contain_text("Can you hear us")
    # Each pending preview adds its digest to the draft when it arrives.
    pending = section.locator("[data-picked] .lyrics-preview button[hx-post]")
    pw.expect(pending).to_have_count(0)
    changes = section.locator("#lyrics-changes")
    before = changes.input_value()
    assert not visits

    def follow(source, record):
        link = source.get_by_role("link", name=f"LRCLIB #{record}")
        pw.expect(link).to_be_visible()
        with context.expect_page() as opened:
            link.click()
        pw.expect(opened.value).to_have_url(f"https://lrclib.net/tracks/{record}")
        opened.value.close()
        assert changes.input_value() == before

    follow(offered, 2)
    follow(draft, 1)
    dialog = section.get_by_role("dialog")
    for source, record in [(offered, 2), (draft, 1)]:
        source.locator("[data-read]").click()
        follow(dialog, record)
        dialog.get_by_role("button", name="Close").click()
    row.locator("[data-current] [data-read]").click()
    pw.expect(dialog).to_contain_text("Local words")
    pw.expect(dialog.get_by_role("link")).to_have_count(0)
    dialog.get_by_role("button", name="Close").click()
    assert visits == [f"https://lrclib.net/tracks/{i}" for i in (2, 1, 2, 1)]

    section.get_by_role("button", name="Apply lyrics").click()
    current = section.locator("[data-current]").first
    pw.expect(current.get_by_role("link", name="LRCLIB #1")).to_be_visible()
    section.get_by_role("button", name="Find lyrics").click()
    pw.expect(picker).to_be_visible()
    pw.expect(pending).to_have_count(0)
    before = changes.input_value()
    follow(current, 1)
    current.locator("[data-read]").click()
    pw.expect(dialog).to_contain_text("Embedded")
    follow(dialog, 1)
    context.close()


@pytest.mark.parametrize("engine,width", [("chromium", 1240), ("webkit", 390)])
def test_next_language_survives_previews_and_only_applies_to_one_track(
    browser_factory, lyrics_server, engine, width
):
    base, _ = lyrics_server
    page = browser_factory(engine).new_page(viewport={"width": width, "height": 820})
    page.goto(f"{base}/album/demo-rel-dingoes")
    section = page.locator("#album-lyrics")
    pending = []
    page.route("**/lyrics/1", lambda route: pending.append(route), times=1)
    with page.expect_request("**/lyrics/1"):
        section.get_by_role("button", name="Find lyrics").click()
    rows = section.locator("[data-lyric-row]")
    language = rows.first.locator("[data-lyric-language]")
    pw.expect(language).to_have_text("English")
    pw.expect(rows.nth(1).locator("[data-lyric-language]")).to_have_text("Undetermined")
    pw.expect(rows.last.locator("[data-lyric-language]")).to_be_hidden()
    language.press("Enter")
    dialog = section.get_by_role("dialog", name="Lyric languages")
    search = dialog.get_by_role("searchbox")
    pw.expect(search).to_be_focused()
    search.fill("French")
    french = dialog.get_by_role("button", name="French fra", exact=True)
    pw.expect(french).to_be_visible()
    assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
    french.press("Enter")
    pw.expect(dialog.get_by_role("button", name="Remove French")).to_be_visible()
    dialog.get_by_role("button", name="Done").click()
    pw.expect(language.locator("[data-code]")).to_have_text(["English", "French"])
    pending.pop().continue_()
    pw.expect(rows.first.locator("[data-next] [data-read]")).to_be_visible()
    pw.expect(language.locator("[data-code]")).to_have_text(["English", "French"])
    language.click()
    dialog.get_by_role("button", name="Remove English").click()
    search.fill("jpn")
    dialog.get_by_role("button", name="Japanese jpn", exact=True).click()
    dialog.get_by_role("button", name="Done").click()
    pw.expect(language.locator("[data-code]")).to_have_text(["French", "Japanese"])
    language.click()
    dialog.get_by_role("button", name="Remove French").click()
    dialog.get_by_role("button", name="Remove Japanese").click()
    pw.expect(dialog.get_by_text("Undetermined", exact=True)).to_be_visible()
    page.keyboard.press("Escape")
    pw.expect(language.locator("[data-code]")).to_have_text(["French", "Japanese"])
    section.get_by_role("button", name="Apply lyrics").click()
    current = section.locator("#lyrics-local [data-current]")
    pw.expect(current.first).to_contain_text("French")
    pw.expect(current.first).to_contain_text("Japanese")
    pw.expect(current.nth(1)).not_to_contain_text("French")
    section.get_by_role("button", name="Find lyrics").click()
    pw.expect(rows.first.get_by_role("radio")).to_be_checked()
    section.locator("[data-lyric-panel]:visible [data-choose]").click()
    pw.expect(language.locator("[data-code]")).to_have_text(["French", "Japanese"])
    page.context.close()


def test_multiple_languages_stands_alone_in_the_lyrics_picker(browser_factory, lyrics_server):
    base, _ = lyrics_server
    page = browser_factory("webkit").new_page(viewport={"width": 390, "height": 820})
    page.goto(f"{base}/album/demo-rel-dingoes")
    section = page.locator("#album-lyrics")
    section.get_by_role("button", name="Find lyrics").click()
    language = section.locator("[data-lyric-row]").first.locator("[data-lyric-language]")
    pw.expect(language).to_have_text("English")
    language.click()
    dialog = section.get_by_role("dialog", name="Lyric languages")
    selected = dialog.locator("[data-selected-languages] [data-code] span:first-child")

    def add(query, option):
        dialog.get_by_role("searchbox").fill(query)
        dialog.get_by_role("button", name=option, exact=True).click()

    add("art", "Artificial (Other) art")
    pw.expect(selected).to_have_text(["English", "Artificial (Other)"])
    add("multiple", "Multiple languages mul")
    pw.expect(selected).to_have_text(["Multiple languages"])
    dialog.get_by_role("button", name="Done").click()
    pw.expect(language).to_have_text("Multiple languages")
    language.click()
    add("artificial", "Artificial (Other) art")
    pw.expect(selected).to_have_text(["Artificial (Other)"])
    dialog.get_by_role("button", name="Done").click()
    pw.expect(language).to_have_text("Artificial (Other)")
    page.context.close()


def test_timing_draft_keeps_the_frame_and_can_be_declined(browser_factory, lyrics_server):
    base, root = lyrics_server
    path = min((root / "Stillwater" / "Fever Dog").glob("*.mp3"))
    tags = ID3(path)
    words = (
        "The house lights dim\nThe bassist counts to four\n"
        "A snare drum wakes the neighbours\nAnd the crowd calls out for more"
    )
    tags.add(USLT(encoding=3, lang="XXX", desc="Original", text=words))
    tags.add(USLT(encoding=3, lang="fra", desc="", text="Des mots différents"))
    tags.save()
    page = browser_factory("webkit").new_page(viewport={"width": 390, "height": 850})
    page.goto(f"{base}/album/demo-rel-fever-std")
    finder = page.locator("#lyrics-finder")
    search = finder.get_by_role("button", name="Find lyrics")
    search.click()
    copy = finder.locator("[data-target]").filter(has_text="Original")
    draft = copy.locator("[data-next]")
    pw.expect(draft).to_contain_text("Same words")
    pw.expect(draft.locator("[data-lyric-language]")).to_have_text("XXX")
    panel = finder.locator("[data-lyric-panel]:visible")
    panel.get_by_role("checkbox").check()
    pw.expect(draft).to_be_hidden()
    panel.get_by_role("checkbox").uncheck()
    pw.expect(draft).to_be_hidden()
    finder.get_by_role("button", name="Cancel").click()
    search.click()
    pw.expect(draft).to_contain_text("Same words")
    finder.get_by_role("button", name="Apply lyrics").click()
    pw.expect(search).to_be_visible()
    tags = ID3(path)
    assert tags["USLT:Original:XXX"].text.startswith("[00:00]")
    assert tags["USLT::fra"].text == "Des mots différents"
    page.context.close()


def test_copy_suggestions_wait_for_words_and_respect_edits(browser_factory, record_links_server):
    base, root = record_links_server
    _reset_demo_library(base)
    file = next(root.glob("Dingoes*/Little*/01 Pavlov's Bell.m4a"))
    audio = MP4(file)
    audio["©nam"] = ["Timing test"]
    audio["©lyr"] = ["Translation", "[00:01]Two words"]
    audio.save()
    page = browser_factory().new_page()
    page.goto(f"{base}/album/demo-rel-dingoes")
    finder = page.locator("#lyrics-finder")
    held = []
    page.route("**/lyrics/5", lambda route: held.append(route), times=1)
    with page.expect_request("**/lyrics/5", timeout=10000):
        finder.get_by_role("button", name="Find lyrics").click()
    copies = finder.locator("[data-lyric-row]").first.locator("[data-target]")
    first, second = copies.nth(0), copies.nth(1)
    pw.expect(second.locator("[data-next]")).to_be_hidden()
    picker = finder.locator("[data-lyric-panel]:visible")
    picker.locator("[data-choose]").click()
    pw.expect(first.locator("[data-next]")).to_contain_text("LRCLIB #1")
    held.pop().continue_()
    pw.expect(second.locator("[data-next]")).to_contain_text("Word-synced · LRCLIB #5")
    pw.expect(first.locator("[data-next]")).to_contain_text("LRCLIB #1")
    pw.expect(finder.locator("[data-counts]")).to_contain_text("1 chosen")
    first.locator("[data-drop]").click()
    pw.expect(second.locator("[data-next]")).to_be_visible()
    finder.get_by_role("button", name="Apply lyrics").click()
    pw.expect(finder.get_by_role("button", name="Find lyrics")).to_be_visible()
    assert MP4(file)["©lyr"] == ["Translation", "[00:00]<00:00>Two <00:00.50>words"]
    page.context.close()


def test_word_upgrade_skips_a_line_fallback_only_for_the_timed_track(
    browser_factory, record_links_server
):
    base, root = record_links_server
    _reset_demo_library(base)
    audio = MP4(next(root.glob("Dingoes*/Little*/01 Pavlov's Bell.m4a")))
    audio["©nam"] = ["Timing test"]
    audio["©lyr"] = ["[00:00]Local line"]
    audio.save()
    page = browser_factory().new_page()
    page.goto(f"{base}/album/demo-rel-dingoes")
    finder = page.locator("#lyrics-finder")
    held = []
    page.route("**/lyrics/1", lambda route: held.append(route), times=1)
    with page.expect_request("**/lyrics/1"):
        finder.get_by_role("button", name="Find lyrics").click()
    draft = finder.locator("[data-lyric-row] [data-next]")
    pw.expect(draft.first).to_contain_text("LRCLIB #1")
    changes = finder.locator("#lyrics-changes")
    assert changes.evaluate("el => JSON.parse(el.value)[0].word_upgrade") is True
    held.pop().continue_()
    pw.expect(draft.first).to_contain_text("Two words")
    pw.expect(draft.first).to_contain_text("Word-synced · LRCLIB #5")
    pw.expect(draft.nth(1)).to_contain_text("Line-synced · LRCLIB #1")
    picker = finder.locator("[data-lyric-panel]:visible")
    pw.expect(picker.locator("[data-version]:visible")).to_contain_text("Two words")
    picker.get_by_role("button", name="Previous version").click()
    picker.locator("[data-choose]").click()
    pw.expect(draft.first).to_contain_text("Line-synced · LRCLIB #1")
    assert not changes.evaluate("el => JSON.parse(el.value)[0].word_upgrade")
    page.context.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_local_lyrics_land_in_their_own_section(browser_factory, lyrics_server, engine):
    base, root = lyrics_server
    folder = root / "Dingoes Ate My Baby" / "Little Bit o' Hoot, Whole Lotta Nanny"
    first, second, _ = sorted(folder.glob("*.m4a"))
    audio = MP4(first)
    audio["©nam"] = [LONG_TITLE]
    audio["©lyr"] = [
        (
            "[ar:Dingoes]\n[00:01.00]A bell rings\n[00:04.00]The hallway clears\n"
            "[00:06.50]I count the echoes\n\n[00:09.00]Then the last one disappears"
        )
    ]
    audio.save()
    audio = MP4(second)
    audio["©lyr"] = ["Sleep softly"]
    audio.save()
    second.with_suffix(".lrc").write_text(
        "[00:01.00]<00:01.00>Sleep <00:01.65>softly\n[00:02.00]The moon hangs low\n"
        "[00:04.00]Even the shadows\n[00:05.00]Have somewhere to go\n[00:08.00]" + "La" * 80
    )

    page = browser_factory(engine).new_page()
    page.goto(f"{base}/album/demo-rel-dingoes")
    section = page.locator(".album-page > section#album-lyrics")
    pw.expect(section.get_by_role("heading", name="Lyrics", exact=True)).to_be_visible()
    rows = section.locator("[data-current]")
    pw.expect(rows).to_have_count(3)
    pw.expect(rows.first).to_contain_text("Pavlov's Bell")
    pw.expect(rows.first).to_contain_text("Line-synced")
    copies = rows.nth(1)
    title = copies.locator(".art-row__who")
    pw.expect(title).to_have_text("Hellmouth Lullaby")
    pw.expect(rows.first.get_by_role("button")).to_have_count(1)
    pw.expect(rows.last.get_by_role("link", name="No lyrics")).to_be_visible()
    pw.expect(rows.last.get_by_role("button")).to_have_count(0)
    excerpts = section.locator("[data-current] [data-read]:visible")
    pw.expect(excerpts).to_have_count(2)
    previous = copies.get_by_role("button", name="Previous local lyrics")
    following = copies.get_by_role("button", name="Next local lyrics")
    assert folder.name not in copies.inner_text()
    heading = copies.locator(".lyric-heading")
    pw.expect(heading).to_contain_text("1.2 Hellmouth Lullaby · Dingoes Ate My Baby 0:01")

    def title_layout():
        # Focusing a carousel arrow can scroll the page. Measure within Lyrics.
        return title.evaluate("""el => {
            const rect = el.getBoundingClientRect();
            const section = el.closest('#album-lyrics').getBoundingClientRect();
            return [rect.x - section.x, rect.y - section.y, rect.width, rect.height];
        }""")

    dialog = section.get_by_role("dialog")
    for width in (1280, 768, 640, 360):
        page.set_viewport_size({"width": width, "height": 850})
        assert section.evaluate("el => el.scrollWidth <= el.clientWidth")
        boxes = [excerpt.bounding_box() for excerpt in excerpts.all()]
        cells = [row.bounding_box() for row in rows.all()]
        columns = 3 if width >= 1024 else 2 if width >= 640 else 1
        # Fill the section in album order, without reserving space for the picker.
        bounds = section.bounding_box()
        assert cells[0]["x"] - bounds["x"] < 32
        right = cells[columns - 1]
        assert bounds["x"] + bounds["width"] - right["x"] - right["width"] < 32
        for index, cell in enumerate(cells):
            if index < columns:
                assert abs(cell["y"] - cells[0]["y"]) < 1
                if index:
                    assert cells[index - 1]["x"] + cells[index - 1]["width"] < cell["x"]
            else:
                assert abs(cell["x"] - cells[index % columns]["x"]) < 1
                assert cell["y"] >= cells[index - columns]["y"] + cells[index - columns]["height"]
        for box in boxes:
            assert abs(box["width"] - boxes[0]["width"]) < 1
            assert box["width"] > 2 * box["height"]
        # A long title must not push its preview down, even in a single column.
        offsets = [box["y"] - cells[i]["y"] for i, box in enumerate(boxes)]
        assert abs(offsets[0] - offsets[1]) < 1
        for row, box in zip(rows.all()[:2], boxes, strict=True):
            header = row.locator(".lyric-heading").bounding_box()
            credit = row.locator("[data-copy]:not([inert]) .art-row__meta-plain").bounding_box()
            assert header["y"] + header["height"] < box["y"]
            assert box["y"] + box["height"] < credit["y"]
            assert header["height"] == heading.bounding_box()["height"]
        preview = rows.first.inner_text()
        assert "A bell rings\nThe hallway clears\nI count the echoes" in preview
        assert "disappears" not in preview and "[00:" not in preview and "[ar:" not in preview
        assert "Have somewhere" not in rows.nth(1).inner_text()
        excerpts.first.press("Enter")
        pw.expect(dialog).to_contain_text("I count the echoes\n\nThen the last one disappears")
        page.keyboard.press("Escape")
        pw.expect(excerpts.first).to_be_focused()
        pw.expect(previous).to_be_disabled()
        assert "Plain text · Embedded · ©lyr" in copies.inner_text()
        assert "LRC file" not in copies.inner_text()
        before = title_layout()
        following.press("Enter")
        pw.expect(following).to_be_disabled()
        pw.expect(previous).to_be_focused()
        pw.expect(copies.get_by_text("2 of 2")).to_be_visible()
        assert "Word-synced · LRC file" in copies.inner_text()
        assert "Embedded" not in copies.inner_text()
        assert title_layout() == before
        pw.expect(excerpts.last).to_contain_text("The moon hangs low")
        excerpts.last.click()
        pw.expect(dialog).to_contain_text("Word-synced · LRC file")
        pw.expect(dialog).to_contain_text("Have somewhere to go")
        assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
        dialog.get_by_role("button", name="Close").click()
        previous.click()
        pw.expect(copies.get_by_text("1 of 2")).to_be_visible()
        pw.expect(excerpts.last).to_have_accessible_name(
            "Read full lyrics for Hellmouth Lullaby · Plain text · Embedded · ©lyr"
        )
    page.context.close()


def test_cleanup_track_list_expands_independently_of_selection(browser_factory, lyrics_server):
    base, root = lyrics_server
    folder = root / "Stillwater" / "Fever Dog"
    fourth = folder / "04 Encore.mp3"
    shutil.copyfile(next(folder.glob("*.mp3")), fourth)
    for path in folder.glob("*.mp3"):
        tags = ID3(path)
        if path == fourth:
            tags["TIT2"].text = ["Encore"]
            tags["TRCK"].text = ["4/4"]
            tags[f"TXXX:{TXXX_RELEASE_TRACK_ID}"].text = ["rt-encore"]
        for lang in ("eng", "XXX"):
            tags.add(USLT(encoding=3, lang=lang, desc="", text="Two identical copies"))
        tags.save()

    page = browser_factory().new_page(viewport={"width": 390, "height": 844})
    page.goto(f"{base}/album/demo-rel-fever-std")
    page.goto(f"{base}/?tab=inbox")
    card = page.locator("#task-lyrics-demo-rel-fever-std")
    pick = card.get_by_role("checkbox")
    pick.check()
    tracks = card.locator(".tag-changes__line:visible")
    pw.expect(tracks).to_have_count(2)
    card.get_by_role("button", name="Show all 4 tracks").press("Enter")
    pw.expect(tracks).to_have_count(4)
    pw.expect(tracks.last).to_contain_text("Encore")
    pw.expect(pick).to_be_checked()
    card.get_by_role("button", name="Show fewer").click()
    pw.expect(tracks).to_have_count(2)
    pw.expect(pick).to_be_checked()
    page.context.close()


def test_inbox_lyrics_cleanup_without_search(browser_factory, lyrics_server, htmx_ready):
    base, root = lyrics_server
    path = next((root / "Stillwater" / "Fever Dog").glob("*.mp3"))
    tags = ID3(path)
    for lang in ("jpn", "XXX"):
        tags.add(USLT(encoding=3, lang=lang, desc="", text="Two identical copies"))
    tags.save()
    page = browser_factory().new_page()
    searches = []
    page.on(
        "request",
        lambda req: (
            searches.append(req.url)
            if req.method == "POST" and req.url.endswith("/lyrics")
            else None
        ),
    )
    album = f"{base}/album/demo-rel-fever-std"
    # Opening the album publishes the edited tags in the scan snapshot.
    page.goto(album)
    inbox = f"{base}/?tab=inbox"
    page.goto(inbox)
    group = page.locator("#inbox-lyrics")
    pw.expect(group).to_contain_text("1 duplicate")
    pw.expect(group).to_contain_text("exactly one language-specific copy")
    group.get_by_role("link", name="Fever Dog").click()
    section = page.locator("#album-lyrics")
    htmx_ready(section.get_by_role("button", name="Review duplicate lyrics")).click()
    pw.expect(section.locator("[data-staged]")).to_have_count(1)
    pw.expect(section.locator("[data-lyric-panel]")).to_have_count(0)
    htmx_ready(section.get_by_role("button", name="Cancel")).click()
    pw.expect(section.locator("#lyrics-local")).to_be_visible()
    page.goto(inbox)
    group.locator(".update-group__all").check()
    htmx_ready(group.locator('[hx-post="/lyrics-updates/keep"]')).click()
    pw.expect(group).to_have_count(0)
    assert len(ID3(path).getall("USLT")) == 2
    page.goto(album)
    htmx_ready(section.locator("[data-resume-cleanup]")).click()
    pw.expect(section.get_by_role("button", name="Review duplicate lyrics")).to_be_visible()
    page.goto(inbox)
    group.locator(".update-pick").check()
    htmx_ready(group.locator('[hx-post="/lyrics-updates/apply"]')).click()
    pw.expect(group).to_have_count(0)
    assert [frame.lang for frame in ID3(path).getall("USLT")] == ["jpn"]
    assert not searches
    page.context.close()


@pytest.mark.parametrize("engine,width", [("chromium", 1280), ("webkit", 390)])
def test_target_individual_copies_with_the_same_picker(
    browser_factory, lyrics_server, engine, width
):
    base, root = lyrics_server
    path = min((root / "Stillwater" / "Fever Dog").glob("*.mp3"))
    tags = ID3(path)
    for lang in ("eng", "fra", "XXX"):
        tags.add(
            USLT(
                encoding=3, lang=lang, desc="", text="Original" if lang != "fra" else "Translation"
            )
        )
    tags.save()
    page = browser_factory(engine).new_page(viewport={"width": width, "height": 850})
    page.goto(base + "/album/demo-rel-fever-std")
    finder = page.locator("#lyrics-finder")
    search = finder.get_by_role("button", name="Find lyrics")
    search.click()
    picker = finder.locator("[data-lyric-panel]:visible")
    copies = finder.locator("[data-current]").first.locator("[data-copy]")
    first, second, third = [copies.nth(i) for i in range(3)]
    use = picker.locator("[data-choose]")
    pw.expect(first.get_by_role("radio")).to_be_checked()
    pw.expect(third.get_by_role("button", name="Keep copy 3")).to_be_visible()
    pw.expect(picker.locator("[data-read]:visible")).to_be_visible()
    use.click()
    pw.expect(first.locator("[data-next] [data-lyric-language]")).to_have_text("English")
    picker.get_by_role("button", name="Next row").click()
    pw.expect(second.get_by_role("radio")).to_be_checked()
    # The hidden radio's visible focus ring belongs to this copy.
    second.get_by_role("radio").press("ArrowUp")
    pw.expect(first.get_by_role("radio")).to_be_checked()
    # WebKit only switches to keyboard focus styling on Tab after a pointer click.
    page.keyboard.press("Tab")
    page.keyboard.press("Shift+Tab")
    pw.expect(first.get_by_role("radio")).to_be_focused()
    pw.expect(first).to_have_css("outline-style", "solid")
    page.keyboard.press("ArrowDown")
    pw.expect(second.get_by_role("radio")).to_be_checked()
    if width > 1000:
        assert (
            abs(
                second.locator("[data-read]").first.bounding_box()["y"]
                - picker.locator("[data-read]:visible").bounding_box()["y"]
            )
            < 4
        )
    picker.get_by_role("button", name="Next version").click()
    pw.expect(picker.locator("[data-read]:visible")).to_be_visible()
    use.click()
    language = second.locator("[data-next] [data-lyric-language]")
    pw.expect(language).to_have_text("French")
    language.click()
    dialog = finder.get_by_role("dialog", name="Lyric languages")
    dialog.get_by_role("searchbox").fill("jpn")
    dialog.get_by_role("button", name="Japanese jpn", exact=True).click()
    dialog.get_by_role("button", name="Done").click()
    pw.expect(language.locator("[data-code]")).to_have_text(["French", "Japanese"])
    pw.expect(first.locator("[data-next] [data-lyric-language]")).to_have_text("English")
    pw.expect(first.locator("[data-next]")).to_contain_text("LRCLIB #1")
    assert finder.evaluate("el => el.scrollWidth <= el.clientWidth")
    second.locator("[data-drop]").click()
    pw.expect(second.locator("[data-next]")).to_be_hidden()
    pw.expect(first.locator("[data-next]")).to_be_visible()
    finder.get_by_role("button", name="Apply lyrics").click()
    pw.expect(search).to_be_visible()
    tags = ID3(path)
    assert {f.lang for f in tags.getall("USLT")} == {"eng", "fra"}
    assert tags["USLT::fra"].text == "Translation"
    assert tags["USLT::eng"].text != "Original"
    page.context.close()


def test_review_duplicate_removals_independently_of_the_lyrics_picker(
    browser_factory, lyrics_server
):
    base, root = lyrics_server
    folder = root / "Stillwater" / "Fever Dog"
    paths = sorted(folder.glob("*.mp3"))[:2]
    for path in paths:
        tags = ID3(path)
        for lang in ("eng", "XXX"):
            tags.add(USLT(encoding=3, lang=lang, desc="", text="Same words in both copies"))
        tags.save()

    page = browser_factory().new_page()
    page.add_init_script("localStorage.setItem('harmonist-album-fold-lyrics', 'folded')")
    page.goto(f"{base}/album/demo-rel-fever-std")
    finder = page.locator("#lyrics-finder")
    # A pending change opens Lyrics just like a difference in Tags.
    pw.expect(finder.get_by_role("button", name="Review duplicate lyrics")).to_be_visible()
    current = finder.locator("[data-current]")
    second = current.nth(1)
    credit = second.locator("[data-copy]:not([inert]) .art-row__meta-plain")
    before = credit.inner_text()
    pw.expect(finder).to_contain_text("2 of 3 tracks")
    pw.expect(page.locator("#lyrics-digest")).to_contain_text("2 duplicates")
    pw.expect(finder.locator(".lyrics-summary .tag-changes__after")).to_have_text(
        ["1 copy", "1 copy"]
    )
    second.get_by_role("button", name="Next local lyrics").click()
    assert {before, credit.inner_text()} == {
        "Plain text · Embedded · USLT English",
        "Plain text · Embedded · USLT XXX",
    }
    pw.expect(current.first.locator("[data-position]")).to_have_text("1 of 2")
    search = finder.get_by_role("button", name="Find lyrics")
    search.click()
    picker = finder.locator("[data-lyric-panel]:visible")
    pw.expect(picker.locator("[data-read]:visible")).to_be_visible()
    pw.expect(current.first.get_by_role("radio").first).to_be_checked()
    pw.expect(second.locator("[data-read]:visible")).to_have_count(2)
    pw.expect(picker.locator("[data-position]")).to_have_text("1 of 3")
    pw.expect(picker.locator("[data-choose]")).to_be_enabled()
    pw.expect(finder.locator("[data-counts]")).to_have_text("1 suggested · 2 removals")
    keep = second.get_by_role("button", name="Keep copy 2")
    keep.click()
    pw.expect(finder.locator("[data-counts]")).to_have_text("1 suggested · 1 removal")
    second.get_by_role("button", name="Remove copy 1").press("Enter")
    pw.expect(second.get_by_role("button", name="Keep copy 1")).to_be_visible()
    pw.expect(second.get_by_role("button", name="Remove copy 2")).to_be_disabled()
    pw.expect(current.first.get_by_role("radio").first).to_be_checked()
    picker.get_by_role("button", name="Next version").click()
    pw.expect(picker.locator("[data-position]")).to_have_text("2 of 3")
    pw.expect(current.first.get_by_role("button", name="Keep copy 2")).to_be_visible()
    finder.get_by_role("button", name="Cancel").click()
    pw.expect(search).to_be_visible()
    assert all(len(ID3(path).getall("USLT")) == 2 for path in paths)
    search.click()
    pw.expect(keep).to_be_visible()
    # Choosing to remove eng withdraws the suggested removal of its twin.
    second.get_by_role("button", name="Remove copy 1").click()
    pw.expect(second.get_by_role("button", name="Remove copy 2")).to_be_disabled()
    finder.get_by_role("button", name="Apply lyrics").click()
    # Once there is nothing pending, the original fold preference applies again.
    digest = page.locator("#lyrics-digest")
    pw.expect(digest).to_have_text("3 tracks · 1 synced")
    pw.expect(digest).to_be_visible()
    page.locator("#album-lyrics summary").press("Enter")
    pw.expect(search).to_be_visible()
    assert [[f.lang for f in ID3(p).getall("USLT")] for p in paths] == [["eng"], ["XXX"]]
    page.context.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_explicit_search_previews_and_stages_the_timed_upgrade(
    browser_factory, lyrics_server, engine
):
    base, root = lyrics_server
    folder = root / "Barry Jive and the Uptown Five" / "After Hours"
    first, second, _ = sorted(folder.glob("*.flac"))
    first.with_suffix(".lrc").write_text("[00:12]Local words")
    long_line = "Just words " * 18 + "at the end"
    plain = FLAC(second)
    plain["LYRICS"] = [f"{long_line}\nLine two\nLine three\nLast line"]
    plain.save()
    page = browser_factory(engine).new_page(viewport={"width": 375, "height": 800})
    calls = []
    page.on(
        "request",
        lambda r: calls.append(r.url) if "/lyrics" in r.url and r.method == "POST" else None,
    )
    page.goto(f"{base}/album/demo-rel-barryjive")
    finder = page.locator("#lyrics-finder")
    search = finder.get_by_role("button", name="Find lyrics")
    local = finder.locator("[data-current] [data-read]").nth(1)
    pw.expect(local).to_be_visible()

    def preview_layout():
        return local.evaluate("""el => {
            const rect = el.getBoundingClientRect();
            const section = el.closest('#album-lyrics').getBoundingClientRect();
            const caption = el.closest('[data-current]').querySelector('.lyric-heading');
            return [rect.x - section.x, rect.y - section.y, rect.width, rect.height,
                    getComputedStyle(el).fontSize, getComputedStyle(el).padding,
                    getComputedStyle(el).backgroundColor, caption.innerText,
                    getComputedStyle(caption.querySelector('.art-row__who')).fontSize];
        }""")

    summary = {}
    for width in (1280, 1024, 768, 375):
        page.set_viewport_size({"width": width, "height": 860})
        summary[width] = preview_layout()
    before = summary[375]
    assert not calls
    pending = []

    def advertised_word_sync(route):
        # The summary advertises word timing but the full record has only lines.
        response = route.fetch()
        route.fulfill(response=response, body=response.text().replace("Line-synced", "Word-synced"))

    page.route("**/lyrics", advertised_word_sync, times=1)
    page.route("**/lyrics/1", lambda route: pending.append(route), times=1)
    with page.expect_request("**/lyrics/1"):
        search.press("Enter")
    rows = finder.locator("[data-lyric-row]")
    pw.expect(rows).to_have_count(3)
    pw.expect(rows.first.get_by_role("radio")).to_be_checked()
    pw.expect(rows.first.locator("[data-next]")).to_be_hidden()
    pw.expect(finder.locator(".lyrics-preview:visible [role=status]")).to_be_visible()
    pw.expect(finder.locator("[data-next]:visible [role=status]:visible")).to_have_count(2)
    pw.expect(finder.get_by_role("button", name="Preview")).to_have_count(0)
    timing = finder.locator("[data-lyric-panel]:visible [data-version]:not([inert]) [data-timing]")
    pw.expect(timing).to_have_text("Word-synced")
    pending.pop().continue_()
    words = finder.locator(".lyrics-preview:visible [data-read]")
    pw.expect(words).to_contain_text("The house lights dim")
    pw.expect(finder.locator('a[href^="https://lrclib.net/tracks/"]')).to_have_count(0)
    pw.expect(timing).to_have_text("Line-synced")
    pw.expect(rows.locator("[data-next] [data-timing]")).to_have_text(["Line-synced"] * 2)
    pw.expect(finder.locator("[data-counts]")).to_have_text("2 suggested")
    apply = finder.get_by_role("button", name="Apply lyrics")
    pw.expect(apply).to_be_enabled()
    pw.expect(rows.last.get_by_role("radio", name="One More for the Road")).to_be_visible()
    finder.get_by_role("button", name="Next row").click()
    row = rows.nth(1)
    pw.expect(row.get_by_role("radio", name="Wednesday Night")).to_be_checked()
    # The same current excerpt and caption, now beside Next.
    local = row.locator("[data-current] [data-read]")
    assert preview_layout()[2:] == before[2:]
    assert len(calls) == 2 and calls[1].endswith("/lyrics/1")
    assert "crowd" not in words.inner_text()
    words.press("Space")
    dialog = page.locator("#album-lyrics").get_by_role("dialog")
    pw.expect(dialog).to_contain_text("crowd")
    page.keyboard.press("Escape")
    pw.expect(dialog).to_be_hidden()
    pw.expect(words).to_be_focused()
    assert "crowd" not in words.inner_text()
    next_words = row.locator("[data-next] [data-read]")
    pw.expect(next_words).to_contain_text("The house lights dim")
    pw.expect(row.locator("[data-next]")).to_contain_text("Text differs")
    sides = (
        row.locator("[data-current]"),
        row.locator("[data-next]"),
        finder.locator("[data-version]:visible"),
    )
    for cell in sides[1:]:
        pw.expect(cell.locator(".art-row__facts [data-album]")).to_have_text("Demo sessions")
    current = local
    for width in (375, 768, 1024, 1280):
        page.set_viewport_size({"width": width, "height": 860})
        # Moving the excerpt into Current should preserve its line endings
        # and typography at every breakpoint.
        layout = preview_layout()
        assert abs(layout[2] - summary[width][2]) < 1
        assert layout[3:] == summary[width][3:]
        for cell in sides:
            preview_box = cell.locator("[data-read]").bounding_box()
            heading = cell.locator(".lyric-heading").bounding_box()
            credit = cell.locator(".art-row__meta-plain:visible").last.bounding_box()
            assert preview_box and heading and credit
            assert preview_box["width"] > 2 * preview_box["height"]
            assert heading["y"] + heading["height"] < preview_box["y"]
            assert preview_box["y"] + preview_box["height"] < credit["y"]
        lines = current.locator("[data-line]")
        pw.expect(lines).to_have_text([long_line, "Line two", "Line three"])
        assert lines.first.evaluate(
            """el => el.scrollWidth > el.clientWidth &&
                     getComputedStyle(el).textOverflow === 'ellipsis' &&
                     el.clientHeight <= parseFloat(getComputedStyle(el).lineHeight) + 1"""
        )
        assert lines.nth(1).bounding_box()["y"] > lines.first.bounding_box()["y"]
        assert finder.evaluate("el => el.scrollWidth <= el.clientWidth")
    next_words.click()
    pw.expect(dialog).to_contain_text("crowd")
    dialog.get_by_role("button", name="Close").click()
    current.click()
    pw.expect(dialog).to_contain_text("at the end")
    pw.expect(dialog).to_contain_text("Last line")
    page.keyboard.press("Escape")
    finder.get_by_role("button", name="Remove choice for Wednesday Night").click()
    pw.expect(next_words).to_have_count(0)
    rows.last.get_by_role("button", name="Remove choice for").click()
    pw.expect(apply).to_be_hidden()
    assert len(calls) == 2
    pw.expect(words).to_be_visible()
    finder.get_by_role("button", name="Cancel").click()
    pw.expect(search).to_be_visible()
    pw.expect(finder.locator("[data-current]")).to_have_count(3)
    assert len(calls) == 2
    page.context.close()


def test_picker_skips_unmatched_tracks_and_loads_queued_choices(lyrics_server, browser_factory):
    base, root = lyrics_server
    folder = root / "Dingoes Ate My Baby" / "Little Bit o' Hoot, Whole Lotta Nanny"
    middle = MP4(sorted(folder.glob("*.m4a"))[1])
    del middle[ATOM_MB_RELEASE_TRACK_ID]
    middle["©lyr"] = ["Local words"]
    middle.save()
    page = browser_factory().new_page()
    page.goto(f"{base}/album/demo-rel-dingoes")
    finder = page.locator("#lyrics-finder")
    held = []
    requests = []
    page.route("**/lyrics/1", lambda route: held.append(route), times=1)
    page.on("request", lambda r: requests.append(r.url) if "/lyrics/" in r.url else None)
    with page.expect_request("**/lyrics/1"):
        finder.get_by_role("button", name="Find lyrics").click()
    rows = finder.locator("[data-lyric-row]")
    pw.expect(rows.nth(1)).to_contain_text("Local words")
    pw.expect(rows.nth(1)).to_contain_text("Not searched")
    compact = rows.last.bounding_box()["height"]
    assert compact < 100
    finder.get_by_role("button", name="Next row").click()
    pw.expect(rows.last.get_by_role("radio")).to_be_checked()
    # Explicit work evidence takes priority over a strong provider match.
    current = rows.last.locator("[data-current]")
    pw.expect(current.get_by_role("link", name="No lyrics")).to_be_visible()
    pw.expect(current.locator(".art-row__art--none")).to_have_count(0)
    panel = finder.locator("[data-lyric-panel]:visible")
    pw.expect(panel.locator("[data-mark]")).to_be_visible()
    pw.expect(panel.get_by_role("img", name="Already in Next")).to_be_visible()
    pw.expect(panel.get_by_role("checkbox")).to_have_count(0)
    draft = rows.last.locator("[data-next]")
    pw.expect(draft).to_be_visible()
    pw.expect(draft).to_contain_text("No lyrics")
    pw.expect(draft.get_by_text("No linguistic content", exact=True)).to_be_visible()
    pw.expect(draft.locator("[data-next-words]")).to_be_hidden()
    assert rows.last.bounding_box()["height"] == compact
    pw.expect(finder.locator("[data-counts]")).to_have_text("2 suggested")
    rows.last.get_by_role("button", name="Remove choice for").click()
    pw.expect(draft).to_be_hidden()
    assert rows.last.bounding_box()["height"] == compact
    panel.get_by_role("button", name="Use for").click()
    pw.expect(draft).to_be_visible()
    pw.expect(finder.locator("[data-counts]")).to_have_text("1 chosen · 1 suggested")
    # Pick a different record while the first request is in flight. Leave
    # its row before the words arrive. It should load without another click.
    panel.get_by_role("button", name="Next version").click()
    pw.expect(panel.locator("[data-position]")).to_have_text("1 of 3")
    pw.expect(draft).to_contain_text("No lyrics")
    finder.get_by_role("button", name="Next version").click()
    finder.get_by_role("button", name="Use for").click()
    finder.get_by_role("button", name="Previous row").click()
    pw.expect(rows.first.get_by_role("radio")).to_be_checked()
    pw.expect(rows.last.locator("[data-next] [role=status]")).to_be_visible()
    assert len(requests) == 1
    held.pop().continue_()
    pw.expect(rows.first.locator("[data-next] [data-read]")).to_contain_text("The house lights dim")
    pw.expect(rows.last.locator("[data-next] [data-read]")).to_contain_text("Can you hear us")
    assert [url.rsplit("/", 1)[-1] for url in requests] == ["1", "2"]
    pw.expect(rows.first.get_by_role("radio")).to_be_checked()
    assert rows.last.bounding_box()["height"] > compact
    rows.last.get_by_role("button", name="Remove choice for").click()
    pw.expect(rows.last.locator("[data-next]")).to_be_hidden()
    assert rows.last.bounding_box()["height"] == compact
    page.context.close()


def test_auto_preview_leaves_failed_versions_for_manual_retry(
    browser_factory, reset_public_demo_server
):
    base = reset_public_demo_server
    page = browser_factory().new_page()
    page.clock.install()
    page.goto(f"{base}/album/demo-rel-rural-juror")
    finder = page.locator("#lyrics-finder")
    panel = finder.locator("[data-lyric-panel]:visible")
    finder.get_by_role("button", name="Find lyrics").click()
    pw.expect(panel.locator("[data-read]")).to_be_visible()
    button = panel.locator('[data-version="2"] .lyrics-preview button')
    markup = button.evaluate("el => el.outerHTML").replace("Preview", "Try again")
    page.route(
        "**/lyrics/2",
        lambda route: route.fulfill(
            content_type="text/html", body=f'<p role="alert">Unavailable</p>{markup}'
        ),
        times=1,
    )
    following = panel.get_by_role("button", name="Next version")
    following.click()
    retry = panel.get_by_role("button", name="Try again")
    pw.expect(retry).to_be_visible()
    requests = []
    page.on("request", lambda r: requests.append(r.url) if r.url.endswith("/lyrics/2") else None)
    panel.get_by_role("button", name="Previous version").click()
    pw.expect(panel.locator("[data-version]:visible [data-read]")).to_be_visible()
    following.click()
    page.clock.fast_forward(500)
    pw.expect(retry).to_be_visible()
    assert not requests
    retry.click()
    pw.expect(panel.locator("[data-version]:visible [data-read]")).to_contain_text(
        "Can you hear us"
    )
    assert len(requests) == 1
    page.context.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_lyrics_choices_and_suggestions_are_independent_per_track(
    browser_factory, reset_public_demo_server, engine
):
    base = reset_public_demo_server
    page = browser_factory(engine).new_page(viewport={"width": 1280, "height": 860})
    page.goto(f"{base}/album/demo-rel-rural-juror")
    finder = page.locator("#lyrics-finder")
    search = finder.get_by_role("button", name="Find lyrics")
    search.click()
    panel = finder.locator("[data-lyric-panel]:visible")
    tracks = finder.get_by_role("radio")
    position = panel.locator("[data-position]")
    choose = finder.get_by_role("button", name="Use for")
    dont_suggest = panel.get_by_role("checkbox")
    previous = panel.get_by_role("button", name="Previous version")
    following = panel.get_by_role("button", name="Next version")
    pw.expect(tracks).to_have_count(3)
    pw.expect(panel).to_have_count(1)
    pw.expect(finder.locator(".art-rows__head > *")).to_have_text(["Current", "Next"])
    up = finder.get_by_role("button", name="Previous row")
    down = finder.get_by_role("button", name="Next row")
    rows = finder.locator(".art-row")
    picker = finder.locator(".art-pick__picker:visible")
    pw.expect(up).to_be_disabled()
    pw.expect(down).to_be_enabled()
    pw.expect(finder.locator("[data-counts]")).to_have_text("3 suggested")
    pw.expect(rows.locator("[data-next]:visible")).to_have_count(3)
    pw.expect(rows.first.locator("[data-next] [data-read]")).to_be_visible()
    # Suggestions on other rows should fill in without moving the picker.
    pw.expect(rows.locator("[data-next] [data-read]")).to_have_count(3)
    pw.expect(finder.locator(".lyrics-preview [data-read]")).to_have_count(3)
    cancel = finder.get_by_role("button", name="Cancel")
    apply = finder.get_by_role("button", name="Apply lyrics")
    pw.expect(cancel).to_be_visible()
    pw.expect(finder.get_by_role("button", name="Reset choices")).to_have_count(0)
    dont_suggest.check()
    pw.expect(rows.first.locator("[data-empty]")).to_be_visible()
    pw.expect(finder.locator("[data-counts]")).to_have_text("2 suggested")
    following.click()
    choose.click()
    pw.expect(rows.first.locator("[data-next]")).to_contain_text("LRCLIB #2")
    # Cancel discards both the manual choice and the unsaved preference.
    page.set_viewport_size({"width": 375, "height": 667})
    cancel.click()
    pw.expect(search).to_be_focused()
    pw.expect(search).to_be_in_viewport()
    pw.expect(finder).not_to_contain_text("Don’t suggest · LRCLIB")
    page.set_viewport_size({"width": 1280, "height": 860})
    search.press("Enter")
    pw.expect(finder.locator("[data-counts]")).to_have_text("3 suggested")
    pw.expect(rows.first.locator("[data-next]")).to_contain_text("LRCLIB #1")
    pw.expect(dont_suggest).not_to_be_checked()

    def clear_next():
        drops = finder.get_by_role("button", name="Remove choice for")
        for _ in range(drops.count()):
            drops.first.click()
        pw.expect(rows.locator("[data-next]:visible")).to_have_count(0)

    clear_next()

    def beside(index):
        pw.expect(tracks.nth(index)).to_be_checked()
        row = rows.nth(index).bounding_box()
        card = picker.bounding_box()
        use = choose.bounding_box()
        slot = rows.nth(index).locator(".art-row__slot").bounding_box()
        offered = panel.locator(".lyrics-preview:visible").bounding_box()
        assert row and card and use and slot and offered
        assert abs(row["y"] - card["y"]) < 2
        # The chooser extends into the right margin beside the tracks below.
        # Even at the last track the album section must contain it.
        assert card["height"] > row["height"] + 40
        section = finder.bounding_box()
        assert card["y"] + card["height"] <= section["y"] + section["height"] + 1
        assert row["x"] + row["width"] <= use["x"] < use["x"] + use["width"] <= card["x"]
        # Metadata can have different heights. Use points from excerpt to excerpt.
        for box in (slot, offered):
            assert abs(use["y"] + use["height"] / 2 - (box["y"] + box["height"] / 2)) < 3

    def current_positions():
        return finder.locator("[data-current]").evaluate_all(
            """cells => {
                const top = cells[0].closest('form').querySelector('.art-rows__head')
                    .getBoundingClientRect().top;
                return cells.map(cell => [cell, cell.querySelector('.lyric-heading')]
                    .map(el => el.getBoundingClientRect().top - top));
            }"""
        )

    # A long release wraps on one track but not its neighbours.
    panel.locator("[data-album]").first.evaluate(
        "el => el.textContent = 'Demo sessions at the Uptown Theatre, anniversary edition'"
    )
    beside(0)
    pw.expect(panel.get_by_role("combobox")).to_have_count(0)
    pw.expect(position).to_have_text("1 of 3")
    assert rows.first.bounding_box()["height"] < 150  # No local words or draft
    before = current_positions()
    down.press("Enter")
    beside(1)
    pw.expect(rows.nth(1).locator("[data-next]")).to_be_hidden()
    pw.expect(panel.locator("[data-read]")).to_contain_text("The house lights dim")
    pw.expect(down).to_be_focused()
    assert current_positions() == before
    down.click()
    beside(2)
    # The desktop picker can extend past the final row without pushing Cancel down.
    footer = cancel.bounding_box()
    last = rows.last.bounding_box()
    assert 0 < footer["y"] - last["y"] - last["height"] < 32
    assert current_positions() == before
    pw.expect(down).to_be_disabled()
    up.click()
    beside(1)
    rows.first.locator(".art-row__select").click()
    beside(0)
    assert current_positions() == before
    # No lyrics sits before the first numbered result. Visiting it alone
    # must leave Next untouched, and Use works just like any other slide.
    pw.expect(panel.get_by_role("button", name="Mark as no lyrics")).to_have_count(0)
    pw.expect(previous.get_by_text("No lyrics")).to_be_visible()
    previous.press("Enter")
    pw.expect(panel.locator("[data-mark]")).to_be_visible()
    pw.expect(previous).to_be_disabled()
    pw.expect(following).to_be_focused()
    pw.expect(rows.first.locator("[data-next]")).to_be_hidden()
    choose.click()
    pw.expect(rows.first.locator("[data-next]")).to_contain_text("No lyrics")
    pw.expect(rows.first.locator("[data-next]")).to_contain_text("No linguistic content")
    pw.expect(rows.first.locator("[data-next-words]")).to_be_hidden()
    following.click()
    pw.expect(position).to_have_text("1 of 3")
    pw.expect(choose).to_be_enabled()
    clear_next()
    following.click()
    pw.expect(position).to_have_text("2 of 3")
    pw.expect(previous.get_by_text("No lyrics")).to_be_hidden()
    pw.expect(panel.locator("[data-version]:visible [data-read]")).to_contain_text(
        "Can you hear us"
    )
    assert current_positions() == before
    previous.click()
    choose.click()
    offered = panel.locator("[data-version]:visible .art-row__facts")
    chosen = rows.first.locator("[data-next] .art-row__facts")
    assert "LRCLIB #1" in offered.inner_text()
    assert chosen.inner_text() == offered.inner_text()
    # Keep all three headings level even when Current has no words to show.
    current = rows.first.locator("[data-current] .lyric-heading")
    next_heading = rows.first.locator("[data-next] .lyric-heading")
    candidate = panel.locator("[data-version]:visible .lyric-heading")
    assert next_heading.inner_text() == candidate.inner_text()
    for caption in (current, candidate):
        assert abs(caption.bounding_box()["y"] - next_heading.bounding_box()["y"]) < 2
    pw.expect(finder.get_by_role("status").filter(has_text="1 chosen")).to_be_visible()
    following.click()
    dont_suggest.check()
    pw.expect(choose).to_be_enabled()
    pw.expect(dont_suggest).to_have_accessible_name("Don’t suggest this version")
    previous.click()
    pw.expect(finder.get_by_role("img", name="Already in Next")).to_be_visible()
    pw.expect(rows.first.locator("[data-next]")).to_contain_text("#1")
    # The timing label should still fit on one line at the narrowest desktop width.
    page.set_viewport_size({"width": 1024, "height": 860})
    assert chosen.locator("[data-timing]").evaluate("el => el.getClientRects().length === 1")
    following.click()
    # Turning down a suggestion never restricts manual browsing or Use.
    pw.expect(position).to_have_text("2 of 3")
    pw.expect(dont_suggest).to_be_checked()
    pw.expect(choose).to_be_enabled()
    following.click()
    pw.expect(position).to_have_text("3 of 3")
    pw.expect(following).to_be_disabled()
    down.click()
    pw.expect(position).to_have_text("1 of 3")
    pw.expect(choose).to_be_enabled()
    choose.click()
    up.click()
    pw.expect(position).to_have_text("3 of 3")
    previous.press("Enter")
    pw.expect(position).to_have_text("2 of 3")
    pw.expect(dont_suggest).to_be_checked()
    choose.press("Enter")
    pw.expect(dont_suggest).to_be_checked()
    pw.expect(chosen).to_contain_text("LRCLIB #2")
    previous.click()
    pw.expect(choose).to_be_enabled()
    pw.expect(finder.get_by_role("status").filter(has_text="2 chosen")).to_be_visible()
    following.click()
    dont_suggest.uncheck()
    dont_suggest.check()
    pw.expect(chosen).to_contain_text("LRCLIB #2")
    pw.expect(finder.locator("[data-counts]")).to_have_text("2 chosen")
    pw.expect(rows.first.locator("[data-next] [data-read]")).to_contain_text("Can you hear us")
    for width in (1280, 768, 375):
        page.set_viewport_size({"width": width, "height": 860})
        assert finder.evaluate("el => el.scrollWidth <= el.clientWidth")
        last = rows.last.bounding_box()
        primary = apply.bounding_box()
        secondary = cancel.bounding_box()
        assert last and primary and secondary
        assert 0 <= primary["y"] - last["y"] - last["height"] < 32
        if width >= 1024:
            current_cell = rows.last.locator("[data-current]").bounding_box()
            assert abs(primary["x"] - current_cell["x"]) < 1
        assert abs(primary["y"] - secondary["y"]) < 2
        assert primary["x"] + primary["width"] <= secondary["x"]
        if width < 1024:
            down.click()
            row = rows.nth(1).bounding_box()
            card = picker.bounding_box()
            assert row and card and 0 <= card["y"] - row["y"] - row["height"] < 16
            assert card["y"] + card["height"] <= rows.nth(2).bounding_box()["y"]
            up.click()
    clear_next()
    pw.expect(dont_suggest).to_be_checked()
    pw.expect(choose).to_be_enabled()
    pw.expect(apply).to_be_visible()  # A preference alone is still a change.
    choose.click()
    down.click()
    rows.first.locator(".art-row__select").click()
    pw.expect(tracks.first).to_be_checked()
    pw.expect(finder.locator("[data-next] [data-read]")).to_have_count(1)
    # Apply a manual choice and both rejections together.
    previous.click()
    dont_suggest.check()
    apply.click()
    current = finder.locator("[data-current]").first
    pw.expect(current).to_contain_text("Can you hear us")
    pw.expect(finder).to_contain_text("Don’t suggest · LRCLIB")
    page.reload()
    search.click()
    pw.expect(finder.locator("[data-counts]")).to_have_text("2 suggested")
    pw.expect(rows.first.locator("[data-next]")).to_be_hidden()
    clear_next()
    pw.expect(apply).to_be_hidden()
    pw.expect(cancel).to_be_visible()
    pw.expect(position).to_have_text("3 of 3")
    pw.expect(dont_suggest).not_to_be_checked()
    previous.click()
    pw.expect(dont_suggest).to_be_checked()
    previous.click()
    pw.expect(dont_suggest).to_be_checked()
    dont_suggest.uncheck()
    down.click()
    pw.expect(position).to_have_text("1 of 3")
    pw.expect(dont_suggest).not_to_be_checked()
    apply.click()
    pw.expect(finder).to_contain_text("Don’t suggest · LRCLIB #2")
    pw.expect(current).to_contain_text("Can you hear us")
    search.click()
    pw.expect(tracks.first).to_be_checked()
    pw.expect(position).to_have_text("1 of 3")
    pw.expect(dont_suggest).not_to_be_checked()
    following.click()
    pw.expect(dont_suggest).to_be_checked()
    page.reload()
    finder.get_by_role("button", name="Clear declined versions for").click()
    pw.expect(finder).not_to_contain_text("Don’t suggest · LRCLIB")
    pw.expect(current).to_contain_text("Can you hear us")
    page.context.close()


def test_replace_embedded_words_with_no_lyrics(browser_factory, lyrics_server):
    base, root = lyrics_server
    path = next(root.glob("Dingoes*/Little*/01 Pavlov's Bell.m4a"))
    audio = MP4(path)
    audio["©lyr"] = ["Instrumental"]
    # Two track language values still describe a single embedded lyric field.
    language = "----:com.apple.iTunes:LANGUAGE"
    audio[language] = [b"eng", b"fra"]
    audio.save()
    page = browser_factory("chromium").new_page()
    page.on("dialog", lambda dialog: dialog.accept())
    page.goto(f"{base}/album/demo-rel-dingoes")
    section = page.locator("#album-lyrics")
    search = section.get_by_role("button", name="Find lyrics")
    row = section.locator("[data-lyric-row]").first
    panel = section.locator("[data-lyric-panel]:visible")
    draft = row.locator("[data-next]")

    def stage():
        search.click()
        pw.expect(draft.locator("[data-read]")).to_be_visible()
        previous = panel.get_by_role("button", name="Previous version")
        pw.expect(previous).to_be_enabled()
        previous.click()
        pw.expect(panel.locator("[data-mark]")).to_be_visible()
        pw.expect(panel.locator("[data-mark]")).to_have_text("No lyrics")
        pw.expect(draft.locator("[data-read]")).to_be_visible()
        panel.locator("[data-choose]").click()
        pw.expect(draft.locator("[data-next-heading]")).to_have_text("No lyrics")
        pw.expect(draft.locator("[data-next-facts]")).to_have_text("No linguistic content")
        pill = draft.get_by_text("No linguistic content", exact=True)
        assert pill.evaluate("""el => {
            const box = el.getBoundingClientRect();
            return parseFloat(getComputedStyle(el).borderRadius) >= box.height / 2
                && box.width < el.parentElement.clientWidth;
        }""")
        pw.expect(row.locator("[data-current]")).to_contain_text("Instrumental")

    stage()
    section.get_by_role("button", name="Cancel").click()
    pw.expect(search).to_be_visible()
    assert MP4(path)["©lyr"] == ["Instrumental"]
    stage()
    section.get_by_role("button", name="Apply lyrics").click()
    current = section.locator("#lyrics-local [data-current]").first
    pw.expect(current.get_by_text("No linguistic content", exact=True)).to_be_visible()
    pw.expect(current).to_contain_text("Embedded")
    assert "©lyr" not in MP4(path)
    page.get_by_role("button", name="Undo this lyrics change").click()
    pw.expect(current).to_contain_text("Instrumental")
    assert MP4(path)[language] == [b"eng", b"fra"]
    page.context.close()


def test_apply_lyrics_and_undo_from_history(browser_factory, lyrics_server):
    base, root = lyrics_server
    folder = root / "Dingoes Ate My Baby" / "Little Bit o' Hoot, Whole Lotta Nanny"
    first, _, last = sorted(folder.glob("*.m4a"))
    page = browser_factory("chromium").new_page()
    page.on("dialog", lambda dialog: dialog.accept())
    page.goto(f"{base}/album/demo-rel-dingoes")
    section = page.locator("#album-lyrics")
    if not section.locator("[data-fold=lyrics]").evaluate("el => el.open"):
        section.locator("[data-fold=lyrics] > summary").click()
    section.get_by_role("button", name="Find lyrics").click()
    apply = section.get_by_role("button", name="Apply lyrics")
    pw.expect(apply).to_be_enabled()
    assert "©lyr" not in MP4(first)
    assert "----:com.apple.iTunes:LANGUAGE" not in MP4(last)
    apply.click()
    pw.expect(section.locator("[data-current]").first).to_contain_text("Line-synced")
    assert "[00:00]" in MP4(first)["©lyr"][0]
    assert "©lyr" not in MP4(last)
    assert MP4(last)["----:com.apple.iTunes:LANGUAGE"] == [b"zxx"]
    pw.expect(section.locator("[data-current]").last).to_contain_text("No linguistic content")
    history = page.locator(".album-history")
    if not history.locator("details[data-fold=history]").evaluate("el => el.open"):
        history.locator("summary").first.click()
    changes = history.locator(".tag-changes").filter(has_text="Lyrics").first
    lines = changes.locator(".tag-changes__line")
    pw.expect(lines).to_have_count(3)
    pw.expect(lines.last).to_contain_text("No lyrics (zxx)")
    for width in (1280, 375):
        page.set_viewport_size({"width": width, "height": 800})
        assert changes.evaluate("el => el.scrollWidth <= el.clientWidth")
        assert lines.evaluate_all("""rows => rows.slice(1).every((row, i) =>
            row.getBoundingClientRect().top >= rows[i].getBoundingClientRect().bottom)""")
    history.get_by_role("button", name="Undo this lyrics change").click()
    current = section.locator("#lyrics-local [data-current]")
    pw.expect(current.first).to_contain_text("No local lyrics")
    pw.expect(current.last.get_by_role("link", name="No lyrics")).to_be_visible()
    assert "©lyr" not in MP4(first)
    assert "----:com.apple.iTunes:LANGUAGE" not in MP4(last)
    page.context.close()


def test_timing_inbox_reviews_only_the_discovered_copy(browser_factory, tmp_path, htmx_ready):
    # A dedicated demo keeps the scheduler and opt-in out of other cases.
    for base in _run_demo_server(tmp_path, app_module="harmonist.web.main:app"):
        folder = tmp_path / "harmonist-demo" / "Stillwater" / "Fever Dog"
        path, unchanged, _ = sorted(folder.glob("*.mp3"))
        tags = ID3(unchanged)
        tags.add(USLT(encoding=3, lang="eng", desc="", text="A different verse"))
        tags.save()
        tags = ID3(path)
        words = (
            "The house lights dim\nThe bassist counts to four\n"
            "A snare drum wakes the neighbours\nAnd the crowd calls out for more"
        )
        tags.add(USLT(encoding=3, lang="XXX", desc="Original", text=words))
        tags.add(USLT(encoding=3, lang="fra", desc="", text="Des mots différents"))
        tags.save()
        page = browser_factory().new_page()
        page.goto(f"{base}/album/demo-rel-fever-std")
        pw.expect(page.locator("#lyrics-local")).to_contain_text("Fever Dog")
        page.goto(f"{base}/settings")
        opt_in = page.get_by_role("combobox", name="LRCLIB background updates")
        pw.expect(opt_in).to_have_value("off")
        opt_in.select_option(label="On")
        htmx_ready(page.get_by_role("button", name="Save settings", exact=True)).click()
        pw.expect(page.get_by_text("Settings saved", exact=True)).to_be_visible()
        pw.expect(opt_in).to_have_value("on")
        inbox = f"{base}/?tab=inbox"
        page.goto(inbox)
        group = page.locator("#inbox-lyrics-timing")
        pw.expect(group).to_contain_text("Plain text →", timeout=15000)
        group.get_by_role("link", name="Fever Dog").click()
        section = page.locator("#album-lyrics")
        pw.expect(section).to_contain_text("1 of 3 tracks")
        summary = section.locator(".lyrics-summary")
        pw.expect(summary.locator(".tag-changes__after")).to_have_count(1)
        track = summary.locator("[data-title='Fever Dog']")
        # The proposal for copy 2 is visible without displacing copy 1.
        pw.expect(track.locator("[data-position]")).to_have_text("1 of 2")
        pw.expect(track.locator("[data-copy]:not([inert])")).to_contain_text("French")
        pw.expect(track).to_contain_text("Copy 2")
        pw.expect(track.locator(".tag-changes__before")).to_have_text("Plain text")
        after = track.locator(".tag-changes__after")
        pw.expect(after).to_have_text("Line-synced")
        assert after.evaluate("""el => {
            const before = getComputedStyle(el.parentElement.querySelector('.tag-changes__before'));
            const proposed = getComputedStyle(el);
            return proposed.backgroundColor !== before.backgroundColor
                && Number(proposed.fontWeight) > Number(before.fontWeight);
        }""")
        pw.expect(summary.locator("[data-title='Love Thing']")).to_contain_text("No change")
        pw.expect(summary.locator("[data-title='Chelsea Hotel']")).to_contain_text(
            "No local lyrics"
        )
        track.get_by_role("button", name="Next local lyrics for Fever Dog").press("Enter")
        pw.expect(track.locator("[data-copy]:not([inert])")).to_contain_text("Original")
        pw.expect(after).to_be_visible()
        section.locator("summary").press("Enter")
        pw.expect(section.locator("#lyrics-digest")).to_contain_text("1 timing upgrade")
        section.locator("summary").press("Enter")
        htmx_ready(section.get_by_role("button", name="Review timing upgrades")).click()
        pw.expect(
            section.locator("[data-target]").filter(has_text="Original").locator("[data-next]")
        ).to_contain_text("Same words")
        htmx_ready(section.get_by_role("button", name="Cancel")).click()
        pw.expect(track.locator(".tag-changes__after")).to_have_text("Line-synced")
        pw.expect(section.get_by_role("button", name="Review timing upgrades")).to_be_visible()
        assert ID3(path)["USLT:Original:XXX"].text == words
        page.goto(inbox)
        group.locator(".update-pick").check()
        htmx_ready(group.locator('[hx-post="/lyrics-updates/timing"]')).click()
        pw.expect(group).to_have_count(0)
        assert ID3(path)["USLT:Original:XXX"].text.startswith("[")
        assert ID3(path)["USLT::fra"].text == "Des mots différents"
        page.context.close()
