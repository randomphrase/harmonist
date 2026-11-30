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

The biography is written from the text the last lookup kept beside the
answer (#1074), for the Wikidata item MusicBrainz links now: where the file
has none, or in place of Harmonist's own once MusicBrainz links another item,
since the text may then describe someone else. Only the item counts; an
article renamed is a revision, and Wikipedia's edits aren't followed (#1018).
Only a biography Harmonist wrote, the file still holds, and whose write
recorded the item is replaced, so one from Kodi, Jellyfin or the user never
is. A replacement is the user's to apply, whatever the threshold.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from . import artist_fill, nfo_writer
from .activity_store import CachedArtist
from .artist_nfo import Profile
from .artists import mbid as normal_mbid
from .formats.owned import Significance, ranked
from .models import norm_title
from .nfo_history import Credit

#: The element a merge moves.
ID = "musicbrainzartistid"

#: How far a change to each element a write may change reaches, at its highest.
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
    # Added where the file has none, or replacing Harmonist's once MusicBrainz
    # links another Wikidata item (#1074).
    "biography": Significance.ENRICHMENT,
    "died": Significance.ENRICHMENT,
    "disbanded": Significance.ENRICHMENT,
}

#: Where the biography a file holds came from, by its text: the credit of the
#: write that put it there, or None for text Harmonist didn't write or can't
#: tell it did (`nfo_history.credit_for`).
Credited = Callable[[str], Credit | None]

#: The elements whose change drops to Cosmetic when only the spelling differs,
#: by the albums' rule for titles (`tagger._only_cosmetically_different`).
SPELLED = frozenset({"name", "sortname"})


@dataclass(frozen=True)
class Change:
    """One element a write would change: what the file holds, what MusicBrainz
    says, and how far that reaches. A level of None is the ID a merge moves.
    A biography's comes from Wikipedia, through MusicBrainz's link, and
    `credit` says where (#1074)."""

    field: str
    before: str | None
    after: str | None
    level: Significance | None
    credit: Credit | None = None

    @property
    def label(self) -> str:
        return nfo_writer.LABELS[self.field]

    @property
    def is_filled(self) -> bool:
        """A field filled in from elsewhere, which runs to paragraphs."""
        return self.field in nfo_writer.FILLED

    @property
    def replacement(self) -> bool:
        """A biography written in place of Harmonist's, which MusicBrainz no
        longer links to (#1074): a person applies it, whatever the threshold,
        as an artwork replacement waits for one."""
        return self.is_filled and self.before is not None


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
    def credits(self) -> dict[str, Credit]:
        """Where a biography in it came from, for the write to record."""
        return {change.field: change.credit for change in self.changes if change.credit}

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
    *,
    credited: Credited,
) -> Update | None:
    """The update for a file identified as `file_mbid` that holds `held` in
    the elements a write may change (`Profile.held`, or `nfo_writer.values`),
    from `stored`, the answer stored under that ID with the biography its last
    lookup kept. None when there is nothing to write, or nothing to judge
    with: a file that isn't identified, an artist never read, or a file the
    writer can't write. `credited` says whose the file's biography is, and is
    asked only where a replacement could follow."""
    if stored is None or file_mbid is None or held is None:
        return None
    answer = stored.payload
    wanted = nfo_writer.mapped(answer)
    biography = _biography(held, stored, credited)
    if biography is not None:
        wanted["biography"] = biography.html
    planned = nfo_writer.changes(held, wanted)
    if not planned:
        return None
    answered = normal_mbid(str(answer.get("id") or ""))
    merged_to = answered if answered is not None and answered != file_mbid else None
    return Update(
        tuple(
            Change(
                field,
                before,
                after,
                level_of(field, before, after, merged=bool(merged_to)),
                biography.credit if biography is not None and field == "biography" else None,
            )
            for field, (before, after) in planned.items()
        ),
        compared=len(wanted),
        merged_to=merged_to,
        name=str(answer.get("name") or ""),
        disambiguation=str(answer.get("disambiguation") or ""),
    )


def _biography(
    held: Mapping[str, str | None], stored: CachedArtist, credited: Credited
) -> artist_fill.Found | None:
    """The biography a write would put in the file, if any: the one kept for
    the item MusicBrainz links now, where the file has none, or in place of
    Harmonist's from another item."""
    found = artist_fill.found(stored)
    if found is None:
        return None
    current = held.get("biography")
    if current is None:
        return found
    if current == found.html:
        return None
    return found if _replaceable(credited(current), found.item) else None


