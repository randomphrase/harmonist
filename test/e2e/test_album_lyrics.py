"""The Lyrics section must land beside Tracks after the HTMX comparison."""

import os

import pytest
from mutagen.mp4 import MP4

pytestmark = pytest.mark.skipif(os.environ.get("RUN_E2E") != "1", reason="e2e disabled")
pw = pytest.importorskip("playwright.sync_api")


def test_local_lyrics_land_in_their_own_section(browser_factory, public_demo_server):
    base, root = public_demo_server
    folder = root / "Dingoes Ate My Baby" / "Little Bit o' Hoot, Whole Lotta Nanny"
    first, second, _ = sorted(folder.glob("*.m4a"))
    audio = MP4(first)
    audio["©lyr"] = ["[00:01.00]A bell rings"]
    audio.save()
    audio = MP4(second)
    audio["©lyr"] = ["Sleep softly"]
    audio.save()
    second.with_suffix(".lrc").write_text("[00:01.00]<00:01.00>Sleep <00:01.65>softly")

    page = browser_factory("chromium").new_page()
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
    for width in (1280, 360):
        page.set_viewport_size({"width": width, "height": 850})
        assert section.evaluate("el => el.scrollWidth <= el.clientWidth")
    page.context.close()
