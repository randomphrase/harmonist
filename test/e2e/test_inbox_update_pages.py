"""A tag update group's heading, in a browser (#1217).

The rung pytest can't reach: whether the pager on the heading that folds the
group pages without folding it, and the Inbox's own refresh sends the page
back; whether a fold survives that refresh, and hides the pager until it's
unfolded (#1221); whether the count beside the title shows only while it says
something the pager doesn't; whether Apply, always shown, can be pressed only
once something is ticked; and whether the page size beneath the pager sends
the size chosen and the page being looked at, redraws the section in place,
keeps a size chosen while the Inbox's refresh is on its way, and stays in the
page, focused, through that refresh and its own redraw (#1201). And whether
paging, inside the group's form, leaves the console quiet.

The server pages tag updates one at a time (`inbox_update_pages_app`), so the
Enrichment group's updates fill a page each.

Opt-in: requires playwright and RUN_E2E=1. Run via `make e2e`."""

from __future__ import annotations

import os
import re
from typing import Any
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


def _paged_inbox(browser_factory, base: str, engine: str):
    """The Inbox, its Enrichment updates listed a page at a time."""
    page = browser_factory(engine).new_page(viewport={"width": 1280, "height": 900})
    page.goto(f"{base}/settings")
    page.locator(
        '.update-routing__row[data-level="settings"] label:has(.update-routing__review)'
    ).click()
    with page.expect_response(lambda r: r.url.endswith("/settings") and r.request.method == "POST"):
        page.get_by_role("button", name="Save settings", exact=True).click()
    for album in ALBUMS:
        page.request.get(f"{base}/library/{album}/compare", headers={"HX-Request": "true"})
    return page


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
@pytest.mark.parametrize("refresh_first", [True, False], ids=["refresh-first", "next-first"])
def test_next_survives_background_refreshes(
    browser_factory,
    htmx_ready,
    htmx_complete,
    update_pages_server: str,
    engine: str,
    refresh_first: bool,
) -> None:
    """A burst of refreshes must leave Next in the queue, then read the page
    it drew (#1266). Exercise a click both waiting behind a refresh and
    already on its way when the burst arrives."""
    page = _paged_inbox(browser_factory, update_pages_server, engine)
    # Supply the refreshes ourselves, independently of the demo's startup work.
    page.route("**/status", lambda route: route.fulfill(status=204))
    page.goto(f"{update_pages_server}/?tab=inbox")
    group = page.locator("#update-group-enrichment")
    shown = group.locator("summary .inbox-pager__range")
    pw.expect(shown).to_have_text(re.compile(r"^1–1 of \d+$"))
    next_page = htmx_ready(group.get_by_role("button", name="Next page"))
    pw.expect(next_page).to_be_enabled()

    held: list[Any] = []
    page.route(lambda url: urlsplit(url).path == "/tasks", held.append, times=1)
    refresh = "htmx.trigger(document.body, 'inbox-changed')"
    with page.expect_request(fetching()):
        if refresh_first:
            page.evaluate(refresh)
        else:
            next_page.click()

    # Observe the next *full* refresh through its swap. Seeing the new range
    # immediately after the section swap alone would miss a stale redraw.
    refreshes: list[str] = []

    def record(request) -> None:
        if request.headers.get("hx-target") == "task-list":
            refreshes.append(request.url)

    page.on("request", record)
    with htmx_complete(page, "task-list"):
        if refresh_first:
            next_page.click()
        page.evaluate(refresh)
        page.evaluate(refresh)
        held[0].continue_()
    assert len(refreshes) == 1
    assert parse_qs(urlsplit(refreshes[0]).query).get("first.tags-enrichment") == ["2"]
    pw.expect(shown).to_have_text(re.compile(r"^2–2 of \d+$"))
    page.context.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_a_page_size_redraws_the_section_in_place(
    browser_factory, htmx_ready, update_pages_server: str, engine: str
) -> None:
    """The size is chosen on a select the section's swap leaves as it is, and
    the section is swapped for its new page as Previous and Next swap it: once,
    its heading first. Not drawn inside the section it replaces, under the
    browser's own "Details" heading, until a refresh puts it right."""
    page = _paged_inbox(browser_factory, update_pages_server, engine)
    page.goto(f"{update_pages_server}/?tab=inbox")
    group = page.locator("#update-group-enrichment")
    cards = group.locator(".update-card")
    shown = group.locator("summary .inbox-pager__range")
    pw.expect(shown).to_have_text(re.compile(r"^1–1 of \d+$"))
    total = int(shown.inner_text().rsplit(" ", 1)[1])
    assert 2 <= total <= 3, total
    sections = page.locator('[id="group-TAG-UPDATES-ENRICHMENT"]')
    pw.expect(sections).to_have_count(1)

    with page.expect_request(fetching(**{"show.tags-enrichment": "3"})):
        htmx_ready(group.get_by_label("Show", exact=True)).select_option("3")
    # The cards of the bigger page are the swap's own, so it has landed.
    pw.expect(cards).to_have_count(total)
    assert sections.count() == 1, "the new section was drawn inside the old one"
    assert sections.evaluate("d => d.firstElementChild.tagName") == "SUMMARY"
    page.context.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_a_page_size_chosen_during_a_refresh_is_the_one_sent(
    browser_factory, htmx_ready, update_pages_server: str, engine: str
) -> None:
    """A size chosen while the Inbox's own refresh is on its way waits for it,
    and is read when it goes. That refresh draws the select at the size it
    was sent, so every morph leaves the select as it is: otherwise its answer
    would put the old size back before the new one was read. Whether or not
    the select still has the focus by then: a tap elsewhere takes it."""
    page = _paged_inbox(browser_factory, update_pages_server, engine)
    page.goto(f"{update_pages_server}/?tab=inbox")
    group = page.locator("#update-group-enrichment")
    cards = group.locator(".update-card")
    size = group.get_by_label("Show", exact=True)
    shown = group.locator("summary .inbox-pager__range")
    pw.expect(shown).to_have_text(re.compile(r"^1–1 of \d+$"))
    total = int(shown.inner_text().rsplit(" ", 1)[1])

    # The Inbox's refresh is the request for the task list; the size's is
    # for the section.
    def refresh(request) -> bool:
        return fetching()(request) and request.headers.get("hx-target") == "task-list"

    held: list[Any] = []

    def hold_the_first_refresh(route) -> None:
        if held or not refresh(route.request):
            route.continue_()
        else:
            held.append(route)

    page.route(lambda url: urlsplit(url).path == "/tasks", hold_the_first_refresh)
    with page.expect_request(refresh):
        page.evaluate("htmx.trigger(document.body, 'inbox-changed')")
    htmx_ready(size).select_option("3")
    size.blur()
    assert len(held) == 1, "the refresh is still on its way"

    with page.expect_request(fetching(**{"show.tags-enrichment": "3"})):
        held[0].continue_()
    pw.expect(cards).to_have_count(total)
    pw.expect(size).to_have_value("3")
    page.context.close()


