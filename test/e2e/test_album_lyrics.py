"""The Lyrics section must land beside Tracks after the HTMX comparison."""

import os

import pytest
from mutagen.mp4 import MP4

pytestmark = pytest.mark.skipif(os.environ.get("RUN_E2E") != "1", reason="e2e disabled")
pw = pytest.importorskip("playwright.sync_api")
LONG_TITLE = "Pavlov's Bell (Live at the Sunnydale High School Auditorium)"


def _assert_toggle_below_lyrics(row):
    words = row.locator("blockquote:has(summary) p:visible")
    pw.expect(words).to_have_count(1)
    text = words.bounding_box()
    toggle = row.locator("summary").bounding_box()
    assert toggle["y"] >= text["y"] + text["height"]


def _assert_columns(section, desktop):
    blocks = section.locator("blockquote").all()
    labels = section.locator('[id^="lyric-source-"]').all()
    assert len(blocks) == 3
    title = section.get_by_text(LONG_TITLE, exact=True).bounding_box()
    lyrics_left = blocks[0].bounding_box()["x"]
    for label, block in zip(labels, blocks, strict=True):
        words = block.bounding_box()
        source = label.bounding_box()
        if desktop:
            assert title["x"] + title["width"] <= source["x"]
            assert source["x"] + source["width"] <= words["x"]
            assert abs(source["y"] - words["y"]) < 10
            assert abs(words["x"] - lyrics_left) < 1
        else:
            assert source["y"] + source["height"] <= words["y"]


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_local_lyrics_land_in_their_own_section(browser_factory, public_demo_server, engine):
    base, root = public_demo_server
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
    rows = section.get_by_role("listitem")
    pw.expect(rows).to_have_count(2)
    pw.expect(rows.nth(0)).to_contain_text("Pavlov's Bell")
    pw.expect(rows.nth(0)).to_contain_text("Line-synced")
    pw.expect(rows.nth(1)).to_contain_text("Hellmouth Lullaby")
    pw.expect(rows.nth(1)).to_contain_text("Plain text")
    pw.expect(rows.nth(1)).to_contain_text("Embedded")
    pw.expect(rows.nth(1)).to_contain_text("Word-synced")
    pw.expect(rows.nth(1)).to_contain_text("LRC file")
    pw.expect(section.locator("summary")).to_have_count(2)
    first_toggle = rows.first.locator("summary")
    second_toggle = rows.nth(1).locator("summary")
    for width in (1280, 768, 640, 360):
        page.set_viewport_size({"width": width, "height": 850})
        pw.expect(first_toggle).to_contain_text("Show more", use_inner_text=True)
        _assert_columns(section, desktop=width >= 768)
        assert "Line-synced" not in first_toggle.inner_text()
        _assert_toggle_below_lyrics(rows.first)
        _assert_toggle_below_lyrics(rows.nth(1))
        preview = rows.first.inner_text()
        assert "A bell rings\nThe hallway clears\nI count the echoes" in preview
        assert "disappears" not in preview and "[00:" not in preview and "[ar:" not in preview
        assert "Sleep softly" in rows.nth(1).inner_text()
        assert "Have somewhere" not in rows.nth(1).inner_text()
        assert section.evaluate("el => el.scrollWidth <= el.clientWidth")
        first_toggle.press("Enter")
        pw.expect(first_toggle).to_contain_text("Show less", use_inner_text=True)
        _assert_toggle_below_lyrics(rows.first)
        assert "I count the echoes\n\nThen the last one disappears" in rows.first.inner_text()
        assert rows.first.inner_text().count("A bell rings") == 1
        assert "Have somewhere" not in rows.nth(1).inner_text()
        second_toggle.click()
        _assert_columns(section, desktop=width >= 768)
        _assert_toggle_below_lyrics(rows.nth(1))
        assert "Have somewhere to go" in rows.nth(1).inner_text()
        assert section.evaluate("el => el.scrollWidth <= el.clientWidth")
        first_toggle.click()
        assert "disappears" not in rows.first.inner_text()
        assert "Have somewhere to go" in rows.nth(1).inner_text()
        second_toggle.press("Space")
        pw.expect(second_toggle).to_contain_text("Show more", use_inner_text=True)
    page.context.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_lyrics_search_and_preview_require_separate_actions(
    browser_factory, public_demo_server, engine
):
    base, root = public_demo_server
    folder = root / "Barry Jive and the Uptown Five" / "After Hours"
    first, second, _ = sorted(folder.glob("*.flac"))
    first.with_suffix(".lrc").write_text("[00:12]Local words")
    second.with_suffix(".lrc").write_text("Just words")
    page = browser_factory(engine).new_page(viewport={"width": 375, "height": 800})
    calls = []
    page.on(
        "request",
        lambda r: calls.append(r.url) if "/lyrics" in r.url and r.method == "POST" else None,
    )
    page.goto(f"{base}/album/demo-rel-barryjive")
    finder = page.locator("#lyrics-finder")
    toggle = finder.locator(":scope > summary")
    toggle.press("Enter")
    boxes = finder.get_by_role("checkbox")
    pw.expect(boxes).to_have_count(3)
    pw.expect(boxes.first).not_to_be_checked()
    pw.expect(boxes.nth(1)).to_be_checked()
    pw.expect(boxes.last).to_be_checked()
    boxes.last.uncheck()
    assert not calls
    finder.get_by_role("button", name="Search LRCLIB").click()
    preview = finder.get_by_role("button", name="Preview LRCLIB #1")
    pw.expect(preview).to_be_visible()
    assert len(calls) == 1
    assert "Wednesday Night" in finder.inner_text()
    assert "Last Orders" not in finder.inner_text()
    assert "The house lights dim" not in finder.inner_text()
    preview.press("Enter")
    words = finder.locator(".lyrics-preview [data-read]")
    pw.expect(words).to_contain_text("The house lights dim")
    assert len(calls) == 2
    assert "crowd" not in words.inner_text()
    words.press("Space")
    dialog = finder.get_by_role("dialog")
    pw.expect(dialog).to_contain_text("crowd")
    page.keyboard.press("Escape")
    pw.expect(dialog).to_be_hidden()
    pw.expect(words).to_be_focused()
    assert "crowd" not in words.inner_text()
    pw.expect(finder.get_by_text("Current", exact=True)).to_be_visible()
    pw.expect(finder.get_by_text("Next", exact=True)).to_be_visible()
    finder.get_by_role("button", name="Use", exact=True).click()
    next_words = finder.locator("[data-next] [data-read]")
    pw.expect(next_words).to_contain_text("The house lights dim")
    next_words.click()
    pw.expect(dialog).to_contain_text("crowd")
    dialog.get_by_role("button", name="Close").click()
    finder.locator("[data-current] [data-read]").click()
    pw.expect(dialog).to_contain_text("Just words")
    page.keyboard.press("Escape")
    finder.get_by_role("button", name="Remove choice for Wednesday Night").click()
    pw.expect(finder.locator("[data-next]")).to_be_hidden()
    assert len(calls) == 2
    for width in (375, 640, 1280):
        page.set_viewport_size({"width": width, "height": 860})
        assert finder.evaluate("el => el.scrollWidth <= el.clientWidth")
    toggle.click()
    pw.expect(words).to_be_hidden()
    toggle.click()
    pw.expect(words).to_be_visible()
    assert len(calls) == 2
    pw.expect(page.locator("#album-lyrics")).to_contain_text("Local words")
    page.context.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_lyrics_choices_and_exclusions_are_per_track_drafts(
    browser_factory, public_demo_server, engine
):
    base, _ = public_demo_server
    page = browser_factory(engine).new_page(viewport={"width": 1280, "height": 860})
    page.goto(f"{base}/album/demo-rel-rural-juror")
    finder = page.locator("#lyrics-finder")
    finder.locator(":scope > summary").click()
    search = finder.get_by_role("button", name="Search LRCLIB")
    search.click()
    panel = finder.locator("[data-lyric-panel]:visible")
    tracks = finder.get_by_role("radio")
    version = panel.get_by_role("combobox")
    choose = panel.get_by_role("button", name="Use", exact=True)
    exclude = panel.get_by_role("checkbox", name="Don’t use")
    previous = panel.get_by_role("button", name="Previous version")
    following = panel.get_by_role("button", name="Next version")
    pw.expect(tracks).to_have_count(3)
    pw.expect(panel).to_have_count(1)
    pw.expect(previous).to_be_disabled()
    choose.click()
    pw.expect(finder.get_by_role("status").filter(has_text="1 chosen")).to_be_visible()
    following.click()
    exclude.check()
    pw.expect(choose).to_be_disabled()
    previous.click()
    pw.expect(panel.get_by_role("button", name="In Next")).to_be_disabled()
    pw.expect(finder.locator("[data-next]:visible")).to_contain_text("#1")
    following.click()
    pw.expect(version).to_have_value("3")
    tracks.nth(1).check()
    pw.expect(version).to_have_value("1")
    pw.expect(choose).to_be_enabled()
    choose.click()
    tracks.first.check()
    version.select_option("2")
    pw.expect(exclude).to_be_checked()
    exclude.uncheck()
    choose.press("Enter")
    previous.click()
    pw.expect(choose).to_be_enabled()
    pw.expect(finder.get_by_role("status").filter(has_text="2 chosen")).to_be_visible()
    following.click()
    exclude.check()
    pw.expect(finder.get_by_role("status").filter(has_text="1 chosen")).to_be_visible()
    assert not finder.locator(".lyrics-preview [data-read]").count()
    for width in (1280, 768, 375):
        page.set_viewport_size({"width": width, "height": 860})
        assert finder.evaluate("el => el.scrollWidth <= el.clientWidth")
    finder.get_by_role("button", name="Reset choices").click()
    pw.expect(exclude).not_to_be_checked()
    pw.expect(choose).to_be_enabled()
    pw.expect(finder.get_by_role("status").filter(has_text="0 chosen")).to_be_visible()
    choose.click()
    panel.get_by_role("button", name="Preview LRCLIB #2").click()
    pw.expect(finder.locator("[data-next] [data-read]")).to_have_count(1)
    finder.get_by_text("Change tracks", exact=True).click()
    search.click()
    pw.expect(finder.get_by_role("status").filter(has_text="0 chosen")).to_be_visible()
    pw.expect(choose).to_be_enabled()
    page.context.close()
