"""Short reasons for failed background requests, without URLs or response bodies."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

import httpx

if TYPE_CHECKING:
    from .mb_lookup import MBError


def http_failure(error: httpx.HTTPError) -> str:
    """HTTPX can give an empty message even for a failed TLS handshake."""
    if isinstance(error, httpx.HTTPStatusError):
        return f"HTTP {error.response.status_code}"
    kind = type(error).__name__
    if isinstance(error, httpx.TimeoutException):
        return f"request timed out ({kind})"
    if isinstance(error, httpx.ConnectError):
        if "CERTIFICATE_VERIFY_FAILED" in str(error):
            if "hostname mismatch" in str(error).lower():
                return "TLS certificate hostname mismatch"
            return "TLS certificate verification failed"
        return f"connection failed ({kind})"
    return f"request failed ({kind})"


def musicbrainz_failure(error: MBError | TimeoutError) -> str:
    """The SDK includes the response body after the status in its exceptions."""
    cause = error.__cause__
    if isinstance(error, TimeoutError) or isinstance(cause, TimeoutError):
        return "MusicBrainz request timed out"
    if isinstance(cause, httpx.HTTPError):
        return f"MusicBrainz {http_failure(cause)}"
    if cause is not None:
        # For display only. The SDK exposes no numeric status on these errors.
        if status := re.match(r"HTTP [0-9]{3}\b", str(cause)):
            return f"MusicBrainz returned {status[0]}"
        if isinstance(cause.__cause__, TimeoutError):
            return "MusicBrainz request timed out"
        return f"MusicBrainz request failed ({type(cause).__name__})"
    return f"MusicBrainz: {' '.join(str(error).split()) or type(error).__name__}"
