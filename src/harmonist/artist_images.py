"""Which artists wait for an image, and how fast they're looked up (#1303).

An NFO created from the Inbox is filled in with no image, since fanart.tv's
terms exclude bulk downloads. The background pass looks images up instead, a
few artists at a time. Who is waiting is worked out from the NFO, what the last
lookup found and what History says Harmonist did, so nothing is stored to say
it.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from . import activity_store, artist_nfo

#: The most artists one ten-minute pass looks up, which is 288 a day. A cap
#: rather than a share of the queue: a large batch should take longer, not go
#: faster, or it would be the bulk download the pacing is there to avoid.
PER_PASS = 2

#: How long a lookup that found nothing stands, as for MusicBrainz's answers
#: (`gardener.RECHECK_AFTER`).
RECHECK_AFTER = timedelta(days=7)

#: What the artist page says of one waiting for its first lookup.
QUEUED = "Queued for retrieval, usually within a day"

_NEVER = datetime.min.replace(tzinfo=UTC)

#: Until when a service has asked to be left alone (`Retry-After`). In memory:
#: a restart costs one request to be told again.
_paused_until = _NEVER


def utcnow() -> datetime:
    return datetime.now(UTC)


def pause(wait: timedelta) -> None:
    global _paused_until
    _paused_until = utcnow() + wait


def paused() -> bool:
    return utcnow() < _paused_until


def reset() -> None:
    global _paused_until
    _paused_until = _NEVER


@dataclass(frozen=True)
class Recorded:
    """What History says of one NFO since it was last created."""

    #: The write that created it, or None for a file Harmonist didn't create.
    created: int | None = None
    #: Harmonist has put an image beside it. With none there now, someone took
    #: it away, and it isn't to be brought back without asking.
    had_image: bool = False


@dataclass(frozen=True)
class Standing:
    """Where one artist without an image stands."""

    #: Waiting for a lookup, which nothing the user does is needed for.
    queued: bool = False
    #: A pass may look one up now.
    due: bool = False
    #: When a lookup that found nothing is made again, or None if it won't be.
    next_check: datetime | None = None
    #: When the last lookup was made, or None if none has been.
    looked_at: datetime | None = None


@dataclass(frozen=True)
class Wanted:
    """An artist without an image, and what a lookup for one needs."""

    profile: artist_nfo.Profile
    mbid: str
    stored: activity_store.CachedArtist | None
    recorded: Recorded
    standing: Standing

    @property
    def label(self) -> str:
        return self.profile.name or self.profile.path.parent.name


def looked_at(lookup: dict[str, Any] | None) -> datetime | None:
    """When a kept lookup was made. None for one kept before that was (#1303),
    which is then as old as any."""
    try:
        at = datetime.fromisoformat(str((lookup or {}).get("at")))
    except ValueError:
        return None
    return at if at.tzinfo is not None else None


def standing(
    stored: activity_store.CachedArtist | None,
    recorded: Recorded,
    *,
    checking: bool,
    filling: bool,
    gone: bool,
) -> Standing:
    """Where an artist whose NFO has no image stands.

    `checking` is whether background checks are on. An NFO Harmonist created
    gets its first lookup without them, since creating it asked for one; a
    miss is only looked up again, and another program's file only looked up at
    all, with them.

    `filling` is a new NFO still to be filled in from MusicBrainz (#1186). That
    comes first: an image written before it would make the file one Harmonist
    no longer only created. `gone` is an artist MusicBrainz has no record of,
    who has no stored answer and won't get one."""
    if recorded.had_image:
        return Standing()
    if filling:
        return Standing(queued=True)
    if stored is None:
        # Read by the check first, for the Wikidata item Commons needs.
        return Standing(queued=checking and not gone)
    lookup = stored.picture
    at = looked_at(lookup)
    if (lookup or {}).get("status") == "missing":
        if not checking:
            return Standing(looked_at=at)
        next_check = (at or _NEVER) + RECHECK_AFTER
        return Standing(due=next_check <= utcnow(), next_check=next_check, looked_at=at)
    # Never looked up, or the lookup failed, or it found one that History has
    # no record of being written.
    waiting = recorded.created is not None or checking
    return Standing(queued=waiting, due=waiting, looked_at=at)


def in_order(wanted: Iterable[Wanted]) -> list[Wanted]:
    """The ones a pass may look up: those never looked up first, the oldest
    created leading, then by how long ago they were. A failure therefore goes
    behind everyone else, so an artist a service always fails on holds up
    nobody."""
    return sorted(
        (w for w in wanted if w.standing.due),
        key=lambda w: (
            w.standing.looked_at or _NEVER,
            w.recorded.created is None,
            w.recorded.created or 0,
            w.profile.path,
        ),
    )


def note(standing: Standing, found: str | None) -> str | None:
    """Why there's no image, for the artist page: `found`, what the last lookup
    came to (`artist_fill.picture_note`), and what happens next."""
    if standing.queued:
        # "Queued", as the Artists page's label says.
        return f"{found}. Queued to try again" if found else QUEUED
    if standing.next_check is None or found is None:
        return found
    if standing.due:
        return f"{found}. Next check soon"
    local = standing.next_check.astimezone()
    return f"{found}. Next check around {local.day} {local:%B}"
