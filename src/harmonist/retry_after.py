"""How long a service that refused a request asks to be left alone."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime

import httpx


def of(error: httpx.HTTPError, *, now: datetime | None = None) -> timedelta | None:
    """The wait in `error`'s `Retry-After` header, given in seconds or as a
    date. None where nothing answered, or the answer names no wait that can be
    read: the caller's own pacing then applies."""
    if not isinstance(error, httpx.HTTPStatusError):
        return None
    wait = error.response.headers.get("Retry-After", "").strip()
    if wait.isdecimal() and len(wait) <= 9:
        return timedelta(seconds=int(wait))
    try:
        until = parsedate_to_datetime(wait)
    except ValueError:
        return None  # no header, or not a date
    if until.tzinfo is None:
        until = until.replace(tzinfo=UTC)
    return max(timedelta(0), until - (now or datetime.now(UTC)))
