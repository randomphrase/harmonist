"""Verify the Tailscale PAM HTTP service's signed requests.

Wire format and timestamp variants follow the Go examples in
borderzero/examples/httpsig and tailscale-dev/pam-recipes/02-http-identity-headers.
Freshness and single use are Harmonist policy. PAM owns the browser session.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from datetime import datetime
from functools import partial
from time import monotonic, time

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from starlette.requests import Request

from harmonist import activity, event_store
from harmonist.config import valid_pam_subject
from harmonist.web.security import (
    InvalidEvidence,
    Principal,
    VerificationUnavailable,
    VerifiedIdentity,
)

log = logging.getLogger(__name__)

PROVIDER = "tailscale_pam"
_KEYS_URL = "https://signing.border0.io/keys"
_KEY_TTL = 300
_REFRESH_INTERVAL = 30
_CLOCK_SKEW = 60
_MAX_REQUEST_IDS = 8192
_SIGNED = frozenset(
    {
        b"host",
        b"x-auth-timestamp",
        b"x-auth-request-id",
        b"x-auth-kid",
        b"x-auth-email",
        b"x-auth-name",
        b"x-auth-picture",
        b"x-auth-subject",
        b"x-auth-isserviceaccount",
    }
)
_SIGNATURE = b"x-auth-sig"


def _public_keys(document: object) -> dict[str, Ed25519PublicKey]:
    if not isinstance(document, dict) or not isinstance(document.get("keys"), list):
        raise TypeError("Invalid JWKS")
    keys = {}
    for key in document["keys"]:
        if not isinstance(key, dict):
            raise TypeError("Invalid JWK")
        if key.get("kty") != "OKP" or key.get("crv") != "Ed25519":
            continue
        if key.get("use", "sig") != "sig" or key.get("alg", "EdDSA") != "EdDSA":
            continue
        kid, x = key.get("kid"), key.get("x")
        if not isinstance(kid, str) or not kid or kid in keys:
            raise ValueError("Missing or duplicate signing key ID")
        if not isinstance(x, str) or not re.fullmatch(r"[\w-]{43}", x, re.ASCII):
            raise ValueError("Invalid Ed25519 public key")
        keys[kid] = Ed25519PublicKey.from_public_bytes(base64.urlsafe_b64decode(x + "="))
    if not keys:
        raise ValueError("No PAM signing keys")
    return keys


async def _fetch_keys() -> dict[str, Ed25519PublicKey]:
    async with (
        asyncio.timeout(5),
        httpx.AsyncClient(follow_redirects=False, trust_env=False) as client,
        client.stream("GET", _KEYS_URL) as response,
    ):
        response.raise_for_status()
        data = bytearray()
        async for chunk in response.aiter_bytes():
            data.extend(chunk)
            if len(data) > 65536:
                raise ValueError("Oversized PAM key set")
        return _public_keys(json.loads(data))


class _RefreshFailed(VerificationUnavailable):
    """An actual failed fetch, distinct from requests during its cooldown."""


class _SigningKeys:
    """One refresh at a time, with a shared cooldown even on misses and errors."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._keys: dict[str, Ed25519PublicKey] = {}
        self._expires = self._retry = float("-inf")

    async def lookup(self, kid: str) -> Ed25519PublicKey:
        async with self._lock:
            now = monotonic()
            if (kid not in self._keys or now >= self._expires) and now >= self._retry:
                self._retry = now + _REFRESH_INTERVAL
                try:
                    self._keys = await _fetch_keys()
                except (
                    httpx.HTTPError,
                    TimeoutError,
                    TypeError,
                    ValueError,
                    RecursionError,
                ) as exc:
                    raise _RefreshFailed from exc
                self._expires = now + _KEY_TTL
            if monotonic() >= self._expires:
                raise VerificationUnavailable
            if kid not in self._keys:
                raise InvalidEvidence
            return self._keys[kid]


