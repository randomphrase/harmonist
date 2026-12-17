"""A tag update group's heading, in a browser (#1217).

The rung pytest can't reach: whether the pager on the heading that folds the
group pages without folding it, and the Inbox's own refresh sends the page
back; whether a fold survives that refresh, and hides the pager until it's
unfolded (#1221); whether the count beside the title shows only while it says
something the pager doesn't; whether Apply, always shown, can be pressed only
once something is ticked; and whether the page size beneath the pager sends
the size chosen and the page being looked at.

The server pages tag updates one at a time (`inbox_update_pages_app`), so the
Enrichment group's updates fill a page each.

Opt-in: requires playwright and RUN_E2E=1. Run via `make e2e`."""

from __future__ import annotations

import os
import re
from urllib.parse import parse_qs, urlsplit

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_E2E") != "1", reason="e2e disabled (set RUN_E2E=1)"
)
pw = pytest.importorskip("playwright.sync_api")

#: Albums with an update on the server, as in `test_inbox_bulk_apply`: the
#: demo's own, and the two its app module drifts.
ALBUMS = ("demo-rel-blues-brothers", "demo-rel-barryjive", "demo-rel-sex-bob-omb")


def fetching(**params: str):
    """A request for the Inbox carrying `params`. Waited for by its values:
    a refresh already queued can go first, and sends the page as it was."""

    def match(request) -> bool:
        url = urlsplit(request.url)
        sent = parse_qs(url.query)
        return (
            request.method == "GET"
            and url.path == "/tasks"
            and all(sent.get(name) == [value] for name, value in params.items())
        )

    return match


# Resolves once the Inbox's own refresh has been swapped in: the pager reads
# the same before it as after, if the page survived it, so waiting on the text
# would pass before the refresh had landed.
REFRESH = """() => new Promise(resolve => {
    document.body.addEventListener('htmx:afterSettle', function settled(e) {
        if (e.detail.target.id !== 'task-list') return;
        document.body.removeEventListener('htmx:afterSettle', settled);
        resolve();
    });
    htmx.trigger(document.body, 'inbox-changed');
})"""


def test_the_heading_folds_pages_and_applies(browser_factory, update_pages_server: str) -> None:
    base = update_pages_server
    page = browser_factory("chromium").new_page(viewport={"width": 1280, "height": 900})

    # Every level to the Inbox, so the Enrichment updates are listed.
    page.goto(f"{base}/settings")
    page.locator(
        '.update-routing__row[data-level="settings"] label:has(.update-routing__review)'
    ).click()
    with page.expect_response(lambda r: r.url.endswith("/settings") and r.request.method == "POST"):
        page.get_by_role("button", name="Save settings", exact=True).click()
    # Looking at an album is what flags its update in the demo.
    for album in ALBUMS:
        page.request.get(f"{base}/library/{album}/compare", headers={"HX-Request": "true"})

    page.goto(f"{base}/?tab=inbox")
    group = page.locator("#update-group-enrichment")
    fold = group.locator("#group-TAG-UPDATES-ENRICHMENT")
    summary = fold.locator("summary")
    title = summary.get_by_role("heading", name="Tag updates")
    count = title.get_by_text(re.compile(r"^· \d+$"))
    shown = summary.locator(".inbox-pager__range")
    cards = group.locator(".update-card")
    apply = group.locator(".update-group__apply")
    every = group.get_by_label("All shown")

    pw.expect(shown).to_have_text(re.compile(r"1–1 of \d+"))
    total = int(shown.inner_text().rsplit(" ", 1)[1])
    # Several, to page through, and few enough for the largest page to hold
    # them all.
    assert 2 <= total <= 3, total
    # The pager says how many there are while the group is open.
    pw.expect(count).to_be_hidden()

    # Apply is there with nothing ticked, but can't be pressed until
    # something is. Select-all ticks the card shown.
    pw.expect(apply).to_be_visible()
    pw.expect(apply).to_be_disabled()
    pw.expect(apply).to_have_text("Apply", ignore_case=True)
    every.check()
    pw.expect(apply).to_be_enabled()
    pw.expect(apply).to_have_text("Apply 1 update", ignore_case=True)
    every.uncheck()
    pw.expect(apply).to_be_disabled()

    # Next, on the heading, sends the page after without folding the group.
    first = cards.first.get_attribute("id")
    with page.expect_request(fetching(**{"first.tags-enrichment": "2"})):
        summary.get_by_role("button", name="Next page").click()
    pw.expect(shown).to_have_text(f"2–2 of {total}")
    pw.expect(group.locator(f"#{first}")).to_have_count(0)
    pw.expect(cards).to_have_count(1)
    assert fold.evaluate("details => details.open") is True
    # Nor does a click on the pager's words, beside the steps.
    shown.click()
    assert fold.evaluate("details => details.open") is True

    # The Inbox's own refresh sends the page back, and stays on it.
    with page.expect_request(fetching(**{"first.tags-enrichment": "2"})):
        page.evaluate(REFRESH)
    pw.expect(shown).to_have_text(f"2–2 of {total}")

    # The title folds the group, leaving only the title, its chip and the
    # count beside it on the heading: there's no page to step to in a section
    # out of sight (#1221). The refresh leaves it folded, and unfolded, the
    # pager is back on the page it was on.
    title.click()
    assert fold.evaluate("details => details.open") is False
    pw.expect(count).to_be_visible()
    pw.expect(summary.locator(".inbox-pager")).to_be_hidden()
    pw.expect(apply).to_be_hidden()
    page.evaluate(REFRESH)
    assert fold.evaluate("details => details.open") is False
    pw.expect(summary.locator(".inbox-pager")).to_be_hidden()
    title.click()
    pw.expect(fold).to_have_attribute("open", "")
    pw.expect(shown).to_have_text(f"2–2 of {total}")

    # A bigger page keeps the cards being looked at: the second is on the
    # first page of three. They fit on it, so there are no pages to step
    # through, and the count beside the title stays.
    with page.expect_request(
        fetching(**{"show.tags-enrichment": "3", "first.tags-enrichment": "2"})
    ):
        group.get_by_label("Show", exact=True).select_option("3")
    pw.expect(cards).to_have_count(total)
    pw.expect(shown).to_have_count(0)
    pw.expect(count).to_be_visible()
    pw.expect(group.get_by_label("Show", exact=True)).to_have_value("3")
    page.context.close()
