"""Exercise browser-generated HTTPS origins, HTMX and expiry with an offline connector."""

from __future__ import annotations

import os
import signal
import tomllib

import pytest
from fastapi.testclient import TestClient
from test.pam_signer import EMAIL, HOST, SUBJECT, Signer, serve_keys

from harmonist.config import AuthConfig, Config, PathsConfig, ServerConfig
from harmonist.web.main import create_app

pytestmark = pytest.mark.skipif(os.environ.get("RUN_E2E") != "1", reason="e2e disabled")
playwright_sync = pytest.importorskip("playwright.sync_api")


@pytest.mark.parametrize("fail", [False, True], ids=["saved", "write-failed"])
def test_setup_finishes_on_the_first_browser_visit(browser_factory, tmp_path, monkeypatch, fail):
    signer = Signer()
    serve_keys(monkeypatch, signer)
    stops: list[int] = []
    monkeypatch.setattr(signal, "raise_signal", stops.append)
    cfg = Config(
        paths=PathsConfig(music_dir=tmp_path / "music", config_dir=tmp_path / "cfg"),
        demo_mode=True,
        server=ServerConfig(allowed_hosts=[HOST]),
        auth=AuthConfig(mode="tailscale_pam_setup"),
    )
    origin = f"https://{HOST}"
    path = cfg.paths.config_dir / "harmonist.toml"
    page = browser_factory().new_page(viewport={"width": 375, "height": 700})
    with TestClient(create_app(cfg), base_url=origin, headers={"HX-Request": "true"}) as backend:
        backend.headers.pop("hx-request")
        if fail:
            # Simulate a mount that can't accept the file.
            path.mkdir(parents=True, exist_ok=True)

        def forward(route):
            req = route.request
            headers = dict(req.headers) | signer.sign(req.url, req.method)
            response = backend.request(req.method, req.url, headers=headers)
            route.fulfill(
                status=response.status_code, headers=dict(response.headers), body=response.content
            )

        page.route(f"{origin}/**", forward)
        page.goto(f"{origin}/")
        result = page.get_by_role("status")
        playwright_sync.expect(result).to_contain_text("could not" if fail else "saved")
        assert stops == [signal.SIGTERM]
        assert SUBJECT not in page.content() and EMAIL not in page.content()
        if fail:
            assert path.is_dir()
        else:
            assert tomllib.loads(path.read_text())["auth"]["pam_owner_subject"] == SUBJECT
        page.context.close()


@pytest.mark.parametrize("verify", [False, True], ids=["proxy-only", "verified"])
def test_pam_browser(browser_factory, tmp_path, monkeypatch, verify):
    signer = Signer()
    serve_keys(monkeypatch, signer)
    cfg = Config(
        paths=PathsConfig(music_dir=tmp_path / "music", config_dir=tmp_path / "cfg"),
        demo_mode=True,
        server=ServerConfig(allowed_hosts=[HOST]),
        auth=AuthConfig(mode="tailscale_pam", pam_owner_subject=SUBJECT)
        if verify
        else AuthConfig(),
    )
    cfg.paths.config_dir.mkdir()
    page = browser_factory().new_page()
    origin = f"https://{HOST}"
    active = True
    name: str | None = "Alice Example"
    with TestClient(create_app(cfg), base_url=origin, headers={"HX-Request": "true"}) as backend:
        # Intercept at the HTTPS origin. The connector only forwards signed
        # requests during the session. Never manufacture a browser's HX header.
        backend.headers.pop("hx-request")

        def forward(route):
            req = route.request
            if not active and not verify:
                route.fulfill(status=401, body="PAM session expired")
                return
            headers = dict(req.headers)
            # In verified mode also exercise the backend if an unsigned
            # request reaches it after the last signed one.
            if active:
                headers.update(signer.sign(req.url, req.method, **{"x-auth-name": name}))
            response = backend.request(
                req.method, req.url, headers=headers, content=req.post_data_buffer
            )
            route.fulfill(
                status=response.status_code, headers=dict(response.headers), body=response.content
            )

        page.route(f"{origin}/**", forward)
        page.goto(f"{origin}/about")
        owner = page.locator("footer #verified-owner")
        expect = playwright_sync.expect
        if verify:
            expect(owner).to_have_text(name)
            expect(owner).to_be_visible()
            expect(page.locator("header")).not_to_contain_text(name)
        else:
            expect(owner).to_have_count(0)

        page.get_by_role("banner").get_by_role("link", name="Settings", exact=True).click()
        server = page.get_by_role("region", name="Server", exact=True)
        account = server.get_by_label("Authentication", exact=True)
        expect(owner).to_have_count(0)
        expect(account.locator("input, select, button, textarea")).to_have_count(0)
        expect(account).to_contain_text(HOST)
        if verify:
            expect(account).to_contain_text("tailscale_pam")
            expect(account).to_contain_text("••••" + SUBJECT[-4:])
            expect(account).to_contain_text(name)
            assert SUBJECT not in page.content()
        else:
            expect(account).to_contain_text("none")
            expect(account).not_to_contain_text("PAM owner subject")
            expect(account).not_to_contain_text(name)
        cover = page.get_by_label("Create cover.jpg in album folders")
        cover.select_option("if_missing")
        save = page.get_by_role("button", name="Save settings", exact=True)

        def submit():
            with page.expect_response(
                lambda r: r.url.endswith("/settings") and r.request.method == "POST"
            ) as saved:
                save.press("Enter")
            assert saved.value.request.headers["origin"] == origin
            assert saved.value.request.headers["hx-request"] == "true"
            body = saved.value.request.post_data or ""
            assert "pam_owner_subject" not in body and SUBJECT not in body
            return saved.value.status

        assert submit() == 200
        expect(page.get_by_text("Settings saved", exact=True)).to_be_visible()
        name = None
        page.set_viewport_size({"width": 375, "height": 700})
        page.reload()
        expect(cover).to_have_value("if_missing")
        if verify:
            expect(account).to_contain_text(EMAIL)
            expect(account).to_contain_text("••••" + SUBJECT[-4:])
            expect(page.locator("header")).not_to_contain_text(EMAIL)
        active = False
        cover.select_option("never")
        assert submit() == 401
        active = True
        page.reload()
        expect(cover).to_have_value("if_missing")
        if verify:
            page.goto(f"{origin}/about")
            expect(owner).to_have_text(EMAIL)
            expect(owner).to_be_visible()
            expect(page.locator("header")).not_to_contain_text(EMAIL)
        page.context.close()