def _timestamp(value: bytes) -> float:
    # The upstream recipe permits Unix seconds through nanoseconds and RFC 3339.
    units = {10: 1, 13: 1_000, 16: 1_000_000, 19: 1_000_000_000}
    if len(value) in units and value.isdigit():
        return int(value) / units[len(value)]
    if re.fullmatch(rb"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?(?:Z|[+-]\d\d:\d\d)", value):
        return datetime.fromisoformat(value.decode("ascii")).timestamp()
    raise InvalidEvidence


def _headers(request: Request) -> dict[bytes, bytes]:
    # Keep original bytes for the signature (including UTF-8 names). Never
    # authorize one occurrence of an ambiguous, multi-valued identity.
    fields = {}
    for name, value in request.scope["headers"]:
        name = name.lower()
        if name in _SIGNED or name == _SIGNATURE:
            if name in fields or b"\r" in value or b"\n" in value:
                raise InvalidEvidence
            fields[name] = value
    return fields


def _canonical(request: Request, headers: dict[bytes, bytes]) -> bytes:
    # Go's URL.Path is decoded, RawQuery is not. A decoded newline could
    # otherwise move the boundary between the path and the query.
    path = request.scope["path"].encode()
    query = request.scope["query_string"]
    if b"\n" in path or b"\r" in path or b"\n" in query or b"\r" in query:
        raise InvalidEvidence
    return b"\n".join(
        [
            request.method.encode("ascii"),
            path,
            query,
            *(key + b":" + headers[key] for key in sorted(headers) if key in _SIGNED),
        ]
    )


class Verifier:
    def __init__(self, events: event_store.Events) -> None:
        self._events = events
        self._keys = _SigningKeys()
        self._seen: dict[bytes, float] = {}

    async def verify(self, request: Request) -> VerifiedIdentity:
        fields = _headers(request)
        try:
            kid = fields[b"x-auth-kid"].decode("ascii")
            request_id = fields[b"x-auth-request-id"]
            subject = fields[b"x-auth-subject"].decode("ascii")
            host = fields[b"host"].decode("ascii")
            email = fields[b"x-auth-email"].decode().strip()
            name = fields.get(b"x-auth-name", b"").decode().strip()
            stamp = _timestamp(fields[b"x-auth-timestamp"])
            signature = base64.b64decode(fields[_SIGNATURE], validate=True)
        except (KeyError, ValueError) as exc:
            raise InvalidEvidence from exc
        if (
            not kid
            or not host
            or not valid_pam_subject(subject)
            or not email
            or not request_id.strip()
            or len(request_id) > 256
            or len(signature) != 64
            or abs(time() - stamp) > _CLOCK_SKEW
        ):
            raise InvalidEvidence
        try:
            key = await self._keys.lookup(kid)
        except _RefreshFailed as failure:
            # Verification precedes the request's Jobs context. Release the
            # key lock before awaiting the one mirror for this refresh.
            await activity.log_async(
                self._events,
                partial(
                    log.error,
                    "Could not refresh Tailscale PAM signing keys",
                    exc_info=failure.__cause__,
                ),
            )
            raise
        try:
            key.verify(signature, _canonical(request, fields))
        except InvalidSignature as exc:
            raise InvalidEvidence from exc
        if fields.get(b"x-auth-isserviceaccount", b"false") != b"false":
            raise InvalidEvidence
        self._consume(request_id, stamp)
        return VerifiedIdentity(Principal(PROVIDER, host, subject), name or email)

    def _consume(self, request_id: bytes, stamp: float) -> None:
        # Recheck after a potentially slow JWKS fetch. No await between
        # checking and recording on the app's single event loop. Never evict
        # a still-valid ID to admit a new request.
        now = time()
        if abs(now - stamp) > _CLOCK_SKEW or self._seen.get(request_id, 0) >= now:
            raise InvalidEvidence
        if len(self._seen) >= _MAX_REQUEST_IDS:
            self._seen = {key: expiry for key, expiry in self._seen.items() if expiry >= now}
            if len(self._seen) >= _MAX_REQUEST_IDS:
                raise VerificationUnavailable
        self._seen[request_id] = stamp + _CLOCK_SKEW