def _replaceable(credit: Credit | None, item: str) -> bool:
    """Whether a biography credited `credit` is Harmonist's from an item other
    than `item`. A write before #1074 recorded no item, so it has nothing to
    compare and stays."""
    return credit is not None and credit.item is not None and credit.item != item


def wants_biography(biography: str | None, credit: Credit | None, item: str | None) -> bool:
    """Whether a file holding `biography`, credited `credit`, wants one looked
    up for `item`, the Wikidata item MusicBrainz links now (#1074): it has
    none, or holds Harmonist's from another item. Never without an item, since
    a biography is never found by name."""
    if item is None:
        return False
    return biography is None or _replaceable(credit, item)


def for_profile(
    profile: Profile, stored: CachedArtist | None, *, credited: Credited
) -> Update | None:
    """`judge` for a file as the scan last read it, so a page or a filter
    judges without reading the file again."""
    held = dict(profile.held) if profile.held is not None else None
    return judge(profile.mbid, held, stored, credited=credited)


def by_artist(
    profiles: Iterable[Profile],
    stored: Mapping[str, CachedArtist],
    *,
    credited: Callable[[str, str], Credit | None],
) -> dict[str, Significance | None]:
    """Each artist with an update in any of its files, keyed as its page is,
    with the furthest-reaching level among them: the Artists page's filter and
    badge, as an album's update is the furthest-reaching change in it. None
    where the only change is a merge's ID. `stored` holds the answers by ID
    (`activity_store.cached_artists`), and `credited` says whose a biography
    on an artist's page is, by its page key and text."""
    found: dict[str, Significance | None] = {}
    for profile in profiles:
        if profile.mbid is None:
            continue
        key = profile.key
        update = for_profile(profile, stored.get(profile.mbid), credited=partial(credited, key))
        if update is None:
            continue
        levels = [level for level in (found.get(key), update.significance) if level]
        found[key] = max(levels, key=ranked) if levels else None
    return found


@dataclass(frozen=True)
class News:
    """An artist's update that a read found new (#1072): what Activity records,
    against the artist's page."""

    key: str
    label: str
    significance: Significance


def version(stored: CachedArtist) -> str | None:
    """A short name for one answer about an artist, as `gardener.release_version`
    is for a release: a hash of the answer as it's stored, with what the last
    biography lookup kept beside it, since an update is judged from both
    (#1074). None when it won't serialise, so it can't be named."""
    try:
        blob = json.dumps([stored.payload, stored.biography], sort_keys=True)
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
    keeping the last of what it keeps, the answer or the biography it looked
    up after it (#1074), and claiming it, so claims are made in the order the
    answers were kept. A restart forgets the claims and judges from the stored
    answer, as an album's check does from its stored release.
    """

    def __init__(self) -> None:
        self._judged: dict[Path, tuple[str, Significance | None]] = {}

    def news(
        self,
        profiles: Iterable[Profile],
        before: CachedArtist | None,
        after: CachedArtist,
        *,
        credits: Mapping[Path, Credit | None],
    ) -> News | None:
        """The update among `profiles` that a read finds new, at the furthest
        level among those files, or None. `before` is the answer stored under
        their ID before the read, None if there was none, and `after` the one
        the read kept, each with the biography lookup kept beside it.
        `credits` says whose each file's biography is, by its path, as History
        said before the read."""
        kept = version(after)
        baseline = version(before) if before is not None else None
        if kept is None:
            return None
        found: list[tuple[Profile, Significance]] = []
        for profile in profiles:
            credit = credits.get(profile.path)
            now = _level(profile, after, credit)
            seen = self._judged.get(profile.path)
            self._judged[profile.path] = (kept, now)
            if seen is not None and seen[0] == kept:
                continue  # another read judged this file against this answer
            if seen is not None and seen[0] != baseline:
                earlier = seen[1]
            elif before is None or baseline == kept:
                continue  # no baseline, or nothing moved
            else:
                earlier = _level(profile, before, credit)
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


def _level(profile: Profile, stored: CachedArtist, credit: Credit | None) -> Significance | None:
    update = for_profile(profile, stored, credited=lambda _value: credit)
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