# Records what happens to the size's select from here on: taken out of the
# page, by itself or with something around it, or the focus taken off it. The
# label finds whichever select is in the page now, which is a different one if
# it was replaced.
WATCH_THE_SIZE = """select => {
    window.sizeShown = select;
    window.sizeHappened = [];
    new MutationObserver(records => {
        for (const record of records) {
            for (const node of record.removedNodes) {
                if (node === select || node.contains(select)) window.sizeHappened.push('removed');
            }
        }
    }).observe(document, {childList: true, subtree: true});
    select.addEventListener('blur', () => window.sizeHappened.push('blurred'));
}"""


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_the_page_size_stays_put_while_it_is_used(
    browser_factory, htmx_ready, update_pages_server: str, engine: str
) -> None:
    """iPadOS draws a select's choices in a picker anchored to the select. One
    taken out of the page while it is open or closing, even to be put straight
    back, can leave the picker on the screen with nothing to close it. So
    neither the Inbox's refresh nor the size's own redraw moves the select: it
    is the same one, in the page throughout, and keeps the focus."""
    page = _paged_inbox(browser_factory, update_pages_server, engine)
    page.goto(f"{update_pages_server}/?tab=inbox")
    group = page.locator("#update-group-enrichment")
    cards = group.locator(".update-card")
    size = group.get_by_label("Show", exact=True)
    shown = group.locator("summary .inbox-pager__range")
    pw.expect(shown).to_have_text(re.compile(r"^1–1 of \d+$"))
    total = int(shown.inner_text().rsplit(" ", 1)[1])

    # Focused, as a select is while its picker is open.
    htmx_ready(size).focus()
    size.evaluate(WATCH_THE_SIZE)

    def happened() -> dict[str, Any]:
        return size.evaluate("""select => ({
            events: window.sizeHappened.splice(0),
            same: select === window.sizeShown,
            focused: document.activeElement === select,
        })""")

    untouched = {"events": [], "same": True, "focused": True}
    page.evaluate(REFRESH)
    after_refresh = happened()
    with page.expect_request(fetching(**{"show.tags-enrichment": "3"})):
        size.select_option("3")
    # The cards of the bigger page are the size's own redraw's.
    pw.expect(cards).to_have_count(total)
    assert {"refresh": after_refresh, "size": happened()} == {
        "refresh": untouched,
        "size": untouched,
    }
    page.context.close()


def test_paging_leaves_the_console_quiet(
    browser_factory, htmx_ready, update_pages_server: str
) -> None:
    """Previous, Next and the page size are inside the group's form, which
    disables its Apply while a selection is sent. Paging sends no selection,
    and htmx reports every request whose requester has no Apply inside it as
    an error."""
    page = _paged_inbox(browser_factory, update_pages_server, "chromium")
    errors: list[str] = []

    def collect(message) -> None:
        if message.type == "error":
            errors.append(message.text)

    page.on("console", collect)
    page.goto(f"{update_pages_server}/?tab=inbox")
    group = page.locator("#update-group-enrichment")
    shown = group.locator("summary .inbox-pager__range")
    pw.expect(shown).to_have_text(re.compile(r"^1–1 of \d+$"))
    total = int(shown.inner_text().rsplit(" ", 1)[1])

    with page.expect_request(fetching(**{"first.tags-enrichment": "2"})):
        htmx_ready(group.get_by_role("button", name="Next page")).click()
    pw.expect(shown).to_have_text(re.compile(r"^2–2 of \d+$"))
    with page.expect_request(fetching(**{"show.tags-enrichment": "3"})):
        htmx_ready(group.get_by_label("Show", exact=True)).select_option("3")
    pw.expect(group.locator(".update-card")).to_have_count(total)
    assert errors == []
    page.context.close()
