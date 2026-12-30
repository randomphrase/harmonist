"""Creating artists' NFOs from the Inbox, in a browser (#1186).

The rung pytest can't reach: whether the pager's buttons send the page they
name, and the Inbox's own refresh sends it back rather than returning to the
first; whether the pager, on the heading that folds the group, pages without
folding it; whether a folded group stays folded through that refresh; whether
the selection counts artists and lets Create be pressed, and Create sends the
ticked cards; and whether the artist page's box leaves an artist and takes it
back.

The server pages two at a time (`inbox_pages_app`), so the demo's six artists
fill three pages."""

from __future__ import annotations

import os
from urllib.parse import parse_qs, urlsplit

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_E2E") != "1", reason="e2e disabled (set RUN_E2E=1)"
)
pw = pytest.importorskip("playwright.sync_api")


def posting(path: str):
    return lambda r: r.method == "POST" and urlsplit(r.url).path == path


def posted(path: str):
    return lambda r: posting(path)(r.request)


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


# The pager may already show the expected value. Wait for the full Inbox swap.
REFRESH = "htmx.trigger(document.body, 'inbox-changed')"


# Folds the group, then runs a redraw's swap as the task after the click would:
# after its microtasks, before the `toggle` event the browser queues for the
# fold. What a response landing at that moment does, without waiting for one.
FOLD_AS_A_SWAP_LANDS = """async () => {
    const group = document.getElementById('group-ARTIST-NFOS');
    group.querySelector('summary').click();
    await Promise.resolve();
    const list = document.getElementById('task-list');
    list.dispatchEvent(new CustomEvent('htmx:afterSwap', {bubbles: true, detail: {target: list}}));
    return group.open;
}"""


# Notes the cards on screen at the swap that first draws `text` in the
# pager, before any card leaving the page before has finished folding away:
# read later, a fold that showed both pages at once would have ended. A new
# page swaps in the section alone (#1221), the refresh the whole Inbox.
WATCH = """text => {
    document.body.addEventListener('htmx:afterSwap', function swapped(e) {
        const range = document.querySelector('#group-ARTIST-NFOS .inbox-pager__range');
        if (!e.detail.target.closest('#task-list') || range?.textContent.trim() !== text) return;
        document.body.removeEventListener('htmx:afterSwap', swapped);
        const cards = document.querySelectorAll('#artist-nfo-group .nfo-card');
        window.harmonistCardsAt = [...cards].map(c => c.id);
    });
}"""


