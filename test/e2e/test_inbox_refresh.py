"""Browser test for the Inbox list following its own count (#273).

The tab badge comes from the status bar's poll, and the list from `/tasks`. A
tag update can reach the Inbox with neither a scan nor a reconcile — the startup
update check flagging albums one by one is the case that was seen — and then the
badge climbed while the list stayed as it was when the page loaded. Whether a
moved count makes the list ask again is a question about when a request fires,
which only a browser answers.

The count is pinned by rewriting the poll's response rather than by preparing an
album whose flag moves on cue: what is under test is the page's reaction to the
number, and a real flag would also move whenever the demo's own startup work
happened to land.

Opt-in: requires playwright (`pip install -e .[e2e]` + `playwright install
chromium`) and RUN_E2E=1. Run via `make e2e`.
"""

from __future__ import annotations

import os
from typing import Any
from urllib.parse import urlparse

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_E2E") != "1", reason="e2e disabled (set RUN_E2E=1)"
)
playwright_sync = pytest.importorskip("playwright.sync_api")


def _path_is(path: str) -> Any:
    return lambda r: urlparse(r if isinstance(r, str) else r.url).path == path


def test_the_inbox_list_reloads_when_its_count_moves(
    browser_factory, demo_server: str, htmx_complete
) -> None:
    """While the count holds, the idle Inbox asks for nothing; when it moves, the
    list asks `/tasks` again, once the badge shows the new number.

    A job that spaces out its redraws moves the count with each file it writes
    (#1389), so the list waits until it ends to catch up."""
    pinned: dict[str, Any] = {"inbox": 40, "jobs": []}
    # Once the demo is idle, its answer then is every later poll's: drawing the
    # Inbox starts a reconcile, whose scan would redraw it for its own reasons.
    idle: list[Any] = []
    latest: list[Any] = []

    def status(route: Any) -> None:
        response = idle[0] if idle else route.fetch()
        latest[:] = [response]
        data = response.json()
        data["counts"]["inbox"] = pinned["inbox"]
        data["progress"]["jobs"] = pinned["jobs"]
        route.fulfill(response=response, json=data)

    browser = browser_factory("chromium")
    page = browser.new_page()
    page.clock.install()
    page.route(_path_is("/status"), status)
    page.goto(demo_server)

    app_status = page.locator("#app-status")
    playwright_sync.expect(app_status).to_have_attribute("data-scan", "done")
    playwright_sync.expect(app_status).to_have_attribute("data-reconcile", "idle")
    playwright_sync.expect(page.locator("#task-list")).not_to_contain_text("Loading…")
    playwright_sync.expect(page.locator("#inbox-count")).to_have_text("40")
    page.wait_for_function(
        "() => !document.querySelector(':is(#app-status, #task-list):is(.htmx-request, .htmx-settling)')"
    )
    idle[:] = latest

    def poll() -> None:
        # Advance one tick, then let its response update the badge and trigger any redraw.
        with htmx_complete(page, "app-status"):
            page.clock.run_for(1500)

    tasks: list[str] = []
    page.on("request", lambda r: tasks.append(r.url) if _path_is("/tasks")(r) else None)
    for _ in range(3):
        poll()
    assert tasks == []

    with htmx_complete(page, "task-list"):
        pinned["inbox"] = 41
        poll()
    assert tasks
    playwright_sync.expect(page.locator("#inbox-count")).to_have_text("41")

    tasks.clear()
    pinned["jobs"] = [
        {"label": "Creating artist NFOs", "done": 1, "total": 9, "item": "Carol", "batching": True}
    ]
    poll()
    playwright_sync.expect(app_status).to_contain_text("Carol")
    for count in (40, 39):
        pinned["inbox"] = count
        poll()
        playwright_sync.expect(page.locator("#inbox-count")).to_have_text(str(count))
    poll()
    assert tasks == []
    with htmx_complete(page, "task-list"):
        pinned["jobs"] = []
        poll()
    assert tasks

    page.context.close()
