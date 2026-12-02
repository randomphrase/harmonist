"""Browser test for the background update check's status line on Settings (#623).

The line polls its own route from inside the preferences form, and whether the
timer fires, what it requests and what it swaps are questions only a browser
answers — the Python suite sees a correct-looking attribute either way. The
request set is asserted whole, so a poll that also submitted the surrounding form
would fail rather than render as a page that looks fine.

Opt-in: requires playwright (`pip install -e .[e2e]` + `playwright install
chromium`) and RUN_E2E=1. Run via `make e2e`.
"""

from __future__ import annotations

import os
from contextlib import contextmanager

import pytest
from test.e2e.conftest import _run_demo_server

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_E2E") != "1", reason="e2e disabled (set RUN_E2E=1)"
)
playwright_sync = pytest.importorskip("playwright.sync_api")


def test_turning_the_check_on_shows_its_status_and_keeps_it_current(
    browser_factory, demo_server: str
) -> None:
    """Choose a level and save: the status line appears, and each minute it asks
    its route again and replaces itself — one GET, and nothing else."""
    browser = browser_factory("chromium")
    page = browser.new_page()
    page.clock.install()
    page.goto(f"{demo_server}/settings")

    line = page.locator("#update-check-status")
    playwright_sync.expect(line).to_have_count(0)  # the demo ships the check off

    page.select_option('select[name="gardener_level"]', "review")
    page.locator('button[type="submit"]:has-text("Save settings")').click()
    page.wait_for_selector("text=Settings saved")
    playwright_sync.expect(line).to_contain_text("albums checked for tag updates in the last week")

    requests: list[tuple[str, str]] = []
    page.on("request", lambda r: requests.append((r.method, r.url)))
    line.evaluate("el => el.dataset.stale = 'true'")
    with page.expect_response(lambda r: r.url.endswith("/settings/update-check")):
        # Run the intervening timers: HTMX may still be settling the saved
        # form and has not installed this line's poll yet. fast_forward
        # fires that settle timer at the END of the jump, so the poll would
        # only be scheduled for another minute later.
        page.clock.run_for("01:05")
    playwright_sync.expect(line).not_to_have_attribute("data-stale", "true")
    playwright_sync.expect(line).to_contain_text("albums checked for tag updates in the last week")
    # Less the status bar's own poll, which runs on every page since #757 and
    # is not this line's; everything else is still asserted whole.
    mine = [r for r in requests if r != ("GET", f"{demo_server}/status")]
    assert mine == [("GET", f"{demo_server}/settings/update-check")]

    page.context.close()


def test_unavailable_status_keeps_polling_and_recovers(browser_factory, tmp_path) -> None:
    """The error fragment must keep its timer so recovery needs no page reload."""
    with _status_server(tmp_path) as server:
        browser = browser_factory("chromium")
        page = browser.new_page()
        page.clock.install()
        page.goto(f"{server}/settings")
        line = page.locator("#update-check-status")
        playwright_sync.expect(line).to_contain_text("albums checked")

        response = page.request.post(
            f"{server}/test/status-store?available=false", headers={"HX-Request": "true"}
        )
        assert response.ok
        with page.expect_response(lambda r: r.url.endswith("/settings/update-check")):
            page.clock.run_for("01:05")
        playwright_sync.expect(line).to_contain_text("status unavailable")

        response = page.request.post(
            f"{server}/test/status-store?available=true", headers={"HX-Request": "true"}
        )
        assert response.ok
        with page.expect_response(lambda r: r.url.endswith("/settings/update-check")):
            page.clock.run_for("01:05")
        playwright_sync.expect(line).to_contain_text("albums checked")
        page.context.close()


@contextmanager
def _status_server(tmp_path):
    yield from _run_demo_server(
        tmp_path,
        app_module="test.e2e.settings_status_app:app",
        config_toml='[gardener]\nlevel = "review"\n',
    )