def test_pages_create_and_leave_it(browser_factory, htmx_complete, nfo_inbox_server: str) -> None:
    base = nfo_inbox_server
    page = browser_factory("chromium").new_page(viewport={"width": 1280, "height": 900})
    page.goto(f"{base}/")
    group = page.locator("#artist-nfo-group")
    fold = group.locator("#group-ARTIST-NFOS")
    summary = fold.locator("summary")
    title = summary.get_by_role("heading", name="Artists without an NFO")
    shown = summary.locator(".inbox-pager__range")
    cards = group.locator(".nfo-card")
    apply = group.locator(".update-group__apply")
    every = group.get_by_label("All shown")
    # The demo's albums reach the Library once the sync links them, and only
    # a Library album gives an artist a folder.
    page.get_by_role("button", name="Sync Bandcamp").click()
    pw.expect(shown).to_have_text("1–2 of 6", timeout=20_000)
    pw.expect(cards).to_have_count(2)
    first = cards.evaluate_all("cards => cards.map(card => card.id)")

    # Next, on the heading, sends the page after without folding the group,
    # and draws it in place of the first, which doesn't fold away as if its
    # cards had been applied.
    page.evaluate(WATCH, "3–4 of 6")
    with page.expect_request(fetching(**{"first.nfo": "3"})):
        summary.get_by_role("button", name="Next page").click()
    second = page.wait_for_function("() => window.harmonistCardsAt", timeout=10_000).json_value()
    assert len(second) == 2 and not set(second) & set(first)
    assert fold.evaluate("details => details.open") is True
    # Nor does a click on the pager's words, beside the steps.
    shown.click()
    assert fold.evaluate("details => details.open") is True

    # The Inbox's own refresh sends the page back, and stays on it: without
    # it, the refresh would draw the first page.
    with htmx_complete(page, "task-list"):
        page.evaluate(REFRESH)
    assert cards.evaluate_all("cards => cards.map(card => card.id)") == second

    # Folded, it stays folded through a refresh, though the server draws it open:
    # even one whose swap lands before the browser announces the fold.
    assert page.evaluate(FOLD_AS_A_SWAP_LANDS) is False
    with htmx_complete(page, "task-list"):
        page.evaluate(REFRESH)
    assert fold.evaluate("details => details.open") is False
    title.click()
    pw.expect(fold).to_have_attribute("open", "")

    # Create is there with nothing ticked, but can't be pressed until
    # something is. Select-all ticks the cards shown, and Create counts artists.
    pw.expect(apply).to_be_visible()
    pw.expect(apply).to_be_disabled()
    pw.expect(apply).to_have_text("Create", ignore_case=True)
    every.check()
    pw.expect(apply).to_be_enabled()
    pw.expect(apply).to_have_text("Create 2 artists", ignore_case=True)
    every.uncheck()
    pw.expect(apply).to_be_disabled()

    # One ticked, by its line: Create sends that one, it leaves, and the next
    # moves up.
    ids = cards.evaluate_all("cards => cards.map(card => card.id)")
    created = group.locator(f"#{ids[0]}")
    created.locator(".nfo-card__count").click()
    pw.expect(created.locator(".update-pick")).to_be_checked()
    pw.expect(apply).to_have_text("Create 1 artist", ignore_case=True)
    with page.expect_request(posting("/artist-nfos/create")) as request:
        apply.click()
    picks = parse_qs(request.value.post_data or "")["artist"]
    assert [pick.split(":")[0] for pick in picks] == [ids[0].removeprefix("artist-nfo-")]
    pw.expect(created).to_have_count(0, timeout=20_000)
    pw.expect(shown).to_have_text("3–4 of 5")
    pw.expect(cards).to_have_count(2)

    # The artist page leaves an artist without one, and takes it back.
    page.goto(f"{base}/")
    pw.expect(shown).to_have_text("1–2 of 5")
    left = cards.evaluate_all("cards => cards.map(card => card.id)")[0]
    left_key = left.removeprefix("artist-nfo-")
    page.goto(f"{base}/artist/{left_key}")
    box = page.get_by_role("checkbox", name="Don't offer in the Inbox")
    pw.expect(box).not_to_be_checked()
    # On a phone, the box's words stay whole and inside the panel, which would
    # hide whatever ran past its edge (#1411).
    desktop = page.viewport_size
    page.set_viewport_size({"width": 390, "height": 800})
    words = page.locator("label", has=box).bounding_box()
    panel = page.locator("#artist-identity").bounding_box()
    assert words["x"] + words["width"] <= panel["x"] + panel["width"]
    assert words["height"] < 30
    page.set_viewport_size(desktop)
    with page.expect_response(posted(f"/artist/{left_key}/leave-nfo")) as answer:
        box.check()
    assert answer.value.ok
    page.goto(f"{base}/")
    pw.expect(shown).to_have_text("1–2 of 4")
    pw.expect(group.locator(f"#{left}")).to_have_count(0)
    page.goto(f"{base}/artist/{left_key}")
    with page.expect_response(posted(f"/artist/{left_key}/leave-nfo")) as answer:
        box.uncheck()
    assert answer.value.ok
    page.goto(f"{base}/")
    pw.expect(shown).to_have_text("1–2 of 5")
    pw.expect(group.locator(f"#{left}")).to_be_visible()
    page.context.close()
