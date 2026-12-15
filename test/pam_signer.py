"""An offline PAM service for security and browser tests, with a fresh signing key."""

from __future__ import annotations

import base64
import time
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

HOST = "music.example.org"
SUBJECT = "f00e426a-4518-45f5-b36f-3fb30fd1de0d"
EMAIL = "owner@example.org"


class Signer:
    def __init__(self, kid: str = "key-1") -> None:
        self.key = Ed25519PrivateKey.generate()
        self.kid = kid

    def jwk(self) -> dict[str, str]:
        public = self.key.public_key().public_bytes_raw()
        return {
            "kid": self.kid,
            "kty": "OKP",
            "crv": "Ed25519",
            "alg": "EdDSA",
            "use": "sig",
            "x": base64.urlsafe_b64encode(public).decode().rstrip("="),
        }

    def sign(self, url: str, method: str = "GET", **overrides: str | None) -> dict[str, str]:
        # Like the upstream Go example. Sign every field we emit, independent
        # of Harmonist's list of covered headers.
        fields = {
            "host": HOST,
            "x-auth-kid": self.kid,
            "x-auth-name": "Alice Example",
            "x-auth-email": EMAIL,
            "x-auth-subject": SUBJECT,
            "x-auth-isserviceaccount": "false",
            "x-auth-picture": "https://example.org/alice.png",
            "x-auth-timestamp": str(int(time.time())),
            "x-auth-request-id": str(uuid4()),
        }
        for key, value in overrides.items():
            if value is None:
                fields.pop(key)
            else:
                fields[key] = value
        target = urlsplit(url)
        message = "\n".join(
            [
                method,
                unquote(target.path),
                target.query,
                *(f"{key}:{value}" for key, value in sorted(fields.items())),
            ]
        )
        fields["x-auth-sig"] = base64.b64encode(self.key.sign(message.encode())).decode()
        return fields


def serve_keys(monkeypatch, signer: Signer) -> list[httpx.Request]:
    requests: list[httpx.Request] = []

    async def respond(transport, request):
        requests.append(request)
        assert str(request.url) == "https://signing.border0.io/keys"
        return httpx.Response(200, json={"keys": [signer.jwk()]})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    return requests
