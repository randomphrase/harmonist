"""The Inbox's sections, in a browser (#1221).

The rung pytest can't reach: whether a section's new page swaps in that
section alone, leaving every other section as it is on screen, folded or on
a page of its own; and whether a decision on a potential download, whose
answer redraws that section, sends back the page it is on.

The server pages two at a time (`inbox_pages_app`), so once a sync has run the
demo's three potential downloads, three Needs MBID albums and six artists
without an NFO each fill more than one page.

Opt-in: requires playwright and RUN_E2E=1. Run via `make e2e`."""

from __future__ import annotations

import os
from urllib.parse import parse_qs, urlsplit

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_E2E") != "1", reason="e2e disabled (set RUN_E2E=1)"
)
pw = pytest.importorskip("playwright.sync_api")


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


# Notes what each swap replaced, by the request it answered.
RECORD = """() => {
    window.harmonistSwaps = [];
    document.body.addEventListener('htmx:afterSwap', e =>
        window.harmonistSwaps.push([e.detail.target.id, e.detail.xhr.responseURL]));
}"""


def swapped_by(page, param: str) -> str:
    """What the first swap answering a request that sent `param` replaced:
    the request that asked for it, since only once its answer is in does
    the Inbox's own refresh send it too."""
    swaps = page.evaluate("() => window.harmonistSwaps")
    return next(target for target, url in swaps if param in urlsplit(url).query.split("&"))


def test_a_section_pages_on_its_own(browser_factory, nfo_inbox_server: str) -> None:
    base = nfo_inbox_server
    page = browser_factory("chromium").new_page(viewport={"width": 1280, "height": 900})
    page.goto(f"{base}/")
    pending = page.locator("#group-PENDING")
    mbid = page.locator("#group-NEEDS_MBID")
    artists = page.locator("#group-ARTISTS")
    nfos = page.locator("#group-ARTIST-NFOS")

    def shown(section):
        return section.locator("summary .inbox-pager__range")

    # The sync brings the potential downloads, and the Library albums that
    # give artists folders of their own.
    page.get_by_role("button", name="Sync Bandcamp").click()
    pw.expect(shown(nfos)).to_have_text("1–2 of 6", timeout=20_000)
    pw.expect(shown(pending)).to_have_text("1–2 of 3")
    pw.expect(shown(mbid)).to_have_text("1–2 of 3")
    page.evaluate(RECORD)

    # Needs MBID on its second page, and Artists not identified folded.
    with page.expect_request(fetching(**{"first.needs-mbid": "3"})):
        mbid.locator("summary").get_by_role("button", name="Next page").click()
    pw.expect(shown(mbid)).to_have_text("3–3 of 3")
    assert swapped_by(page, "first.needs-mbid=3") == "group-NEEDS_MBID"
    artists.get_by_role("heading", name="Artists not identified").click()
    assert artists.evaluate("details => details.open") is False

    # Another section's next page is that section's alone: the others stay
    # as they are, whatever they are, rather than being drawn again.
    with page.expect_request(fetching(**{"first.nfo": "3", "first.needs-mbid": "3"})):
        nfos.locator("summary").get_by_role("button", name="Next page").click()
    pw.expect(shown(nfos)).to_have_text("3–4 of 6")
    assert swapped_by(page, "first.nfo=3") == "group-ARTIST-NFOS"
    pw.expect(shown(mbid)).to_have_text("3–3 of 3")
    assert artists.evaluate("details => details.open") is False

    # A section folded while its new page is on its way stays folded, though
    # the server draws it open: the page is held until the fold is made.
    def asked(url: str) -> bool:
        return "first.nfo=5" in urlsplit(url).query.split("&")

    held = []

    def hold(route):
        held.append(route)
        page.evaluate("window.nfoPageHeld = true")

    page.route(asked, hold, times=1)
    nfos.locator("summary").get_by_role("button", name="Next page").click()
    page.wait_for_function("window.nfoPageHeld === true", timeout=5000)
    nfos.locator("summary h2").click()
    assert nfos.evaluate("details => details.open") is False
    held.pop().continue_()
    pw.expect(shown(nfos)).to_have_text("5–6 of 6")
    assert nfos.evaluate("details => details.open") is False
    # Folded, its heading has no pager, which comes back with the fold on the
    # page it was on.
    pw.expect(nfos.locator("summary .inbox-pager")).to_be_hidden()
    nfos.locator("summary h2").click()
    pw.expect(shown(nfos)).to_be_visible()
    pw.expect(shown(nfos)).to_have_text("5–6 of 6")

    # A decision on a potential download sends back the page its section is
    # on, as the refresh does, and its answer redraws that section alone.
    with page.expect_request(fetching(**{"first.pending": "3"})):
        pending.locator("summary").get_by_role("button", name="Next page").click()
    pw.expect(shown(pending)).to_have_text("3–3 of 3")
    card = pending.locator('div[id^="pending-"]')
    pw.expect(card).to_have_count(1)
    with page.expect_request(
        lambda r: r.method == "POST" and urlsplit(r.url).path.endswith("/skip")
    ) as decision:
        card.get_by_role("button", name="Don't download").click()
    sent = parse_qs(decision.value.post_data or "")
    assert sent["first.pending"] == ["3"] and sent["first.nfo"] == ["5"]
    # Two are left, which fit on the first page.
    pw.expect(card).to_have_count(2)
    pw.expect(shown(pending)).to_have_count(0)
    pw.expect(shown(mbid)).to_have_text("3–3 of 3")
    pw.expect(shown(nfos)).to_have_text("5–6 of 6")
    assert artists.evaluate("details => details.open") is False
    page.context.close()
