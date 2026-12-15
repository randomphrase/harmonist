"""PAM through the real middleware stack, with a local Ed25519 signer."""

from __future__ import annotations

import time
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
URL = "/about?tag=a%20b&tag=a+b&case=%2f"


@pytest.fixture
def pam(tmp_path, monkeypatch):
    signer = Signer()
    requests = serve_keys(monkeypatch, signer)
    cfg = _full_cfg(tmp_path, auth=AUTH, server={"allowed_hosts": [HOST]})
    client = TestClient(create_app(cfg), base_url=f"https://{HOST}", headers={"HX-Request": "true"})
    return client, signer, requests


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
