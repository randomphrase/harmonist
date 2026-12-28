"""Core browser interactions work without access to a third-party CDN."""

import os
from urllib.parse import parse_qs, urlsplit

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("RUN_E2E") != "1", reason="e2e disabled")
pw = pytest.importorskip("playwright.sync_api")


def test_blocked_htmx_reloads_the_same_album_even_if_reporting_fails(browser_factory, demo_server):
    """A lost script and a lost diagnostic must not strand the comparison (#1384)."""
    page = browser_factory("webkit").new_page()
    # WebKit can retry a failed speculative load within the same navigation.
    visits = []
    page.on("request", lambda r: visits.append(r.url) if r.is_navigation_request() else None)
    page.route(
        "**/vendor/htmx.min.js*",
        lambda route: route.abort() if len(visits) == 1 else route.continue_(),
    )
    page.route("**/diagnostics/htmx", lambda route: route.abort())
    url = f"{demo_server}/album/demo-rel-dingoes?from_filter=update-available#album-tracks"
    with page.expect_request("**/diagnostics/htmx", timeout=5000) as report:
        page.goto(url, wait_until="commit")
    assert parse_qs(report.value.post_data) == {"reason": ["script"], "action": ["reload"]}
    pw.expect(page.locator("#album-tags .tag-fields")).to_be_visible()
    pw.expect(page).to_have_url(url)
    pw.expect(page.get_by_role("alert").filter(has_text="Page controls failed")).to_be_hidden()
    page.context.close()


@pytest.mark.parametrize(
    "start",
    [
        "initializeHtmx()",
        """window.htmx = {defineExtension() {}};
           document.addEventListener('DOMContentLoaded', initializeHtmx)""",
    ],
    ids=["script-evaluation", "dom-ready"],
)
def test_htmx_reports_the_original_exception_before_reloading(browser_factory, demo_server, start):
    page = browser_factory("webkit").new_page()
    script = "function initializeHtmx() { throw new TypeError('startup failed'); }\n" + start
    page.route(
        "**/vendor/htmx.min.js*",
        lambda route: route.fulfill(content_type="application/javascript", body=script),
        times=1,
    )
    with page.expect_request("**/diagnostics/htmx", timeout=5000) as report:
        page.goto(demo_server + "/album/demo-rel-dingoes", wait_until="commit")
    fields = parse_qs(report.value.post_data)
    assert "startup failed" in fields["message"][0]
    assert "initializeHtmx" in fields["stack"][0]
    assert "htmx.min.js" in fields["stack"][0]
    assert demo_server not in fields["stack"][0]
    pw.expect(page.locator("#album-tags .tag-fields")).to_be_visible()
    page.context.close()


def test_inbox_reports_persistent_htmx_failure_and_stops_after_one_reload(
    browser_factory, demo_server
):
    page = browser_factory("webkit").new_page()
    visits = []
    page.on("request", lambda r: visits.append(r.url) if r.is_navigation_request() else None)
    page.route(
        "**/vendor/htmx.min.js*",
        lambda route: route.fulfill(
            content_type="application/javascript", body="window.htmx = {defineExtension() {}}"
        ),
        times=2,
    )
    with page.expect_response(
        lambda r: r.url.endswith("/diagnostics/htmx") and "action=error" in r.request.post_data,
        timeout=10000,
    ) as report:
        page.goto(demo_server, wait_until="commit")
    assert report.value.status == 204
    assert parse_qs(report.value.request.post_data) == {"reason": ["startup"], "action": ["error"]}
    alert = page.get_by_role("alert").filter(has_text="Page controls failed to load")
    pw.expect(alert).to_be_visible()
    pw.expect(alert.get_by_role("button")).to_have_count(0)
    assert visits == [demo_server + "/"] * 2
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
