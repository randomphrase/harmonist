"""PAM through the real middleware stack, with a local Ed25519 signer."""

from __future__ import annotations

import signal
import threading
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from harmonist import config
from harmonist.web.main import create_app
from harmonist.web.security import hash_password
from test.pam_signer import EMAIL, HOST, SUBJECT, Signer, serve_keys
from test.test_security import _full_cfg

AUTH = {"mode": "tailscale_pam", "pam_owner_subject": SUBJECT}
SETUP = {"mode": "tailscale_pam_setup"}
URL = "/about?tag=a%20b&tag=a+b&case=%2f"


@pytest.fixture
def pam(tmp_path, monkeypatch):
    signer = Signer()
    requests = serve_keys(monkeypatch, signer)
    cfg = _full_cfg(tmp_path, auth=AUTH, server={"allowed_hosts": [HOST]})
    client = TestClient(create_app(cfg), base_url=f"https://{HOST}", headers={"HX-Request": "true"})
    return client, signer, requests


@pytest.fixture
def setup(tmp_path, monkeypatch):
    signer = Signer()
    serve_keys(monkeypatch, signer)
    stops: list[int] = []
    monkeypatch.setattr(signal, "raise_signal", stops.append)
    monkeypatch.setenv("HARMONIST_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("HARMONIST_MUSIC_DIR", str(tmp_path / "music"))
    monkeypatch.setenv("HARMONIST_ALLOWED_HOSTS", HOST)
    monkeypatch.setenv("HARMONIST_AUTH_MODE", "tailscale_pam_setup")

    def start():
        return TestClient(create_app(), base_url=f"https://{HOST}", headers={"HX-Request": "true"})

    return start, signer, tmp_path / "harmonist.toml", stops


@pytest.mark.parametrize("source", ["toml", "environment"])
def test_setup_writes_once_and_the_next_start_requires_that_owner(setup, monkeypatch, source):
    start, signer, path, stops = setup
    keep = "# My settings\n[bandcamp]\nmax_downloads_per_sync = 2  # slow link\n"
    if source == "toml":
        monkeypatch.delenv("HARMONIST_AUTH_MODE")
        monkeypatch.delenv("HARMONIST_ALLOWED_HOSTS")
        keep += f'\n[server]\nallowed_hosts = ["{HOST}"]\n'
        before = keep + '\n[auth]\nmode = "tailscale_pam_setup"\n'
    else:
        before = keep
    path.write_text(before)
    with start() as client:
        assert client.get("/healthz", headers={"host": "127.0.0.1:8000"}).json() == {"status": "ok"}
        page = client.get("/", headers=signer.sign("/"))
        assert page.status_code == 200
        assert page.headers["cache-control"] == "private, no-store"
        assert SUBJECT not in page.text and EMAIL not in page.text
        for target in ["/settings", "/status", "/docs", "/openapi.json", "/static/harmonist.css"]:
            assert client.get(target, headers=signer.sign(target)).status_code == 404
        assert client.post("/sync", headers=signer.sign("/sync", "POST")).status_code == 404
        assert not stops and path.read_text() == before
        assert not (path.parent / "music").exists()
        # No part of the body or query gets to choose the owner.
        signed = signer.sign("/", "POST")
        response = client.post("/", headers=signed, data={"pam_owner_subject": "pretender"})
        assert response.status_code == 204
        assert response.content == b""
        content = path.read_text()
        assert keep in content
        assert tomllib.loads(content)["auth"] == AUTH
        again = signer.sign("/", "POST", **{"x-auth-subject": "other"})
        assert client.post("/", headers=again).status_code == 409
        assert path.read_text() == content
        assert stops == [signal.SIGTERM]

    # Restart with the file as written and no changes to the environment.
    assert config.load().auth.mode == "tailscale_pam"
    restarted = start()
    assert restarted.get("/about", headers=signer.sign("/about")).status_code == 200
    wrong = signer.sign("/", **{"x-auth-subject": "other"})
    assert restarted.get("/", headers=wrong).text == "Library owner required"
    assert path.read_text() == content
    if source == "environment":
        monkeypatch.delenv("HARMONIST_AUTH_MODE")
        assert config.load().auth.pam_owner_subject == SUBJECT


def test_setup_requires_a_fresh_signed_person_for_this_service(setup):
    start, signer, path, stops = setup
    client = start()

    def signed(**changes):
        return signer.sign("/", "POST", **changes)

    for headers, status in [
        ({"x-auth-email": EMAIL, "x-auth-subject": SUBJECT}, 401),
        (Signer().sign("/", "POST"), 401),
        (signed() | {"x-auth-subject": "forged"}, 401),
        (signed(**{"x-auth-isserviceaccount": "true"}), 401),
        (signed(**{"x-auth-timestamp": str(int(time.time()) - 120)}), 401),
        (signed(**{"x-auth-subject": "two,values"}), 401),
        (signed(host="localhost"), 403),
        (signed(host="other.example.org"), 400),
        (signed() | {"origin": "https://other.example.org"}, 403),
        (signed() | {"hx-request": "false"}, 403),
    ]:
        denied = client.post("/", headers=headers)
        assert denied.status_code == status
        assert SUBJECT not in denied.text and EMAIL not in denied.text
    assert client.get("/").status_code == 401
    assert not path.exists() and not stops
    assert client.post("/", headers=signed()).status_code == 204
    assert tomllib.loads(path.read_text())["auth"] == AUTH


def test_setup_key_outage_does_not_claim_or_stop(setup, monkeypatch):
    start, signer, path, stops = setup

    async def outage(self, request):
        raise httpx.ConnectTimeout("offline")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", outage)
    denied = start().post("/", headers=signer.sign("/", "POST"))
    assert denied.status_code == 503
    assert not path.exists() and not stops


def test_setup_never_replaces_an_owner_added_while_waiting(setup):
    start, signer, path, stops = setup
    client = start()
    existing = '[auth]\nmode = "tailscale_pam"\npam_owner_subject = "existing"\n'
    path.write_text(existing)
    assert client.post("/", headers=signer.sign("/", "POST")).status_code == 409
    assert path.read_text() == existing
    assert stops == [signal.SIGTERM]


def test_only_one_browser_can_claim_setup_while_the_write_is_in_progress(setup, monkeypatch):
    start, signer, path, stops = setup
    entered, resume = threading.Event(), threading.Event()
    save = config.save_pam_owner

    def held(directory, subject):
        entered.set()
        assert resume.wait(5)
        save(directory, subject)

    monkeypatch.setattr(config, "save_pam_owner", held)
    with start() as client, ThreadPoolExecutor(1) as pool:
        first = pool.submit(client.post, "/", headers=signer.sign("/", "POST"))
        try:
            assert entered.wait(5)
            second = signer.sign("/", "POST", **{"x-auth-subject": "someone-else"})
            assert client.post("/", headers=second).status_code == 409
            assert not stops
        finally:
            resume.set()
        assert first.result(timeout=5).status_code == 204
    assert tomllib.loads(path.read_text())["auth"] == AUTH
    assert stops == [signal.SIGTERM]


def test_setup_write_failure_is_reported_without_truncating_settings(setup, monkeypatch):
    start, signer, path, stops = setup
    before = '[auth]\nmode = "tailscale_pam_setup"  # initial setup\n'
    path.write_text(before)
    monkeypatch.delenv("HARMONIST_AUTH_MODE")
    client = start()

    def refuse(source, target):
        assert path.read_text() == before
        raise PermissionError("private path")

    monkeypatch.setattr("harmonist.config.os.replace", refuse)
    failed = client.post("/", headers=signer.sign("/", "POST"))
    assert failed.status_code == 500
    assert "private path" not in failed.text and SUBJECT not in failed.text
    assert path.read_text() == before
    assert not list(path.parent.glob("*.tmp"))
    assert stops == [signal.SIGTERM]


def test_only_verified_owner_reaches_pages_and_assets(pam):
    client, signer, requests = pam
    for path in ["/", "/status", "/static/harmonist.css", "/docs", "/healthz/"]:
        assert client.get(path, follow_redirects=False).status_code == 401
    assert client.get("/healthz", headers={"host": "127.0.0.1:8000"}).json() == {"status": "ok"}
    assert (
        client.get(URL, headers={"x-auth-name": "Alice", "x-auth-email": EMAIL}).status_code == 401
    )
    assert not requests
    for claims, status in [
        ({"x-auth-subject": "different"}, 403),
        ({"x-auth-isserviceaccount": "true"}, 401),
    ]:
        denied = client.get(URL, headers=signer.sign(URL, **claims))
        assert denied.status_code == status
        assert EMAIL not in denied.text
    headers = signer.sign(URL, **{"x-auth-name": "<Alice & Bob>"})
    response = client.get(URL, headers=headers)
    assert response.status_code == 200
    assert "&lt;Alice &amp; Bob&gt;" in response.text
    assert client.get(URL, headers=headers).status_code == 401
    another = signer.sign(URL, **{"x-auth-name": None, "x-auth-isserviceaccount": None})
    another["x-auth-username"] = "unsigned"
    assert EMAIL in client.get(URL, headers=another).text
    assert len(requests) == 1


def test_canonical_target_and_signed_headers(pam):
    client, signer, requests = pam
    headers = signer.sign(URL)
    # Same endpoint and parsed query, different raw encoding/order.
    for target in ["/settings", URL.replace("%20", "+"), URL.replace("%2f", "%2F")]:
        assert client.get(target, headers=headers).status_code == 401
    assert client.post(URL, headers=headers).status_code == 401
    assert client.get(URL, headers=headers | {"host": "other.example.org"}).status_code == 400
    for name in headers:
        altered = headers | {name: "localhost" if name == "host" else "changed"}
        assert client.get(URL, headers=altered).status_code == 401
        duplicate = [*headers.items(), (name, headers[name])]
        assert client.get(URL, headers=duplicate).status_code == 401
    # Invalid attempts don't consume the authentic request ID or force a key lookup per kid.
    assert client.get(URL, headers=headers).status_code == 200
    assert len(requests) == 1
    encoded = "/%61bout?q=a%26b"
    assert client.get(encoded, headers=signer.sign(encoded)).status_code == 200


def test_valid_signatures_still_require_fresh_complete_evidence(pam):
    client, signer, _ = pam
    for field in ("subject", "email", "request-id", "timestamp", "kid"):
        for value in (None, "", " "):
            headers = signer.sign(URL, **{f"x-auth-{field}": value})
            assert client.get(URL, headers=headers).status_code == 401
    now = int(time.time())
    for stamp in [str(now - 120), str(now + 120), "yesterday", "0" * 5000, "NaN"]:
        headers = signer.sign(URL, **{"x-auth-timestamp": stamp})
        assert client.get(URL, headers=headers).status_code == 401
    for stamp in [
        str(now * 1000),
        str(now * 10**6),
        str(now * 10**9),
        datetime.now(UTC).isoformat(),
    ]:
        headers = signer.sign(URL, **{"x-auth-timestamp": stamp})
        assert client.get(URL, headers=headers).status_code == 200


def test_signed_write_still_needs_csrf_and_cannot_be_replayed(pam):
    client, signer, _ = pam
    target = "/forget/absent"
    headers = signer.sign(target, "POST")
    for bad in [
        {"hx-request": "false"},
        {"origin": "https://other"},
        {"referer": "https://other/"},
    ]:
        assert client.post(target, headers=headers | bad).status_code == 403
    good = headers | {"origin": f"https://{HOST}"}
    assert client.post(target, headers=good).status_code == 404
    assert client.post(target, headers=good).status_code == 401


def test_signed_for_another_service(pam):
    client, signer, _ = pam
    # TrustedHost admits loopback for Docker. PAM must still bind this owner to its service.
    headers = signer.sign(URL, host="localhost")
    assert client.get(URL, headers=headers).status_code == 403


def test_full_replay_cache_does_not_evict_a_live_request(pam, monkeypatch):
    client, signer, _ = pam
    now = int(time.time())
    monkeypatch.setattr("harmonist.web.tailscale_pam.time", lambda: now)
    monkeypatch.setattr("harmonist.web.tailscale_pam._MAX_REQUEST_IDS", 1)
    # A clock ahead of ours extends the period in which this signature works.
    first = signer.sign(URL, **{"x-auth-timestamp": str(now + 50)})
    assert client.get(URL, headers=first).status_code == 200
    now += 70
    second = signer.sign(URL, **{"x-auth-timestamp": str(now)})
    assert client.get(URL, headers=second).status_code == 503
    assert client.get(URL, headers=first).status_code == 401
    now += 45
    assert client.get(URL, headers=second).status_code == 200


@pytest.mark.parametrize("mode", [None, "none", "basic"])
def test_unverified_proxy_headers_never_identify_owner(tmp_path, mode):
    auth = {"mode": mode}
    if mode == "basic":
        auth.update(username="alice", password_hash=hash_password("pw"))
    client = TestClient(create_app(_full_cfg(tmp_path, auth=auth)), headers={"HX-Request": "true"})
    headers = Signer().sign(URL)
    if mode == "basic":
        assert client.get(URL, headers=headers).status_code == 401
    response = client.get(URL, headers=headers, auth=("alice", "pw") if mode == "basic" else None)
    assert response.status_code == 200
    assert 'id="verified-owner"' not in response.text


def test_pam_env_and_file(tmp_path, monkeypatch):
    monkeypatch.setenv("HARMONIST_CONFIG_DIR", str(tmp_path))
    (tmp_path / "harmonist.toml").write_text('[auth]\nmode="basic"\n')
    monkeypatch.setenv("HARMONIST_AUTH_MODE", "tailscale_pam")
    monkeypatch.setenv("HARMONIST_AUTH_PAM_OWNER_SUBJECT", SUBJECT)
    monkeypatch.setenv("HARMONIST_ALLOWED_HOSTS", HOST)
    cfg = config.load()
    assert cfg.auth.mode == "tailscale_pam"
    assert cfg.auth.pam_owner_subject == SUBJECT
    monkeypatch.setenv("HARMONIST_AUTH_MODE", "")
    with pytest.raises(ValidationError):
        config.load()


def test_settings_fully_masks_short_pam_subject(tmp_path, monkeypatch):
    signer = Signer()
    serve_keys(monkeypatch, signer)
    subject = "Q8ab"
    cfg = _full_cfg(
        tmp_path, auth=AUTH | {"pam_owner_subject": subject}, server={"allowed_hosts": [HOST]}
    )
    client = TestClient(create_app(cfg), base_url=f"https://{HOST}", headers={"HX-Request": "true"})
    signed = signer.sign("/settings", **{"x-auth-subject": subject})
    response = client.get("/settings", headers=signed)
    assert response.status_code == 200
    assert "PAM owner subject" in response.text and "••••" in response.text
    assert subject not in response.text


def test_invalid_toml_reports_file_and_location_without_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("HARMONIST_CONFIG_DIR", str(tmp_path))
    path = tmp_path / "harmonist.toml"
    path.write_text('[server]\nallowed_hosts = ["private" "host"]\n')
    with pytest.raises(ValueError) as error:
        config.load()
    message = str(error.value)
    assert str(path) in message and "line 2, column" in message and "Unclosed array" in message
    assert "private" not in message.removeprefix(str(path))


@pytest.mark.parametrize(
    ("auth", "hosts"),
    [
        (AUTH | {"enabled": True, "username": "u", "password_hash": "hash"}, [HOST]),
        (AUTH | {"mode": "typo"}, [HOST]),
        (AUTH | {"pam_owner_subject": " "}, [HOST]),
        ({"mode": "tailscale_pam"}, [HOST]),
        ({"pam_owner_subject": SUBJECT}, [HOST]),
        (AUTH, ["*"]),
        (AUTH, ["*.example.org"]),
        (AUTH, [HOST, "other.example.org"]),
        (SETUP, ["*"]),
        (SETUP, [HOST, "localhost"]),
        (SETUP | {"pam_owner_subject": SUBJECT}, [HOST]),
        (SETUP | {"enabled": True}, [HOST]),
        (SETUP | {"username": "user"}, [HOST]),
        (SETUP | {"password_hash": "hash"}, [HOST]),
    ],
)
def test_bad_pam_config_refuses_startup(tmp_path, auth, hosts):
    with pytest.raises((ValidationError, RuntimeError), match="auth|allowed_hosts|pam"):
        create_app(_full_cfg(tmp_path, auth=auth, server={"allowed_hosts": hosts}))


def test_rotation_and_key_service_outage(pam, monkeypatch):
    client, first, requests = pam
    second = Signer("next")
    # Only advance the cache clock. Timestamps on the wire remain current.
    now = 0
    monkeypatch.setattr("harmonist.web.tailscale_pam.monotonic", lambda: now)
    assert client.get(URL, headers=first.sign(URL)).status_code == 200
    for kid in ["mystery", "https://invalid.example/keys"]:
        assert client.get(URL, headers=Signer(kid).sign(URL)).status_code == 401
    assert len(requests) == 1
    now += 61
    refreshed = serve_keys(monkeypatch, second)
    assert client.get(URL, headers=second.sign(URL)).status_code == 200
    assert client.get(URL, headers=first.sign(URL)).status_code == 401
    assert len(refreshed) == 1
    calls = 0

    async def outage(self, request):
        nonlocal calls
        calls += 1
        raise httpx.ConnectTimeout("offline")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", outage)
    now += 61
    assert client.get(URL, headers=first.sign(URL)).status_code == 503
    assert client.get(URL, headers=second.sign(URL)).status_code == 200
    now += 300
    for _ in range(2):
        assert client.get(URL, headers=second.sign(URL)).status_code == 503
    assert calls == 2
    now += 61
    serve_keys(monkeypatch, second)
    assert client.get(URL, headers=second.sign(URL)).status_code == 200


@pytest.mark.parametrize("failure", ["redirect", "bad_json", "duplicate", "wrong_curve", "short"])
def test_invalid_key_service_response(pam, monkeypatch, failure):
    client, signer, _ = pam
    key = signer.jwk()

    async def invalid(self, request):
        assert str(request.url) == "https://signing.border0.io/keys"
        if failure == "redirect":
            return httpx.Response(302, headers={"location": "https://other.example/"})
        if failure == "bad_json":
            return httpx.Response(200, content=b"{")
        if failure == "wrong_curve":
            key["crv"] = "X25519"
        if failure == "short":
            key["x"] = "abcd"
        return httpx.Response(200, json={"keys": [key, key] if failure == "duplicate" else [key]})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", invalid)
    assert client.get(URL, headers=signer.sign(URL)).status_code == 503
