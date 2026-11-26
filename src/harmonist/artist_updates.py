"""Whether MusicBrainz now says something about an identified artist that its
NFO doesn't, and how far that reaches (#1034, #1054).

An update is a dry run of the write, as an album's is: what writing the stored
answer's mapped fields into the file would change, through the writer's own
comparison (`nfo_writer.changes`). It compares the file with MusicBrainz, never
one answer from MusicBrainz with an earlier one, so an edit made and reverted
upstream leaves nothing, and a file that never took the last edit still has it.
It's judged from the stored answer, so drawing a page asks nobody, and nothing
about it is stored.

Each change is ranked on the albums' scale (`owned.Significance`), so one pair
of thresholds means the same for an artist as for an album. Only three levels
apply: no spelling setting reaches an NFO, so there's no Settings level, and an
artist has no tracklist, so there's no Structure.

The ID is the exception. The stored answer for a file's ID can only name
another artist when MusicBrainz has merged the file's artist into it, and a
merge is always applied, never reviewed, as a release's is (#268): it has
already happened, and there's nothing left for the user to decide. So the ID
moving has no level, and the update's level is that of the fields that change
with it.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from . import nfo_writer
from .activity_store import CachedArtist
from .artist_nfo import Profile
from .artists import mbid as normal_mbid
from .formats.owned import Significance, ranked
from .models import norm_title

#: The element a merge moves.
ID = "musicbrainzartistid"

#: How far a change to each mapped element reaches, at its highest.
LEVELS: dict[str, Significance] = {
    "name": Significance.IDENTITY,
    "sortname": Significance.ENRICHMENT,
    # What the artist is, as release type is for an album. It also decides
    # which pair of dates applies.
    "type": Significance.IDENTITY,
    "gender": Significance.ENRICHMENT,
    "disambiguation": Significance.ENRICHMENT,
    "born": Significance.ENRICHMENT,
    "formed": Significance.ENRICHMENT,
    "died": Significance.ENRICHMENT,
    "disbanded": Significance.ENRICHMENT,
}

#: The elements whose change drops to Cosmetic when only the spelling differs,
#: by the albums' rule for titles (`tagger._only_cosmetically_different`).
SPELLED = frozenset({"name", "sortname"})


@dataclass(frozen=True)
class Change:
    """One element a write would change: what the file holds, what MusicBrainz
    says, and how far that reaches. A level of None is the ID a merge moves."""

    field: str
    before: str | None
    after: str | None
    level: Significance | None

    @property
    def label(self) -> str:
        return nfo_writer.LABELS[self.field]


@dataclass(frozen=True)
class Update:
    """What writing the stored answer into one file would change."""

    changes: tuple[Change, ...]
    #: How many elements were compared, for the page's "N of M fields differ".
    compared: int
    #: The artist MusicBrainz merged the file's artist into, or None.
    merged_to: str | None
    #: The answer's name and disambiguation, for naming a merged artist.
    name: str
    disambiguation: str

    @property
    def significance(self) -> Significance | None:
        """The furthest-reaching change, as an album's update takes. None when
        the only change is a merge's ID."""
        levels = [change.level for change in self.changes if change.level is not None]
        return max(levels, key=ranked) if levels else None

    @property
    def wanted(self) -> dict[str, str | None]:
        """What the write is given: exactly what was shown."""
        return {change.field: change.after for change in self.changes}

    @property
    def token(self) -> str:
        """A name for what was shown, which Apply sends back: the update it
        writes must be this one, however the file or the answer has moved
        since the page was drawn."""
        shown = [[c.field, c.before, c.after] for c in self.changes]
        return hashlib.sha256(json.dumps(shown).encode()).hexdigest()[:16]


def judge(
    file_mbid: str | None,
    held: Mapping[str, str | None] | None,
    stored: CachedArtist | None,
) -> Update | None:
    """The update for a file identified as `file_mbid` that holds `held` in
    the elements a write may change (`Profile.held`, or `nfo_writer.values`),
    from `stored`, the answer stored under that ID. None when there is nothing
    to write, or nothing to judge with: a file that isn't identified, an
    artist never read, or a file the writer can't write."""
    if file_mbid is None or held is None or stored is None:
        return None
    wanted = nfo_writer.mapped(stored.payload)
    planned = nfo_writer.changes(held, wanted)
    if not planned:
        return None
    answered = normal_mbid(str(stored.payload.get("id") or ""))
    merged_to = answered if answered is not None and answered != file_mbid else None
    return Update(
        tuple(
            Change(field, before, after, level_of(field, before, after, merged=bool(merged_to)))
            for field, (before, after) in planned.items()
        ),
        compared=len(wanted),
        merged_to=merged_to,
        name=str(stored.payload.get("name") or ""),
        disambiguation=str(stored.payload.get("disambiguation") or ""),
    )


def for_profile(profile: Profile, stored: CachedArtist | None) -> Update | None:
    """`judge` for a file as the scan last read it, so a page or a filter
    judges without reading the file again."""
    held = dict(profile.held) if profile.held is not None else None
    return judge(profile.mbid, held, stored)


def by_artist(
    profiles: Iterable[Profile], stored: Mapping[str, CachedArtist]
) -> dict[str, Significance | None]:
    """Each artist with an update in any of its files, keyed as its page is,
    with the furthest-reaching level among them: the Artists page's filter and
    badge, as an album's update is the furthest-reaching change in it. None
    where the only change is a merge's ID. `stored` holds the answers by ID
    (`activity_store.cached_artists`)."""
    found: dict[str, Significance | None] = {}
    for profile in profiles:
        if profile.mbid is None:
            continue
        update = for_profile(profile, stored.get(profile.mbid))
        if update is None:
            continue
        levels = [level for level in (found.get(profile.key), update.significance) if level]
        found[profile.key] = max(levels, key=ranked) if levels else None
    return found


def level_of(
    field: str, before: str | None, after: str | None, *, merged: bool
) -> Significance | None:
    """How far one change reaches. Declared at its highest and only ever
    lowered, as an album's are: a rename mistaken for a respelling would be a
    write nobody agreed to, under a trust setting."""
    if field == ID:
        # The same ID spelled another way (case) isn't a merge, and changes
        # nothing about who the file names.
        return None if merged else Significance.COSMETIC
    if (
        field in SPELLED
        and before is not None
        and after is not None
        and norm_title(before) == norm_title(after)
    ):
        return Significance.COSMETIC
    return LEVELS[field]
