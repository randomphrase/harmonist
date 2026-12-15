"""Creating artists' NFOs from the Inbox, in a browser (#1186).

The rung pytest can't reach: whether Leave it, a button inside the Inbox's own
refresh container, sends its request at all; whether the selection counts
artists and Create sends the ticked cards; and whether the artist page's box
takes Leave it back."""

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


def test_leave_it_and_create_from_the_inbox(browser_factory, nfo_inbox_server: str) -> None:
    base = nfo_inbox_server
    page = browser_factory("chromium").new_page(viewport={"width": 1280, "height": 900})
    page.goto(f"{base}/")
    group = page.locator("#artist-nfo-group")
    cards = group.locator(".update-card")
    apply = group.locator(".update-group__apply")
    # The demo's albums reach the Library once the sync links them, and only
    # a Library album gives an artist a folder.
    page.get_by_role("button", name="Sync Bandcamp").click()
    pw.expect(cards.first).to_be_visible(timeout=20_000)
    ids = cards.evaluate_all("cards => cards.map(card => card.id)")
    assert len(ids) >= 3, ids
    left, created, kept = (group.locator(f"#{i}") for i in ids[:3])
    left_key = ids[0].removeprefix("artist-nfo-")

    # Leave it: the card goes, and the rest stay.
    with page.expect_response(posted(f"/artist/{left_key}/leave-nfo")) as answer:
        left.get_by_role("button", name="Leave it").click()
    assert answer.value.ok
    pw.expect(left).to_have_count(0)
    pw.expect(cards).to_have_count(len(ids) - 1)

    # One ticked: Create counts artists, and sends that one.
    pw.expect(apply).to_be_hidden()
    created.locator(".update-pick").check()
    pw.expect(apply).to_have_text("Create 1 artist", ignore_case=True)
    with page.expect_request(posting("/artist-nfos/create")) as request:
        apply.click()
    sent = parse_qs(request.value.post_data or "")
    assert [pick.split(":")[0] for pick in sent["artist"]] == [ids[1].removeprefix("artist-nfo-")]
    pw.expect(created).to_have_count(0, timeout=20_000)
    pw.expect(kept).to_be_visible()

    # The artist page takes Leave it back, and the Inbox lists them again.
    page.goto(f"{base}/artist/{left_key}")
    box = page.get_by_role("checkbox", name="Leave without an NFO")
    pw.expect(box).to_be_checked()
    with page.expect_response(posted(f"/artist/{left_key}/leave-nfo")) as answer:
        box.uncheck()
    assert answer.value.ok
    pw.expect(box).not_to_be_checked()
    page.goto(f"{base}/")
    pw.expect(group.locator(f"#{ids[0]}")).to_be_visible()
    page.context.close()
