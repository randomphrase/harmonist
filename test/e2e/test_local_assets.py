"""Core browser interactions work without access to a third-party CDN."""

import os
from urllib.parse import urlsplit

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("RUN_E2E") != "1", reason="e2e disabled")
pw = pytest.importorskip("playwright.sync_api")


def test_blocked_htmx_offers_a_working_reload(browser_factory, demo_server):
    """The album's comparison needs HTMX. Its way out must work without it (#1384)."""
    page = browser_factory("webkit").new_page()
    page.route("**/vendor/htmx.min.js*", lambda route: route.abort(), times=1)
    url = f"{demo_server}/album/demo-rel-dingoes?from_filter=update-available"
    page.goto(url)
    assert page.evaluate("typeof window.htmx") == "undefined"
    alert = page.get_by_role("alert").filter(has_text="Page controls failed to load")
    pw.expect(alert).to_be_visible()

    with page.expect_navigation(url=url):
        alert.get_by_role("button", name="Reload").click()
    pw.expect(page.locator("#album-tags .tag-fields")).to_be_visible()
    pw.expect(alert).to_be_hidden()
    page.context.close()


def test_inbox_reports_htmx_that_loaded_but_never_started(browser_factory, demo_server):
    page = browser_factory("webkit").new_page()
    page.route(
        "**/vendor/htmx.min.js*",
        lambda route: route.fulfill(
            content_type="application/javascript", body="window.htmx = {defineExtension() {}}"
        ),
    )
    page.goto(demo_server)
    pw.expect(page.get_by_role("alert").get_by_role("button", name="Reload")).to_be_visible()
    page.context.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_navigation_and_morphing_work_without_external_requests(
    browser_factory, demo_server, engine
):
    browser = browser_factory(engine)
    page = browser.new_page()
    origin = urlsplit(demo_server).netloc
    page.route(
        "**/*",
        lambda route: (
            route.continue_() if urlsplit(route.request.url).netloc == origin else route.abort()
        ),
    )
    page.goto(demo_server)
    page.evaluate("window.originalDocument = document")
    with page.expect_response(lambda r: "/activity" in r.url and r.request.method == "GET"):
        page.click('[data-tab="activity"]')
    row = page.locator("#activity-feed li").first
    pw.expect(row).to_be_visible()
    page.wait_for_function(
        "() => !document.querySelector('#activity-feed.htmx-settling, #activity-feed .htmx-added')"
    )
    assert page.evaluate("document === window.originalDocument")
    row.evaluate("el => { window.originalRow = el; }")
    page.evaluate("""() => {
            window.feedSettled = false;
            document.body.addEventListener('htmx:afterSettle', function settled(event) {
                if (event.target.id !== 'activity-feed') return;
                window.feedSettled = true;
                document.body.removeEventListener('htmx:afterSettle', settled);
            });
            // An unchanged feed normally returns 204; request a full response
            // so the identity assertion exercises the morph extension.
            document.getElementById('feed-version').dataset.version = '';
            htmx.trigger(document.body, 'refresh-feed');
        }""")
    page.wait_for_function("window.feedSettled")
    assert row.evaluate("el => el === window.originalRow")
    page.context.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_web_fonts_load_without_external_requests(browser_factory, demo_server, engine):
    """Each font stack's first choice is one Harmonist serves itself (#1029)."""
    page = browser_factory(engine).new_page()
    page.goto(demo_server)
    loaded = page.evaluate("""async () => {
        const root = getComputedStyle(document.documentElement);
        const out = {};
        for (const stack of ['--font-sans', '--font-mono']) {
            const first = root.getPropertyValue(stack).split(',')[0].trim();
            const faces = await document.fonts.load(`16px ${first}`);
            out[stack] = [first, faces.filter(f => f.status === 'loaded').length];
        }
        return out;
    }""")
    for stack, (family, faces) in loaded.items():
        assert faces, f"{stack} starts with {family}, and no face of it loaded"
    page.context.close()
