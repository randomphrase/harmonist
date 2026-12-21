"""The Lyrics section must land beside Tracks after the HTMX comparison."""

import os

import pytest
from mutagen.mp4 import MP4

pytestmark = pytest.mark.skipif(os.environ.get("RUN_E2E") != "1", reason="e2e disabled")
pw = pytest.importorskip("playwright.sync_api")
LONG_TITLE = "Pavlov's Bell (Live at the Sunnydale High School Auditorium)"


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
    pw.expect(rows).to_have_count(3)
    pw.expect(section).to_contain_text("2 of 3 tracks with lyrics")
    pw.expect(rows.first).to_contain_text("Pavlov's Bell")
    pw.expect(rows.first).to_contain_text("Line-synced")
    pw.expect(rows.nth(1)).to_contain_text("Hellmouth Lullaby")
    pw.expect(rows.nth(1)).to_contain_text("Plain text")
    pw.expect(rows.nth(1)).to_contain_text("Embedded")
    pw.expect(rows.nth(1)).to_contain_text("Word-synced")
    pw.expect(rows.nth(1)).to_contain_text("LRC file")
    pw.expect(rows.last).to_contain_text("No local lyrics")
    pw.expect(rows.last.get_by_role("button")).to_have_count(0)
    excerpts = section.locator("#lyrics-summary [data-read]")
    pw.expect(excerpts).to_have_count(3)
    dialog = section.get_by_role("dialog")
    for width in (1280, 768, 640, 360):
        page.set_viewport_size({"width": width, "height": 850})
        assert section.evaluate("el => el.scrollWidth <= el.clientWidth")
        boxes = [excerpt.bounding_box() for excerpt in excerpts.all()]
        for box in boxes:
            assert box["x"] == boxes[0]["x"] and box["width"] == boxes[0]["width"]
            assert box["width"] >= width * 0.7
        assert boxes[1]["y"] + boxes[1]["height"] < boxes[2]["y"]
        preview = rows.first.inner_text()
        assert "A bell rings\nThe hallway clears\nI count the echoes" in preview
        assert "disappears" not in preview and "[00:" not in preview and "[ar:" not in preview
        assert "Have somewhere" not in rows.nth(1).inner_text()
        excerpts.first.press("Enter")
        pw.expect(dialog).to_contain_text("I count the echoes\n\nThen the last one disappears")
        page.keyboard.press("Escape")
        pw.expect(excerpts.first).to_be_focused()
        excerpts.last.click()
        pw.expect(dialog).to_contain_text("Have somewhere to go")
        assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
        dialog.get_by_role("button", name="Close").click()
    page.context.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_lyrics_search_and_preview_require_separate_actions(
    browser_factory, public_demo_server, engine
):
    base, root = public_demo_server
    folder = root / "Barry Jive and the Uptown Five" / "After Hours"
    first, second, _ = sorted(folder.glob("*.flac"))
    first.with_suffix(".lrc").write_text("[00:12]Local words")
    long_line = "Just words " * 18 + "at the end"
    second.with_suffix(".lrc").write_text(f"{long_line}\nLine two\nLine three\nLast line")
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
    dialog = page.locator("#album-lyrics").get_by_role("dialog")
    pw.expect(dialog).to_contain_text("crowd")
    page.keyboard.press("Escape")
    pw.expect(dialog).to_be_hidden()
    pw.expect(words).to_be_focused()
    assert "crowd" not in words.inner_text()
    finder.get_by_role("button", name="Use for Wednesday Night").click()
    next_words = finder.locator("[data-next] [data-read]")
    pw.expect(next_words).to_contain_text("The house lights dim")
    current = finder.locator("[data-current] [data-read]")
    for width in (375, 768, 1024, 1280):
        page.set_viewport_size({"width": width, "height": 860})
        for side in ("[data-current]", "[data-next]", "[data-version]:visible"):
            cell = finder.locator(side)
            preview_box = cell.locator("[data-read]").bounding_box()
            facts_box = cell.locator(".art-row__facts").bounding_box()
            assert preview_box and facts_box
            assert preview_box["width"] > 2 * preview_box["height"]
            assert facts_box["y"] >= preview_box["y"] + preview_box["height"]
        lines = current.locator("[data-line]")
        pw.expect(lines).to_have_text([long_line, "Line two", "Line three"])
        assert lines.first.evaluate(
            """el => el.scrollWidth > el.clientWidth &&
                     getComputedStyle(el).textOverflow === 'ellipsis' &&
                     el.clientHeight <= parseFloat(getComputedStyle(el).lineHeight) + 1"""
        )
        assert lines.nth(1).bounding_box()["y"] > lines.first.bounding_box()["y"]
        assert finder.evaluate("el => el.scrollWidth <= el.clientWidth")
    summary = page.locator("#lyrics-summary")
    pw.expect(summary).to_be_hidden()
    toggle.click()
    pw.expect(summary).to_be_visible()
    pw.expect(summary).to_contain_text("Local words")
    assert "The house lights dim" not in summary.inner_text()
    toggle.click()
    next_words.click()
    pw.expect(dialog).to_contain_text("crowd")
    dialog.get_by_role("button", name="Close").click()
    current.click()
    pw.expect(dialog).to_contain_text("at the end")
    pw.expect(dialog).to_contain_text("Last line")
    page.keyboard.press("Escape")
    finder.get_by_role("button", name="Remove choice for Wednesday Night").click()
    pw.expect(next_words).to_have_count(0)
    assert len(calls) == 2
    toggle.click()
    pw.expect(words).to_be_hidden()
    toggle.click()
    pw.expect(words).to_be_visible()
    assert len(calls) == 2
    pw.expect(summary).to_be_hidden()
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
    choose = finder.get_by_role("button", name="Use for")
    exclude = panel.get_by_role("checkbox", name="Don’t use")
    previous = panel.get_by_role("button", name="Previous version")
    following = panel.get_by_role("button", name="Next version")
    pw.expect(tracks).to_have_count(3)
    pw.expect(panel).to_have_count(1)
    pw.expect(finder.locator(".art-rows__head > *")).to_have_text(["Current", "Next"])
    up = finder.get_by_role("button", name="Previous row")
    down = finder.get_by_role("button", name="Next row")
    rows = finder.locator(".art-row")
    picker = finder.locator(".art-pick__picker")
    pw.expect(up).to_be_disabled()
    pw.expect(down).to_be_enabled()

    def beside(index):
        pw.expect(tracks.nth(index)).to_be_checked()
        row = rows.nth(index).bounding_box()
        card = picker.bounding_box()
        use = choose.bounding_box()
        slot = rows.nth(index).locator(".art-row__slot").bounding_box()
        offered = panel.locator(".lyrics-preview:visible").bounding_box()
        assert row and card and use and slot and offered
        assert abs(row["y"] - card["y"]) < 2
        assert abs(row["height"] - card["height"]) < 2
        assert row["x"] + row["width"] <= use["x"] < use["x"] + use["width"] <= card["x"]
        # Metadata can have different heights. Use points from excerpt to excerpt.
        for box in (slot, offered):
            assert abs(use["y"] + use["height"] / 2 - (box["y"] + box["height"] / 2)) < 3

    beside(0)
    second_y = rows.nth(1).evaluate("el => el.offsetTop")
    down.click()
    beside(1)
    assert rows.nth(1).evaluate("el => el.offsetTop") == second_y
    down.click()
    beside(2)
    pw.expect(down).to_be_disabled()
    up.click()
    beside(1)
    rows.first.locator(".art-row__select").click()
    beside(0)
    pw.expect(previous).to_be_disabled()
    choose.click()
    pw.expect(finder.get_by_role("status").filter(has_text="1 chosen")).to_be_visible()
    following.click()
    exclude.check()
    pw.expect(choose).to_be_disabled()
    previous.click()
    pw.expect(finder.get_by_role("img", name="Already in Next")).to_be_visible()
    pw.expect(rows.first.locator("[data-next]")).to_contain_text("#1")
    # The timing label should still fit on one line at the narrowest desktop width.
    page.set_viewport_size({"width": 1024, "height": 860})
    assert rows.first.locator("[data-selection]").evaluate(
        "el => el.clientHeight <= parseFloat(getComputedStyle(el).lineHeight) + 1"
    )
    following.click()
    pw.expect(version).to_have_value("3")
    down.click()
    pw.expect(version).to_have_value("1")
    pw.expect(choose).to_be_enabled()
    choose.click()
    up.click()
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
        if width < 1024:
            down.click()
            row = rows.nth(1).bounding_box()
            card = picker.bounding_box()
            assert row and card and 0 <= card["y"] - row["y"] - row["height"] < 16
            assert card["y"] + card["height"] <= rows.nth(2).bounding_box()["y"]
            up.click()
    finder.get_by_role("button", name="Reset choices").click()
    pw.expect(exclude).not_to_be_checked()
    pw.expect(choose).to_be_enabled()
    pw.expect(finder.get_by_role("status").filter(has_text="0 chosen")).to_be_visible()
    choose.click()
    down.click()
    rows.first.get_by_role("button", name="Preview LRCLIB #2").click()
    pw.expect(tracks.first).to_be_checked()
    pw.expect(finder.locator("[data-next] [data-read]")).to_have_count(1)
    finder.get_by_text("Change tracks", exact=True).click()
    search.click()
    pw.expect(finder.get_by_role("status").filter(has_text="0 chosen")).to_be_visible()
    pw.expect(choose).to_be_enabled()
    page.context.close()
