"""A track's Credits cell spans its MusicBrainz line without parting it from the title (#1101).

A table shares a spanning cell's extra height between the rows it spans. A
track whose credits run longer than its two readings would get a taller title
row, and its MusicBrainz line would drift away from the title it restates.
`test_web.py` can say the cell carries `rowspan="2"`; only a browser lays the
rows out.
"""

import os

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("RUN_E2E") != "1", reason="e2e disabled")
pw = pytest.importorskip("playwright.sync_api")

# Every Dingoes track differs from its release in a MusicBrainz id, so each one
# has a MusicBrainz line and a spanning Credits cell. The second track's credits
# fit within its two rows; the third's run to a third line.
ALBUM_ID = "demo-rel-dingoes"


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_a_long_credits_cell_leaves_the_title_row_its_own_height(
    browser_factory, public_demo_server, engine
):
    base, _ = public_demo_server
    page = browser_factory(engine).new_page(viewport={"width": 1280, "height": 900})
    page.goto(f"{base}/album/{ALBUM_ID}")
    tracks = page.locator("tbody.track-diff__track--spanned")
    pw.expect(tracks).to_have_count(3)
    page.locator("label:has-text('Show identifiers') input[type=checkbox]").check()
    pw.expect(tracks.locator("tr.track-diff__mb").first).to_be_visible()

    # The second track rather than the first: WebKit draws the rule between
    # tracks inside the lower track's first row, a pixel the first track lacks.
    _, fits, long = tracks.evaluate_all(
        """tbodies => tbodies.map(tbody => ({
            row: tbody.rows[0].getBoundingClientRect().height,
            line: tbody.rows[1].getBoundingClientRect().height,
            cell: tbody.querySelector('.track-diff__credit-cell').getBoundingClientRect().height,
        }))"""
    )
    # The case is live: the long cell is taller than the two rows the other fills.
    assert long["cell"] > fits["row"] + fits["line"]
    # Chromium shares the extra between the rows; WebKit already gives it all
    # to the last, so only Chromium fails without the `height: 0` rule.
    assert long["row"] == pytest.approx(fits["row"], abs=0.5)
    page.context.close()
