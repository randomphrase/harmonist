"""System theme changes and contrast on the backgrounds users see."""

import os

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("RUN_E2E") != "1", reason="e2e disabled")
pw = pytest.importorskip("playwright.sync_api")


def _luminances(element, paint="color"):
    # Let the browser resolve colour spaces and composite the translucent
    # highlights. The two pixels are the background and fully covered text.
    pixels = element.evaluate(
        """(el, paint) => {
            const ctx = document.createElement("canvas").getContext("2d");
            ctx.fillStyle = getComputedStyle(el)[paint];
            ctx.fillRect(1, 0, 1, 1);
            for (let node = el; node; node = node.parentElement) {
                const style = getComputedStyle(node);
                ctx.globalCompositeOperation = "destination-over";
                ctx.fillStyle = style.backgroundColor;
                ctx.fillRect(0, 0, 2, 1);
                ctx.globalCompositeOperation = "destination-in";
                ctx.fillStyle = `rgba(0,0,0,${style.opacity})`;
                ctx.fillRect(0, 0, 2, 1);
            }
            return Array.from(ctx.getImageData(0, 0, 2, 1).data);
        }""",
        paint,
    )
    assert pixels[3] == pixels[7] == 255, "sample needs an opaque page background"

    def linear(channel):
        s = channel / 255
        return s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4

    def luminance(rgb):
        r, g, b = map(linear, rgb)
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    return luminance(pixels[:3]), luminance(pixels[4:7])


def _contrast(element, paint="color"):
    dark, light = sorted(_luminances(element, paint))
    return (light + 0.05) / (dark + 0.05)


@pytest.mark.parametrize(("engine", "width"), [("chromium", 1280), ("webkit", 390)])
def test_follows_system_theme_with_a_menu_open(
    browser_factory, library_filters_server, htmx_ready, engine, width
):
    # Use a settled library so a background reconciliation cannot replace
    # the open menu while the browser changes its colour preference.
    page = browser_factory(engine).new_page(
        color_scheme="dark", viewport={"width": width, "height": 850}
    )
    page.goto(f"{library_filters_server}/?tab=library")
    search = htmx_ready(page.locator("#library-search"))
    search.fill("unfinished")
    htmx_ready(page.locator("#library-origin-button")).click()
    menu = page.locator("#library-origin-menu")

    def check_scheme(scheme):
        # The native control, page and top-layer popover must agree. Good
        # contrast alone would also pass on a page stuck in the light theme.
        pw.expect(search).to_have_css("color-scheme", scheme)
        pw.expect(menu).to_be_visible()
        pw.expect(search).to_have_value("unfinished")
        for surface in (page.locator("body"), search, menu):
            background, text = _luminances(surface)
            if scheme == "dark":
                assert background < text, surface
            else:
                assert background > text, surface

    check_scheme("dark")
    page.emulate_media(color_scheme="light")
    check_scheme("light")
    page.emulate_media(color_scheme="dark")
    check_scheme("dark")
    page.context.close()


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_theme_contrast(browser_factory, demo_server, scheme):
    page = browser_factory("chromium").new_page(color_scheme=scheme)
    page.goto(f"{demo_server}/settings")
    page.add_style_tag(content="* { transition: none !important }")
    save = page.get_by_role("button", name="Save settings")
    ratios = {
        "Save settings": _contrast(save),
        "Identity": _contrast(page.locator(".sev--identity").first),
    }
    save.hover()
    ratios["Save settings on hover"] = _contrast(save)

    page.goto(f"{demo_server}/?tab=library")
    search = page.locator("#library-search")
    sync = page.locator("#sync-button")
    pw.expect(sync).to_be_enabled()
    ratios["Bandcamp"] = _contrast(sync)
    ratios["New badge"] = _contrast(page.get_by_text("New", exact=True).first)
    ratios["Filter"] = _contrast(page.locator("#library-origin-button"))
    search.focus()
    cues = {
        "Search border": _contrast(search, "borderTopColor"),
        "Search focus": _contrast(search, "outlineColor"),
    }

    # Hold HTMX's in-flight state without racing the local response.
    search.evaluate("el => el.form.classList.add('htmx-request')")
    ratios["Search during request"] = _contrast(search)

    page.goto(f"{demo_server}/?tab=inbox")
    progress = page.locator('[id^="lookup-progress-"]').first
    progress.evaluate("el => el.classList.add('htmx-request')")
    pw.expect(progress).to_be_visible()
    ratios["Lookup progress"] = _contrast(progress)

    page.goto(f"{demo_server}/album/demo-rel-rural-juror")
    changed = page.locator(".tag-fields__mb .diff-run").first
    pw.expect(changed).to_be_visible()
    ratios["MusicBrainz change"] = _contrast(changed)
    selected = page.locator("#album-tracks .track-display-choice input:checked + span").first
    pw.expect(selected).to_be_visible()
    cues["Selected track display"] = _contrast(selected, "borderTopColor")
    page.context.close()

    # WCAG 2.2 SC 1.4.3 (normal text) and 1.4.11 (non-text cues).
    for samples, minimum in ((ratios, 4.5), (cues, 3)):
        for name, ratio in samples.items():
            assert ratio >= minimum, f"{name} has {ratio:.2f}:1 contrast (needs {minimum}:1)"
