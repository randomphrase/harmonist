"""Tag and artwork writes share the title overlay, action lock and live status."""

import os

import pytest
from test.e2e.conftest import wait_written

pytestmark = pytest.mark.skipif(os.environ.get("RUN_E2E") != "1", reason="e2e disabled")
pw = pytest.importorskip("playwright.sync_api")


def test_busy_album_keeps_the_artwork_choice_for_retry(
    browser_factory, write_progress_server, htmx_ready, htmx_complete
):
    base, aid = write_progress_server, "demo-rel-otis-day"
    page = browser_factory("webkit").new_page()
    page.goto(f"{base}/album/{aid}")
    with htmx_complete(page, "album-artwork"):
        htmx_ready(page.locator("#album-artwork button.art-pick__use:visible")).click()
    choice = page.locator('#album-artwork .art-apply input[name="use"]')
    selected = choice.input_value()
    assert selected
    apply = page.get_by_role("button", name="Apply this album's artwork")

    # A tag write from elsewhere owns the folders but leaves this choice valid.
    headers = {"HX-Request": "true"}
    assert page.request.post(f"{base}/test/write/arm/tags", headers=headers).ok
    try:
        other = page.request.post(
            f"{base}/retag/{aid}", headers=headers, form={"include_artwork": "false"}
        )
        assert "album-write-accepted" in other.headers["hx-trigger"]
        with htmx_complete(page, "album-artwork", "htmx:afterRequest"):
            apply.click()
        # The status bar can be showing the other write's progress.
        pw.expect(page.locator("#album-artwork")).to_contain_text("already being written")
        pw.expect(choice).to_have_value(selected)
        pw.expect(apply).to_be_enabled()
    finally:
        assert page.request.post(f"{base}/test/write/arm/off", headers=headers).ok
        assert page.request.post(f"{base}/test/write/continue", headers=headers).ok

    # Releasing the paused track still leaves the tag write owning the album.
    wait_written(page, aid)
    with page.expect_navigation():
        apply.click()
    pw.expect(page.locator(".album-history")).to_contain_text("Updated artwork on 2 files")


@pytest.mark.parametrize("kind", ["tags", "artwork"])
def test_album_write_reports_tracks_and_locks_actions(browser_factory, write_progress_server, kind):
    base = write_progress_server
    aid = "demo-rel-otis-day"
    browser = browser_factory("chromium")
    page = browser.new_page()
    page.goto(f"{base}/album/{aid}")
    page.wait_for_selector("#album-artwork .art-row")
    page.wait_for_function("() => !document.querySelector('.htmx-request, .htmx-settling')")
    if kind == "artwork":
        page.locator("#album-artwork button.art-pick__use:visible").click()
        page.wait_for_function("() => !document.querySelector('.htmx-request, .htmx-settling')")
        button = page.get_by_role("button", name="Apply this album's artwork")
    else:
        button = page.locator(".album-tag-apply button")
    assert page.request.post(f"{base}/test/write/arm/{kind}", headers={"HX-Request": "true"}).ok
    with page.expect_response(
        lambda response: (
            response.request.method == "POST"
            and ("/retag/" in response.url or response.url.endswith("/artwork/update"))
        )
    ) as accepted:
        button.click()
    assert "album-write-accepted" in accepted.value.headers.get("hx-trigger", "")
    bar = page.locator("#harmonist-status")
    label = "Applying artwork" if kind == "artwork" else "Tagging"
    pw.expect(bar).to_contain_text(label)
    pw.expect(bar).to_contain_text("0/2")
    pw.expect(bar).to_contain_text("01 Shout.m4a")
    pw.expect(page.locator(f"#tagging-{aid}")).to_be_visible()
    pw.expect(page.locator("button:visible:enabled")).to_have_count(0)
    assert page.request.post(f"{base}/test/write/continue", headers={"HX-Request": "true"}).ok
    pw.expect(bar).to_contain_text("1/2")
    pw.expect(bar).to_contain_text("02 Shama Lama Ding Dong.m4a")
    pw.expect(page.locator("button:visible:enabled")).to_have_count(0)
    with page.expect_navigation():
        assert page.request.post(f"{base}/test/write/continue", headers={"HX-Request": "true"}).ok
    pw.expect(page.locator(f"#tagging-{aid}")).to_be_hidden()
    pw.expect(page.get_by_role("button", name="Forget", exact=True)).to_be_enabled()
    pw.expect(page.locator(".album-history")).to_contain_text(
        "Updated artwork on 2 files" if kind == "artwork" else "Re-tagged"
    )
    page.context.close()


@pytest.mark.parametrize("kind", ["undo-tags", "undo-artwork"])
def test_undo_returns_before_writing_and_refreshes_history(
    browser_factory, write_progress_server, htmx_ready, kind
):
    base, aid = write_progress_server, "demo-rel-otis-day"
    page = browser_factory("chromium").new_page()
    assert page.request.post(f"{base}/retag/{aid}", headers={"HX-Request": "true"}).ok
    page.goto(base)
    page.wait_for_function(
        "async id => !(await (await fetch('/album/' + id + '/revision')).json()).writing",
        arg=aid,
    )
    page.goto(f"{base}/album/{aid}")
    if kind == "undo-artwork":
        page.get_by_text("Show details", exact=True).click()
    undo = page.get_by_role(
        "button",
        name="Undo this tagging's tag changes"
        if kind == "undo-tags"
        else "Undo this artwork change",
        exact=True,
    ).first
    htmx_ready(undo)
    page.on("dialog", lambda dialog: dialog.accept())
    assert page.request.post(f"{base}/test/write/arm/{kind}", headers={"HX-Request": "true"}).ok
    with page.expect_response(
        lambda r: "/restore/" in r.url and r.request.method == "POST"
    ) as accepted:
        undo.click()
    assert "album-write-accepted" in accepted.value.headers.get("hx-trigger", "")
    pw.expect(page.locator(f"#tagging-{aid}")).to_contain_text("Undoing")
    pw.expect(page.locator("button:visible:enabled")).to_have_count(0)
    # Disarm the barrier before releasing the first file; the remaining files
    # still run through the real Undo and its history/sidecar completion.
    assert page.request.post(f"{base}/test/write/arm/off", headers={"HX-Request": "true"}).ok
    with page.expect_navigation():
        assert page.request.post(f"{base}/test/write/continue", headers={"HX-Request": "true"}).ok
    pw.expect(page.locator("[id^=tagging-]")).to_be_hidden()
    pw.expect(page.locator(".album-history")).to_contain_text(
        "Tags put back" if kind == "undo-tags" else "Artwork restored"
    )
    page.context.close()
