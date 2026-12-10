"""A removal is marked as MusicBrainz's side, as an addition's value is (#1124).

`_value_pair` draws a removal as "value → ▭ ⬢", the outline standing where
MusicBrainz's value would. In the muted grey of an addition's outline, which
stands for the files, and with no hexagon, a track's "Björk → ▭" read as a
different notation from the album's "▭ → XW ⬢" beside it, and in a long
tracklist it was the one change a reader scanning for hexagons passed over.

Two things only a browser can see: the outline's colour, which is the
stylesheet's, and that the hexagon goes down a line with the outline rather
than alone, which is where the line breaks.
"""

import os

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("RUN_E2E") != "1", reason="e2e disabled")
pw = pytest.importorskip("playwright.sync_api")

# `removal_app` plants a writer on Dingoes' first track, which MusicBrainz
# credits to a composer and a lyricist: its Writer line is a removal, and the
# album's other credits are additions.
ALBUM_ID = "demo-rel-dingoes"

BORDER = "e => getComputedStyle(e).borderTopColor"
COLOUR = "e => getComputedStyle(e).color"

# The removal held to its outline's width, so the hexagon has no room beside
# it; then how far the hexagon sits from the outline's line.
NO_ROOM_FOR_THE_MARK = """removed => {
  const box = removed.querySelector('.tag-absent');
  const mark = removed.querySelector('.mb-mark');
  removed.style.width = `${box.getBoundingClientRect().width + 1}px`;
  const mid = r => (r.top + r.bottom) / 2;
  return Math.abs(mid(mark.getBoundingClientRect()) - mid(box.getBoundingClientRect()));
}"""


def _removal(page, host):
    page.goto(f"{host}/album/{ALBUM_ID}")
    removed = page.locator(".tag-fields__removed")
    pw.expect(removed).to_have_count(1)
    return removed


def test_a_removal_outline_is_in_musicbrainz_colour(browser_factory, removal_server):
    page = browser_factory().new_page(viewport={"width": 1280, "height": 900})
    outline = _removal(page, removal_server).locator(".tag-absent")
    addition = page.locator(".tag-added").first
    musicbrainz = addition.locator(".tag-fields__mb").evaluate(COLOUR)

    # MusicBrainz's side of the arrow, in the colour MusicBrainz's value has.
    assert outline.evaluate(BORDER) == musicbrainz
    # The case is live: an addition's outline, the files' side, is not.
    assert addition.locator(".tag-absent").evaluate(BORDER) != musicbrainz
    page.context.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_a_removal_keeps_its_hexagon_on_the_outlines_line(browser_factory, removal_server, engine):
    page = browser_factory(engine).new_page(viewport={"width": 1280, "height": 900})
    removed = _removal(page, removal_server)
    pw.expect(removed.locator(".tag-absent + .mb-mark")).to_have_count(1)

    # A line is about 19px; the two share one when their middles all but meet.
    assert removed.evaluate(NO_ROOM_FOR_THE_MARK) < 4
    page.context.close()
