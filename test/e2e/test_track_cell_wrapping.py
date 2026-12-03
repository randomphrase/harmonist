"""A value that wraps in the track table keeps its parts together.

Three things about where a line breaks, which only a browser lays out:

* A MusicBrainz value's hexagon goes to the next line with the value's last
  word. Drawn as an `<svg>`, it was a break opportunity of its own, and a
  value that just filled its line left it alone on the next.
* An added value's lines all start where its first does, after the
  placeholder and the arrow, rather than back under the placeholder.
* A cell the MusicBrainz line leaves empty spans down beside it, so a work
  wrapping over two lines no longer pushes the line away from the title it
  restates.

And the hexagon is drawn at all. Its first CSS drawing, a `clip-path`, laid
out exactly as it should and WebKit painted nothing in a table cell.

Dingoes' third track is retitled by `credits_app`, so its row has a MusicBrainz
line, and its work is an addition. Squeezing the Work column to its narrowest
makes the work take every break it allows, while the title keeps its line.
"""

import io
import os

import pytest
from PIL import Image

pytestmark = pytest.mark.skipif(os.environ.get("RUN_E2E") != "1", reason="e2e disabled")
pw = pytest.importorskip("playwright.sync_api")

ALBUM_ID = "demo-rel-dingoes"

# The work cell's value, line by line; the hexagon and the last character it
# follows; and the title above the MusicBrainz line and the title on it.
MEASURE = """tbody => {
  const box = n => { const r = document.createRange(); r.selectNodeContents(n); return r.getBoundingClientRect(); };
  const work = tbody.rows[0].cells[2];
  const value = work.querySelector('.tag-fields__mb');
  const mark = value.querySelector('.mb-mark');
  const texts = [];
  const walk = document.createTreeWalker(value, NodeFilter.SHOW_TEXT);
  for (let n; (n = walk.nextNode());) if (n.data.trim() && !mark.contains(n)) texts.push(n);
  const starts = {};
  for (const n of texts) {
    const r = document.createRange(); r.selectNodeContents(n);
    for (const line of r.getClientRects()) {
      const top = Math.round(line.top);
      starts[top] = Math.min(starts[top] ?? Infinity, line.left);
    }
  }
  const title = box(tbody.rows[0].querySelector('.track-diff__lead .track-title') || tbody.rows[0].cells[1]);
  const mbTitle = box(tbody.rows[1].querySelector('.track-diff__lead .tag-fields__mb'));
  return {
    starts: Object.values(starts),
    arrow: work.querySelector('.tag-fields__arrow').getBoundingClientRect().right,
    line: title.height,
    gap: mbTitle.top - title.bottom,
  };
}"""

# The work's value held to the width of its words, so its hexagon doesn't fit
# beside them; then how far the hexagon sits from the last word's line.
NO_ROOM_FOR_THE_MARK = """tbody => {
  const value = tbody.rows[0].cells[2].querySelector('.tag-fields__mb');
  const mark = value.querySelector('.mb-mark');
  const words = document.createRange(); words.setStart(value, 0); words.setEndBefore(mark);
  value.style.width = `${words.getBoundingClientRect().width + 1}px`;
  const texts = [];
  const walk = document.createTreeWalker(value, NodeFilter.SHOW_TEXT);
  for (let n; (n = walk.nextNode());) if (n.data.trim() && !mark.contains(n)) texts.push(n);
  const last = texts.at(-1), end = last.data.trimEnd().length;
  const char = document.createRange(); char.setStart(last, end - 1); char.setEnd(last, end);
  const mid = r => (r.top + r.bottom) / 2;
  return {
    offLine: Math.abs(mid(mark.getBoundingClientRect()) - mid(char.getBoundingClientRect())),
    overrun: mark.getBoundingClientRect().right - value.getBoundingClientRect().right,
  };
}"""


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_a_wrapped_work_keeps_its_parts_together_beside_a_one_line_title(
    browser_factory, credits_server, engine
):
    page = browser_factory(engine).new_page(viewport={"width": 1280, "height": 900})
    page.goto(f"{credits_server}/album/{ALBUM_ID}")
    track = page.locator("tbody.track-diff__track--spanned").last
    pw.expect(track.locator("tr.track-diff__mb")).to_be_visible()
    pw.expect(page.locator("table.track-diff thead th").nth(2)).to_have_text("Work")
    squeeze = page.add_style_tag(
        content=".track-diff__track > tr:first-child > td:nth-child(3) { width: 1px }"
    )

    m = track.evaluate(MEASURE)
    # The case is live: the work wraps, and the title above the line doesn't.
    assert len(m["starts"]) > 1
    assert m["line"] < 30
    # Each line of the work starts at one x, past the arrow.
    assert max(m["starts"]) - min(m["starts"]) < 0.5
    assert min(m["starts"]) > m["arrow"]
    # The MusicBrainz line sits under the title, not under the work's last line.
    assert m["gap"] < m["line"] / 2

    # With no room for it, the hexagon goes down with the last word: neither
    # alone, nor run off the end of the line. (The squeeze leaves "Theme ⬢"
    # room to spare, so it can't ask this.)
    squeeze.evaluate("style => style.remove()")
    mark = track.evaluate(NO_ROOM_FOR_THE_MARK)
    assert mark["offLine"] < m["line"] / 2
    assert mark["overrun"] < 0.5
    # And the hexagon is there to see: the purple's green channel, well below
    # the white of an empty box.
    shot = Image.open(io.BytesIO(track.locator("td").nth(2).locator(".mb-mark").screenshot()))
    assert min(shot.convert("RGB").getchannel("G").getdata()) < 200
    page.context.close()
