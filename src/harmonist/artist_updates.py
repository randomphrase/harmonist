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
from pathlib import Path
from typing import Any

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
    if stored is None:
        return None
    return _judged(file_mbid, held, stored.payload)


def _judged(
    file_mbid: str | None, held: Mapping[str, str | None] | None, answer: Mapping[str, Any]
) -> Update | None:
    """`judge` against an answer, stored or just read."""
    if file_mbid is None or held is None:
        return None
    wanted = nfo_writer.mapped(answer)
    planned = nfo_writer.changes(held, wanted)
    if not planned:
        return None
    answered = normal_mbid(str(answer.get("id") or ""))
    merged_to = answered if answered is not None and answered != file_mbid else None
    return Update(
        tuple(
            Change(field, before, after, level_of(field, before, after, merged=bool(merged_to)))
            for field, (before, after) in planned.items()
        ),
        compared=len(wanted),
        merged_to=merged_to,
        name=str(answer.get("name") or ""),
        disambiguation=str(answer.get("disambiguation") or ""),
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


@dataclass(frozen=True)
class News:
    """An artist's update that a read found new (#1072): what Activity records,
    against the artist's page."""

    key: str
    label: str
    significance: Significance


def version(answer: Mapping[str, Any]) -> str | None:
    """A short name for one answer about an artist, as `gardener.release_version`
    is for a release: a hash of the answer as it's stored. None when it won't
    serialise, so it can't be named."""
    try:
        blob = json.dumps(answer, sort_keys=True)
    except TypeError, ValueError:
        return None
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


class Judgements:
    """Which answer each identified file was last judged against for news, and
    how far its update reached then (#1072).

    Only a read can say something new, so a read judges each file with the ID
    it asked about against the answer stored before it and the one it kept.
    An update is news when it appears: the file agreed with the answer before,
    and doesn't with the one now. One already waiting isn't news when
    MusicBrainz moves again, and with nothing stored before, nothing says
    MusicBrainz moved, as for albums (`gardener._is_news`). There's no
    Settings level for an artist, so that's the whole rule.

    Two reads can keep the same change: ↻ asks on its own behalf rather than
    sharing the page's read. So each judgement also claims the answer it was
    made against, and a file already judged against it isn't judged again;
    one judged since against an answer newer than this read's baseline takes
    that judgement as its earlier verdict. Held in memory by the artist
    runtime and used on its event loop only, with no await between a read
    keeping its answer and claiming it, so claims are made in the order the
    answers were kept. A restart forgets the claims and judges from the stored
    answer, as an album's check does from its stored release.
    """

    def __init__(self) -> None:
        self._judged: dict[Path, tuple[str, Significance | None]] = {}

    def news(
        self,
        profiles: Iterable[Profile],
        before: Mapping[str, Any] | None,
        after: Mapping[str, Any],
    ) -> News | None:
        """The update among `profiles` that a read finds new, at the furthest
        level among those files, or None. `before` is the answer stored under
        their ID before the read, None if there was none, and `after` the one
        the read kept."""
        kept = version(after)
        baseline = version(before) if before is not None else None
        if kept is None:
            return None
        found: list[tuple[Profile, Significance]] = []
        for profile in profiles:
            now = _level(profile, after)
            seen = self._judged.get(profile.path)
            self._judged[profile.path] = (kept, now)
            if seen is not None and seen[0] == kept:
                continue  # another read judged this file against this answer
            if seen is not None and seen[0] != baseline:
                earlier = seen[1]
            elif before is None or baseline == kept:
                continue  # no baseline, or nothing moved
            else:
                earlier = _level(profile, before)
            if now is not None and earlier is None:
                found.append((profile, now))
        if not found:
            return None
        first = found[0][0]
        return News(
            first.key,
            first.name or first.path.parent.name,
            max((level for _, level in found), key=ranked),
        )


def _level(profile: Profile, answer: Mapping[str, Any]) -> Significance | None:
    held = dict(profile.held) if profile.held is not None else None
    update = _judged(profile.mbid, held, answer)
    return update.significance if update is not None else None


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
