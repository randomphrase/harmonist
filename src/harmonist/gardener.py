"""Whether MusicBrainz has anything for an album that its files don't have yet.

The detector half of #32's metadata gardener, and the whole of what #287's
"Update available" Library filter reads. It answers one question — *would a
re-tag against the release MusicBrainz currently holds change any owned tag?* —
and records the answer on the in-memory `Album`.

Three callers ask it, and they differ only in where the release comes from: the
album page, from the cache as it renders; `warm_from_cache`, from every stored
payload after a restart, spending no requests; and `sweep` (#270), from a fresh
fetch on a timer, which is the only one that can find an update nobody has gone
looking for. `sweep` writes nothing to anybody's files — see its docstring.

## Why this and not the album page's comparison

`compare.album_fields` / `compare.tracklist` are display-shaped: their per-track
vocabulary is Title and Artist, and they deliberately show fields they never
compare (#164). A verdict taken from them would fire on things a re-tag cannot
write and stay silent on most of what one would. `tagger.plan_album` (#266) is
a dry run of the real write, over exactly the fields `owned.Owned` covers, so
the flag, the audit records and Undo all speak the same vocabulary.

## Disk vs. MusicBrainz, never MusicBrainz vs. MusicBrainz

The tempting cheap version compares a fresh payload against the cached one and
calls a difference an update. It is wrong twice over:

* a release that has not moved since we last looked still has an outstanding
  update if the files never took the previous one — so an unchanged payload must
  never clear the flag;
* a release edited and then reverted (A → B → A) has nothing outstanding, and a
  payload comparison would flag it until something cleared it by hand.

Deriving from the plan gets both right for free: the plan is empty exactly when
the files already carry what MusicBrainz says.

That payload comparison still earns its keep as #270's early exit — it decides
whether recomputing is worth the file reads — but it decides *whether to look*,
not what the answer is.

## Nothing computed here is persisted

No sidecar field, no table. The flag, its significance and the version they were
reached against are all hints that can be rebuilt from durable state at any time
(`warm_from_cache`), so there is nothing to migrate and nothing for review-gate
item 3 to object to. The album's state stays derived.

The one thing that IS stored is the one thing nothing can recompute: that the
user pressed **Ignore**, and which version of the release they pressed it
against (#271). That is a decision, not a derivation — and deliberately a
*bookmark* rather than a rejection, because MusicBrainz is canonical
(`docs/design/principles.md`): the answer to disliking what it says is to go and edit it,
and an ignore exists to keep quiet until that lands. `is_ignored` is the whole
of the reading side; the flag itself never consults it.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Final, Literal, Protocol

from . import (
    activity,
    activity_store,
    album_files,
    album_writes,
    artist_updates,
    background,
    contributions,
    formats,
    mb_cache,
    mb_lookup,
    progress,
    request_load,
    tag_history,
    tagger,
)
from .config import GardenerConfig, ReviewFrom
from .formats import owned
from .models import Album, AlbumState, Release
from .transforms import TaggingChoices

log = logging.getLogger(__name__)

_LIBRARY_STATES = frozenset({AlbumState.COMPLETE, AlbumState.INCOMPLETE})

# How often a running pass says where it has got to. Long enough not to fill the
# log on a healthy install, short enough that a stalled pass is obvious.
_PROGRESS_EVERY = timedelta(seconds=30)

# The longest a pass waits for the web server to go idle before it looks at one
# more album anyway (#793). A request that takes longer than this — a re-tag on
# a slow disk — then shares the machine with one album in every ten seconds,
# and one that never ends cannot park the pass.
_LONGEST_WAIT = timedelta(seconds=10)


SettingsReader = Callable[[], TaggingChoices]
RoutingReader = Callable[[], GardenerConfig]

_settings: SettingsReader | None = None
_routing: RoutingReader | None = None
_owner: AssessmentOwner | None = None


class AssessmentOwner(Protocol):
    def current(self, album: Album) -> Album | None: ...

    def publish_assessment(
        self, before: Album, after: Album, *, valid: Callable[[], bool]
    ) -> Album | None: ...

    def publish_observations(
        self, before: Album, after: Album, *, valid: Callable[[], bool]
    ) -> bool: ...

    def recheck(self, album: Album) -> None: ...


def configure(settings: SettingsReader | None, *, owner: AssessmentOwner | None = None) -> None:
    """Hand the check a reader of the user's spelling settings (#685).

    A reader rather than a value, so the check judges each album under the
    settings as they stand at that moment: Settings applies without a restart,
    and a copy taken at startup would have the Library flagging albums against
    a choice the user has since changed. `create_app` installs one over its
    live config; `None` means `TaggingChoices()`, MusicBrainz's own spelling.
    """
    global _settings, _owner
    _settings = settings
    _owner = owner


def configure_routing(routing: RoutingReader | None) -> None:
    """Hand the check a reader of where updates go (#273): which are applied
    and which wait in the Inbox. Live for the reason `configure`'s reader is.
    `None` means the shipped levels."""
    global _routing
    _routing = routing


def _choices() -> TaggingChoices:
    return _settings() if _settings is not None else TaggingChoices()


def _routing_now() -> GardenerConfig:
    return _routing() if _routing is not None else GardenerConfig()


def plan_for(
    album: Album, release: Release, *, tagging: TaggingChoices | None = None
) -> tagger.AlbumPlan:
    """What re-tagging `album` against `release` would change, without writing.

    The plan is both the verdict and the explanation: a non-empty `changes` is
    the update-available flag, and the very same object renders the field-by-
    field account the album page shows (#291). One computation, so the Library
    and the album page can never disagree about whether there is anything to
    take — the confusion #291 was filed for.

    `TagMismatchError` propagates rather than being folded into an empty plan:
    the file count no longer matching the release's tracklist is a structural
    change, one of the loudest things MusicBrainz can do to an album, and it
    counts as an update (#266, #267). `update_flag` is what turns it into one.

    Artwork is out of scope, and `artwork=False` is how that gets SAID. It used
    to be implied by `cover_path=None`, on the reasoning that no cover meant
    nothing to write — which was true until the Cover Art Archive became a
    second source needing no folder cover (#442). The plan then started carrying
    an ARTWORK change that `owned.ranked` raises on by design, and this call
    became a 500 for any album whose archive cover happened to be cached. A
    proxy that holds is still a proxy (#448).

    Asking the archive itself here would spend a separate budget per album per
    pass, which review-gate item 6 forbids and #269 owns instead; the flag also
    saves the read of every file's embedded art, which is not free on a pass
    that touches the whole library.

    A superseded tag spelling — MP4's legacy `MUSICBRAINZ_RELEASEID`, which a
    write clears without ever reading back — is deliberately NOT an update, even
    though `formats.has_superseded_tags` exists precisely because `plan_album`
    cannot see it. This filter answers "has MusicBrainz got something the files
    haven't", and a tidy-up Harmonist owes itself is not that. Counting it would
    permanently flag whole swathes of an adopted library for a reason the user
    could do nothing about but re-tag.

    Raises whatever a tag read raises (`formats.READ_ERRORS`) when a file cannot
    be read: that is "I could not tell", which is not the same as "nothing to
    take" and must not be returned as one. `refresh_flag` absorbs it.

    Under the user's transforms as they stand now (#685), because the plan is a
    dry run of the write and the write applies them: an album already carrying
    the spelling they chose has nothing to take, and one carrying the other has
    a `SETTINGS` change.
    """
    return tagger.plan_album(
        album.path,
        release,
        cover_path=None,
        artwork=False,
        # Same reading the re-tag button makes (`web/main.py:3829`), so the
        # flag never promises an update that the button would refuse to apply.
        # Without it every INCOMPLETE album raises `TagMismatchError` and flags
        # permanently — a defect the Incomplete filter already gathers, and not
        # an update MusicBrainz is offering.
        incomplete=album.state == AlbumState.INCOMPLETE or bool(album.included_pregap_count),
        # An album can span several directories (#197); planning over the
        # primary one alone would miss whatever the other discs need.
        files=album_files.for_paths(album.folders),
        tagging=_choices() if tagging is None else tagging,
    )


@dataclass(frozen=True)
class Assessment:
    """What one look at an album against a release found.

    Two fields, because a caller acting on the answer has to tell three
    situations apart and neither field can do it alone:

    * `plan` set, `verdict` None — the files already carry what MusicBrainz
      says. Positively nothing outstanding, which is the only answer that may
      be used to retire a finding (#271).
    * `plan` set, `verdict` a level — an update is outstanding, and the level
      says how far it reaches.
    * `plan` None — no plan could be built. `verdict` then separates the two
      ways that happens: STRUCTURE when the release no longer fits the files (a
      real finding, and one of the loudest things MusicBrainz can do), None when
      the files could not be READ, which is not an answer at all and must not be
      mistaken for either of the others.
    """

    plan: tagger.AlbumPlan | None
    verdict: owned.Significance | None
    album: Album
    accepted: bool = True
    news: bool = False
    examined: bool = True


def _countable(plan: tagger.AlbumPlan) -> Iterator[tuple[Path, str, Any, Any]]:
    """The entries of `plan` that count as an update, as `(path, field, before,
    after)` — the path because what a file's artist may be spelled as depends on
    its own track's credit (#678).

    Not every entry does, and there are two ways an entry can fail to.

    **A credit list arriving with one name in it** (#337). That is a change to
    make while tagging anyway and not a reason to tag: `album_artist` beside it
    already says the same thing, and a player without the list falls back to the
    phrase. `albumartists` is new in Picard too, so no existing library carries
    it — left counted, one field put every album in a real library into the
    Inbox.

    **A second correct country** (#346). The file carries `DE` where the
    release's scalar `country` is `GB` — both true of this release, and what
    Picard writes when told to. Left counted, EVERY album in such a library is
    an update, permanently, and the first night of #32 empties the whole
    library into the Inbox.

    The album title's second spelling was filtered here too (#283), and is
    counted now (#685), as are the artist names' (#678): a setting chooses
    between those spellings, so the one on disk either follows the user's
    setting or it is an update of the `SETTINGS` level. Nothing chooses a
    country, so there is nothing for that one to converge on.

    Filtered HERE rather than in `owned.diff` or `tagger._changes_for`, and that
    is the whole of the design: `plan.changes` is also what the activity record
    and the undo are built from, so a re-tag that rewrites the field must still
    say that it did (#545 — it did not, and Undo could not put the title back).
    The album page keeps showing it as a pending change for the same reason —
    the page says what a re-tag would do, this says whether you need one.

    One definition for the flag and the verdict both, so an album cannot be
    flagged for a change no finding can be raised about, or raised about a
    change the Library never showed.
    """
    for path, changes in plan.changes.items():
        for field, (before, after) in changes.items():
            if plan.is_second_spelling(field, before):
                continue
            if not owned.is_opportunistic(field, before, after):
                yield path, field, before, after


def verdict_for(plan: tagger.AlbumPlan) -> owned.Significance | None:
    """How far the outstanding change in `plan` reaches, or None if none does.

    The **furthest-reaching** entry wins (`owned.ORDER`), because that is what
    decides how much of the album is in question: an ISRC arriving beside a
    retitle does not make the retitle an enrichment.

    A `KeyError` from an unclassified field and a `ValueError` from artwork both
    propagate, and neither is defended against here. Artwork cannot reach this:
    `plan_for` passes `cover_path=None`, so `_changes_for` records no `ARTWORK`
    entry (#269 owns cover art, on its own cadence and its own budget). If one
    ever did arrive it would need a verdict of its own rather than a rank
    pretending to compare with a retitle — so the loud failure is the correct
    outcome, and the pass's boundary catch turns it into one.
    """
    levels = [plan.significance_of(*entry) for entry in _countable(plan)]
    return max(levels, key=owned.ranked) if levels else None


def follows_settings(plan: tagger.AlbumPlan) -> bool:
    """Whether any change in `plan` is the user's own setting arriving (#685).

    What the album page says out loud beside the update — the change did not
    come from MusicBrainz, so its remedy is the setting rather than an edit
    upstream or an Ignore.
    """
    return any(
        plan.significance_of(*entry) is owned.Significance.SETTINGS for entry in _countable(plan)
    )


def refresh_flag(album: Album, release: Release) -> Assessment:
    """Assess `release` against one local reading and return its updated value.

    Three fields move together and are meant to be read together:
    `update_available` (is there anything to take), `update_significance` (how
    far it reaches), and `mb_version` (which payload both of those are true of).
    Setting them apart is how the Library would come to show a verdict from one
    release beside a version from another.

    The tolerant wrapper every caller uses. A file that cannot be read leaves
    them **as they were** rather than clearing them: the album page's comparison
    and the warm-up both run against libraries on network mounts, and a blinking
    mount must not quietly empty the filter. Under-reporting is the direction
    this feature fails in by design (see `Album.update_available`).

    **A missing plan is not "nothing to take"**, and the two ways of missing one
    are not the same either — see `Assessment`, which is the whole reason this
    returns one rather than the plan alone. (The structural case is not left
    unexplained on screen. Where the album page's own comparison sees what
    parts the files from the release — missing tracks, `_shape_mismatch`,
    `absent_media` — it says far more than a field diff could; where it sees
    nothing, the page states `update_note` instead (#1057).)

    The configured owner publishes the value only while its local reading and
    settings are current. Without an owner, the caller consumes `result.album`.
    Neither case changes the input that another reader may still hold.

    Planning runs independently of other albums. Publication checks the local
    reading, settings and cache again, and claims any announcement atomically.
    """
    return _refresh(album, release, before=None)


def refresh_after_fetch(
    album: Album, release: Release, *, before: Release | None, announce: bool = True
) -> Assessment:
    """`refresh_flag` for a release the album page has just fetched, recording
    the album's update in Activity if it is news (#1024), as the background
    check does.

    `before` is the payload stored before the fetch. Only one that moved can
    be news: a fetch the cache answered returns `before` itself, and one
    MusicBrainz answered with nothing new says nothing either, so opening an
    album records nothing however often it is opened. And only a transition
    (`_is_news`) is recorded, so an update the user hasn't taken is recorded
    once, however often MusicBrainz moves after it.

    An album already judged against the fetched payload isn't news here (see
    `_earlier_verdict`), so this and the background check, fetching the same
    release at once, don't record the same update twice.
    """
    assessment = _refresh(album, release, before=before)
    if assessment.news and announce:
        _record_updates([assessment.album])
    return assessment


async def refresh_flag_async(album: Album, release: Release, jobs: background.Jobs) -> Assessment:
    """Assess local tags while awaiting cache validation on the application loop."""
    return await _refresh_async(album, release, jobs, before=None)


async def refresh_after_fetch_async(
    album: Album,
    release: Release,
    jobs: background.Jobs,
    *,
    before: Release | None,
    announce: bool = True,
) -> Assessment:
    """Publish and record the same transition as the synchronous compatibility API."""
    assessment = await _refresh_async(album, release, jobs, before=before)
    if assessment.news and announce:
        await activity.log_async(jobs.store.events, partial(_record_updates, [assessment.album]))
    return assessment


def _refresh(album: Album, release: Release, *, before: Release | None) -> Assessment:
    owner = _owner

    def rejected() -> Assessment:
        assert owner is not None
        owner.recheck(album)
        return Assessment(plan=None, verdict=None, album=album, accepted=False)

    current = owner.current(album) if owner is not None else album
    if current is None:
        return rejected()
    reading = current
    choices = _choices()
    moved = before is not None and not _same_release(before, release)
    earlier = _earlier_verdict(current, before, release, tagging=choices) if moved else _UNKNOWN
    version = release_version(release)
    prior_version = release_version(before) if before is not None else None
    observed = contributions.observe(current, release, mb_cache.fetched_at(str(release["id"])))
    result = _assess(observed, release, tagging=choices)

    while True:
        # Capture the publication token BEFORE reading the cache. If another
        # assessment accepts a newer payload in that gap, compare-and-replace
        # fails and we validate again. No file reads or database I/O occur under
        # the snapshot lock, and a publication race alone needs no new plan.
        current = owner.current(album) if owner is not None else album
        if current is None or (owner is not None and _choices() != choices):
            return rejected()
        if owner is not None:
            stored = mb_cache.stored_release(str(release["id"]))
            if stored is not None and release_version(stored) != version:
                return rejected()

        previous = earlier
        if version is not None and current.mb_version == version:
            previous = _UNKNOWN
        elif current.mb_version is not None and (
            current.mb_version == prior_version or current.mb_version != reading.mb_version
        ):
            # Use the published baseline, or a verdict accepted during planning
            # and validation. An intervening update must not be announced twice.
            previous = (
                owned.Significance(current.update_significance)
                if current.update_significance
                else None
            )
        candidate = result.album
        if result.plan is None and result.verdict is None:
            # A failed read preserves the LATEST verdict, including one another
            # assessment published while we were trying to read the files.
            candidate = replace(current, contribution_observation=observed.contribution_observation)
        news = (
            moved
            and result.verdict is not None
            and _is_news(previous, candidate.update_significance)
        )
        if owner is None:
            return replace(result, album=candidate, news=news)
        published = owner.publish_assessment(
            current, candidate, valid=lambda: _choices() == choices
        )
        if published is not None:
            # Accepting exactly `current` also claims its transition once.
            # Activity writes happen only after releasing the publication lock.
            return replace(result, album=published, news=news)


def _assess(album: Album, release: Release, *, tagging: TaggingChoices) -> Assessment:
    """Build a value from one local reading without holding publication locks."""
    try:
        plan = plan_for(album, release, tagging=tagging)
    except tagger.TagMismatchError as e:
        judged = replace(
            album,
            unassigned_track_count=(
                e.unassigned
                if isinstance(e, tagger.TrackAssignmentRequired)
                else album.unassigned_track_count
            ),
            update_available=True,
            update_significance=owned.Significance.STRUCTURE,
            update_changes=(),
            update_lead=(),
            update_note=_mismatch_note(e),
            mb_version=release_version(release),
        )
        return Assessment(plan=None, verdict=owned.Significance.STRUCTURE, album=judged)
    except formats.READ_ERRORS:
        # Loud, per the unattended rule: at 3am the log is the only channel.
        # ERROR rather than WARNING — nothing recovered, we simply cannot say
        # whether this album has an update, and it will keep reporting whatever
        # it last said until something can read it.
        log.exception("could not tell whether %s has a tag update available", album.path)
        return Assessment(plan=None, verdict=None, album=album)
    verdict = verdict_for(plan)
    changes, lead = _change_rows(album, plan, release) if verdict is not None else ((), ())
    judged = replace(
        album,
        unassigned_track_count=plan.unassigned,
        update_available=verdict is not None,
        update_significance=verdict,
        update_changes=changes,
        update_lead=lead,
        update_note=None,
        mb_version=release_version(release),
    )
    return Assessment(plan=plan, verdict=verdict, album=judged)


#: How many rows the Inbox leads with before its full list.
LEAD_ROWS = 2


def _mismatch_note(e: tagger.TagMismatchError) -> str:
    """What the Inbox says for an update no field diff describes: what the
    album needs, and the counts that disagree when they do."""
    tracks = "track" if e.tracks == 1 else "tracks"
    counts = f"MusicBrainz lists {e.tracks} {tracks}, {e.files} on disk"
    if isinstance(e, tagger.TrackAssignmentRequired):
        review = "Track assignments need review"
        return f"{review} · {counts}" if e.files != e.tracks else review
    return counts


def _change_rows(
    album: Album, plan: tagger.AlbumPlan, release: Release
) -> tuple[tuple[tag_history.FieldChange, ...], tuple[tag_history.FieldChange, ...]]:
    """History's rows for the changes in `plan` that count as an update, in
    History's order, and the `LEAD_ROWS` of them to lead with: the
    furthest-reaching first and, within a level, in the order every change list
    uses (`tag_history.field_rank`). One row more than that leads with all of
    them, as they are: the row costs the line a Show all button would take.

    The same rows History will show once the update is taken (`from_plan`), so
    the Inbox describes a waiting update in the words and order its History
    entry will use. Only the counted fields: an entry `_countable` sets aside is
    written by a re-tag but is not why the album is waiting, and leading with it
    would explain the wrong thing. Id rows carry the names `release` has for
    their ids (#801), from the payload the check already holds.
    """
    levels: dict[str, owned.Significance] = {}
    for entry in _countable(plan):
        level = plan.significance_of(*entry)
        field = entry[1]
        if field not in levels or owned.ranked(level) > owned.ranked(levels[field]):
            levels[field] = level
    rows = tag_history.named(
        [
            row
            for row in tag_history.from_plan(plan, album.path, album_files.for_paths(album.folders))
            if row.field in levels
        ],
        tagger.change_names(release),
    )
    if len(rows) <= LEAD_ROWS + 1:
        return rows, rows
    lead = sorted(
        rows, key=lambda row: (-owned.ranked(levels[row.field]), tag_history.field_rank(row.field))
    )
    return rows, tuple(lead[:LEAD_ROWS])


@dataclass(frozen=True)
class CachedResult:
    albums: tuple[Album, ...]
    flagged: int


def warm_from_cache(
    albums: Sequence[Album],
    *,
    ignored: Mapping[str, activity_store.IgnoredUpdate],
    held: Callable[[Album], bool] = lambda _: False,
) -> CachedResult:
    """Rebuild update flags from stored releases and return the assessed values.

    The flag lives in process memory, so a restart blanks it and the filter
    would read zero until the background pass next came round — potentially a
    whole sweep interval on a NAS, which reads as a broken control rather than
    an empty one.

    It does not have to. Both inputs to the verdict survive a restart: the
    release payload is in `mb_release_cache` and the tags are on disk. So this
    reaches the *same* answer the pass would, with **zero MusicBrainz
    requests** — the pass's fetch exists only to refresh the payload this is
    already reading. The half being skipped is the rate-limited one: a full pass
    is bounded by 1 req/s (~35 minutes for 2,000 albums), this is bounded by
    disk.

    An album MusicBrainz was never asked about has no row and simply keeps its
    False — see the under-reporting note on `Album.update_available`.

    Blocking I/O (one read per file, per `plan_album`), so call it from a worker
    thread, never the event loop.

    **Out of the way of requests, and audible while it runs** (#299). It shipped
    doing neither, and the two failures compounded: on a NAS it took the CPU for
    however long a whole library takes to parse, while saying nothing at all
    until it finished — so an album page that crawled during that window looked
    identical to one that had hung, with no way to tell which from the log.

    **It closes with the counts the page shows** (#818): the albums the
    Library's Tag updates filter lists and how many of them the Inbox holds,
    which is what `ignored` and `held` are for. It counted every flag it set,
    ignored updates included, and so named a number nothing on screen did.
    """

    def closing(looked: int, flagged: int, assessed: Sequence[Album]) -> str:
        waiting = sum(waiting_by_level(assessed, ignored).values())
        review = len(for_review(assessed, ignored, _routing_now(), held))
        found = _albums(waiting, "has a tag update", "have a tag update")
        return f"{found}, {review} for review" if review else found

    return _refresh_from_cache(
        albums,
        wanted=lambda _: True,
        what="warm-up",
        label="Checking for tag updates",
        closing=closing,
    )


def _albums(n: int, one: str, many: str) -> str:
    return f"{n} album {one}" if n == 1 else f"{n} albums {many}"


def recheck_rebuilt(albums: Sequence[Album]) -> CachedResult:
    """Re-judge albums a rescan rebuilt (#758); return their values and count.

    A rebuilt album starts with no flag. That is right when the edit that
    rebuilt it took the update, and wrong in every other case — a genre set in
    another tool, a Picard re-tag that kept a title of its own — where the
    album would leave the filter with the update still outstanding, and stay
    out until it was opened or Harmonist restarted. `sweep` would not put it
    back either: it re-judges only when MusicBrainz's payload has moved.

    The warm-up's loop over just those albums, so it reads only their files
    and, like the warm-up, spends no MusicBrainz requests.
    """
    # Out of the status bar: it follows every rescan, usually over a handful of
    # albums, and the bar has just said "Scanning" (#757).
    return _refresh_from_cache(albums, wanted=lambda _: True, what="rescan re-check", label=None)


def recheck_for_settings(
    albums: Sequence[Album], before: TaggingChoices, after: TaggingChoices
) -> CachedResult:
    """Re-judge the albums a change to the user's spelling settings can move
    (#685, #678), returning the assessed values and their flagged count.

    The warm-up's loop, from the same stored releases and so for the same zero
    MusicBrainz requests, narrowed to albums whose release a tagging would write
    differently under `after` than under `before`. That is decided from the
    release alone — no file is read to decide it — and exactly: whatever a new
    setting touches, an album it cannot move is one whose tags come out the
    same. The rest cannot have moved, and re-reading them would be a
    whole-library pass over a network mount for a click in Settings.

    Records nothing in the Activity feed, even for a user logging Settings
    updates (#1024): the user caused these a moment ago, and only a change
    MusicBrainz made can be news.
    """
    changed_groups = {group for _, group in before.library_releases ^ after.library_releases}
    return _refresh_from_cache(
        albums,
        wanted=lambda release: (
            (release.get("release-group") or {}).get("id") in changed_groups
            or tagger.tagsets_for(release, before) != tagger.tagsets_for(release, after)
        ),
        what="settings re-check",
        label="Re-checking tags",
        # Only the albums the setting can move are looked at, so the count is of
        # those, not of the library: a library-wide "0 albums have a tag update"
        # would be false of every album with an update from MusicBrainz.
        closing=lambda looked, flagged, assessed: (
            f"{_albums(looked, 'affected', 'affected')}, {flagged} with a tag update"
            if looked
            else "no albums affected"
        ),
    )


def _stored_release_of(album: Album) -> Release | None:
    """The stored payload of the album's release, or None when there is nothing
    to compare against: no release yet, or one never fetched (or fetched under a
    different `inc`). Neither is an error."""
    sc = album.sidecar
    if sc is None or not sc.mb_release_id:
        return None
    return mb_cache.stored_release(sc.mb_release_id)


async def warm_from_cache_async(
    albums: Sequence[Album],
    jobs: background.Jobs,
    *,
    ignored: Mapping[str, activity_store.IgnoredUpdate],
    held: Callable[[Album], bool] = lambda _: False,
) -> CachedResult:
    def closing(looked: int, flagged: int, assessed: Sequence[Album]) -> str:
        waiting = sum(waiting_by_level(assessed, ignored).values())
        review = len(for_review(assessed, ignored, _routing_now(), held))
        found = _albums(waiting, "has a tag update", "have a tag update")
        return f"{found}, {review} for review" if review else found

    return await _refresh_from_cache_async(
        albums,
        jobs,
        wanted=lambda _: True,
        label="Checking for tag updates",
        closing=closing,
        log_warm_up=True,
    )


async def recheck_rebuilt_async(albums: Sequence[Album], jobs: background.Jobs) -> CachedResult:
    return await _refresh_from_cache_async(albums, jobs, wanted=lambda _: True, label=None)


async def recheck_for_settings_async(
    albums: Sequence[Album], before: TaggingChoices, after: TaggingChoices, jobs: background.Jobs
) -> CachedResult:
    changed_groups = {group for _, group in before.library_releases ^ after.library_releases}
    return await _refresh_from_cache_async(
        albums,
        jobs,
        wanted=lambda release: (
            (release.get("release-group") or {}).get("id") in changed_groups
            or tagger.tagsets_for(release, before) != tagger.tagsets_for(release, after)
        ),
        label="Re-checking tags",
        closing=lambda looked, flagged, assessed: (
            f"{_albums(looked, 'affected', 'affected')}, {flagged} with a tag update"
            if looked
            else "no albums affected"
        ),
    )


async def _refresh_from_cache_async(
    albums: Sequence[Album],
    jobs: background.Jobs,
    *,
    wanted: Callable[[Release], bool],
    label: str | None,
    closing: Callable[[int, int, Sequence[Album]], str] | None = None,
    log_warm_up: bool = False,
) -> CachedResult:
    """Await stored evidence; only one album's file assessment occupies a worker."""
    if log_warm_up:
        started = reported = time.monotonic()
        log.info("update-available warm-up: checking %d albums", len(albums))
    flagged = looked = 0
    assessed: list[Album] = []
    shown = (
        progress.job(label, total=len(albums))
        if label is not None
        else contextlib.nullcontext(progress.Job("", len(albums)))
    )
    with shown as job:
        for album in background.items(albums):
            mbid = album.sidecar.mb_release_id if album.sidecar else None
            cached = (
                await mb_cache.stored_release_snapshot_async(mbid, jobs.store) if mbid else None
            )
            if cached is not None and wanted(cached.payload):
                looked += 1
                await jobs.read(lambda: request_load.wait_for_idle_async(_LONGEST_WAIT))
                if background.stopping():
                    break
                assessment = await _refresh_cached_album(album, cached, jobs)
                album = assessment.album
                if assessment.accepted and album.update_available:
                    flagged += 1
            assessed.append(album)
            job.advance()
            if log_warm_up and time.monotonic() - reported >= _PROGRESS_EVERY.total_seconds():
                reported = time.monotonic()
                log.info(
                    "update-available warm-up: %d albums looked at, %d with an update",
                    looked,
                    flagged,
                )
        result = CachedResult(tuple(assessed), flagged)
        job.closing = closing(looked, flagged, result.albums) if closing is not None else None
    if log_warm_up and not background.stopping():
        log.info(
            "update-available warm-up: done in %.0fs — %d of %d albums with a stored release have an update",
            time.monotonic() - started,
            flagged,
            looked,
        )
    return result


async def _refresh_cached_album(
    album: Album, cached: activity_store.CachedRelease, jobs: background.Jobs
) -> Assessment:
    return await _refresh_async(
        album, cached.payload, jobs, before=None, fetched_at=cached.fetched_at
    )


async def _refresh_async(
    album: Album,
    release: Release,
    jobs: background.Jobs,
    *,
    before: Release | None,
    fetched_at: datetime | None = None,
) -> Assessment:
    """Assess files, then await and validate the cache before publishing a flag."""
    owner = _owner
    io = jobs.write_io if album_writes.executing() else jobs.io

    def rejected() -> Assessment:
        if owner is not None:
            owner.recheck(album)
        return Assessment(plan=None, verdict=None, album=album, accepted=False)

    current = owner.current(album) if owner is not None else album
    if current is None:
        return rejected()
    reading = current
    choices = _choices()
    moved = before is not None and not _same_release(before, release)
    earlier = (
        await io.run(partial(_earlier_verdict, current, before, release, tagging=choices))
        if moved
        else _UNKNOWN
    )
    version = release_version(release)
    prior_version = release_version(before) if before is not None else None
    if fetched_at is None:
        cached = await mb_cache.stored_release_snapshot_async(str(release["id"]), jobs.store)
        fetched_at = cached.fetched_at if cached is not None else None
    observed = await contributions.observe_async(current, release, fetched_at, jobs.store)
    result = await io.run(partial(_assess, observed, release, tagging=choices))
    while True:
        current = owner.current(album) if owner is not None else album
        if current is None or _choices() != choices:
            return rejected()
        if owner is not None:
            stored = await mb_cache.stored_release_async(str(release["id"]), jobs.store)
            if stored is not None and release_version(stored) != version:
                return rejected()
        previous = earlier
        if version is not None and current.mb_version == version:
            previous = _UNKNOWN
        elif current.mb_version is not None and (
            current.mb_version == prior_version or current.mb_version != reading.mb_version
        ):
            previous = (
                owned.Significance(current.update_significance)
                if current.update_significance
                else None
            )
        candidate = result.album
        if result.plan is None and result.verdict is None:
            candidate = replace(current, contribution_observation=observed.contribution_observation)
        news = (
            moved
            and result.verdict is not None
            and _is_news(previous, candidate.update_significance)
        )
        if owner is None:
            return replace(result, album=candidate, news=news)
        published = owner.publish_assessment(
            current, candidate, valid=lambda: _choices() == choices
        )
        if published is not None:
            return replace(result, album=published, news=news)


def _refresh_from_cache(
    albums: Sequence[Album],
    *,
    wanted: Callable[[Release], bool],
    what: str,
    label: str | None,
    closing: Callable[[int, int, Sequence[Album]], str] | None = None,
) -> CachedResult:
    """The paced loop `warm_from_cache` and the re-checks share.

    Shown in the status bar as `label` while it runs (#757): the warm-up and the
    Settings re-check are minutes of file reads on a large library, and a person
    may be waiting on either. None keeps it out of the bar. A shown job ends with
    `closing(looked, flagged, assessed)`.
    """
    started = time.monotonic()
    log.info("update-available %s: checking %d albums", what, len(albums))
    flagged = 0
    looked = 0
    assessed: list[Album] = []
    reported = started
    shown = (
        progress.job(label, total=len(albums))
        if label is not None
        else contextlib.nullcontext(progress.Job("", len(albums)))
    )
    with shown as job:
        for album in background.items(albums):
            release = _stored_release_of(album)
            if release is not None and wanted(release):
                looked += 1
                _yield_to_requests()
                if background.stopping():
                    break
                assessment = refresh_flag(album, release)
                album = assessment.album
                # The verdict is the flag, not the return value — a None comes
                # back both for an unreadable album (not flagged) and for one
                # whose tracklist no longer fits (flagged), so counting the
                # return would undercount.
                if assessment.accepted and album.update_available:
                    flagged += 1
            assessed.append(album)
            job.advance()
            if time.monotonic() - reported >= _PROGRESS_EVERY.total_seconds():
                reported = time.monotonic()
                log.info(
                    "update-available %s: %d albums looked at, %d with an update",
                    what,
                    looked,
                    flagged,
                )
        result = CachedResult(tuple(assessed), flagged)
        job.closing = (
            closing(looked, result.flagged, result.albums) if closing is not None else None
        )
    log.info(
        "update-available %s: done in %.0fs — %d of %d albums with a stored release have an update",
        what,
        time.monotonic() - started,
        flagged,
        looked,
    )
    return result


def _yield_to_requests() -> None:
    """Before each album, wait until no web request is being served (#793).

    The work is pure Python — mutagen parsing, the plan's diff — so it holds the
    GIL, and a request served alongside it gets a fraction of the machine. That
    was #299, an album page that crawled after every restart. The answer then
    was to rest three times as long as each album took, always: on a NAS, five
    minutes of work became twenty, with or without anyone to be in the way of.

    Only a request in flight needs the machine, so that is what this waits on.
    A request arriving mid-album shares it for the rest of that one album and
    then has it to itself, which beats the duty cycle: under that, a slow album
    page competed with the pass for its whole length.
    """
    request_load.wait_for_idle(_LONGEST_WAIT)


# --- The background pass (#270) ---------------------------------------------

#: How long an album's release payload may go unasked-about before the pass asks
#: MusicBrainz again. A week rather than a night: edits arrive on the scale of
#: months for most releases, so noticing one six days late costs nothing, while
#: asking six times too often costs six times the budget for the same answer.
RECHECK_AFTER = timedelta(days=7)

#: How long a full sweep of everything currently due should take (#349). The
#: *goal*, from which the rate is derived — not a rate that happens to reach the
#: goal, which is what the hand-set hundred-an-hour cap this replaces was.
#:
#: Deriving is what makes it self-stabilising. A large backlog — a first run,
#: where the whole library is due at once — yields a proportionally larger slice
#: and still clears inside a day; steady state settles at exactly
#: `len(library) / RECHECK_AFTER` a day, which is the demand and not a multiple
#: of it. The old pair provisioned 2,400 fetches a day against a demand of ~286
#: for a 2,000-album library, and spent them in hundred-request bursts.
#:
#: **Meaningfully shorter than `RECHECK_AFTER`, and that is not a taste.** The
#: backlog settles where inflow meets outflow: albums come due at
#: `len(library) / RECHECK_AFTER` a day and are cleared at `due / SWEEP_WINDOW`,
#: so a day-long window holds the queue at a seventh of the library and the lag
#: at about a day. Set it to a week and the equilibrium is the whole library
#: permanently overdue. #273 exposes it; the arithmetic is why it should not be
#: set much higher.
SWEEP_WINDOW = timedelta(hours=24)

#: How often a tick fires, and so how big a slice one gets: a tick is
#: `SWEEP_TICK / SWEEP_WINDOW` of what is due, which at these values is 1/144 —
#: two or three albums for a library of a couple of thousand.
#:
#: Ten minutes rather than the hour it replaces, because the tick length IS the
#: burst length. An hourly tick doing the same daily total still delivers it as
#: twelve back-to-back requests and then nothing; at ten minutes there is no
#: burst left to speak of. Short enough, too, that the pass stands aside for a
#: sync within ten minutes rather than an hour — the guards are re-read per
#: tick.
#:
#: **Not jittered, deliberately.** A slice this small has no burst to spread and
#: nothing to fall into lockstep with: what lands together is two or three
#: albums, which is what a tick drains anyway. The pattern worth breaking up was
#: the hundred-album one — `_due` orders off the fetch times an earlier pass
#: wrote, so a burst comes due again as a burst one `RECHECK_AFTER` later, and
#: the shape repeats forever — and sizing the slice is what breaks it, not
#: randomising the clock. Between a start time nobody coordinates and a rate
#: that already varies with the library, there is enough spread here without a
#: knob to explain.
#:
#: Lives here beside the window rather than in `web/main.py` (where it was, as
#: `_UPDATE_CHECK_INTERVAL`) precisely because `sweep` now has to know it: the
#: slice is a fraction of the window, so the constant that *schedules* the pass
#: and the constant the pass *divides by* must be the same one. Two constants in
#: two modules that had to be kept in step is how the rate drifted to 8x the
#: goal in the first place.
SWEEP_TICK = timedelta(minutes=10)

#: The most of a tick that may be spent fetching, so a slice always fits inside
#: the tick that scheduled it. At the 1 req/s MusicBrainz floor a slice is
#: roughly one second an album, and a library big enough for `SWEEP_WINDOW` to
#: hand out more albums than that would run each pass into the next — which the
#: lock refuses, so the excess is silently dropped anyway. Better to bound it
#: here, where the reason is written down.
_TICK_FETCH_BUDGET = 0.5

#: Seconds one MusicBrainz request occupies. Not a limiter — the shared client
#: owns the actual 1 req/s floor — just the figure `_slice_size` costs a fetch
#: at when deciding how many fit in a tick.
_SECONDS_PER_FETCH = 1.0

#: The most new updates one pass names in the Activity feed, one linked entry
#: each (#600). Beyond this it posts a single counted line instead. A pass
#: normally finds one or two, so the cap is for bursts: a wave of MusicBrainz
#: edits, or the first pass on a new install.
NAMED_UPDATES_MAX = 5

#: How many MusicBrainz failures in a row end a pass early. MusicBrainz being
#: down looks exactly like this, and grinding through the rest of the queue to
#: fail at each one spends a request apiece and buries the first failure — the
#: only one that says anything — under ninety-nine identical ones.
_GIVE_UP_AFTER = 5

#: The failure run, ACROSS ticks (#349). It was a local of `sweep`, which was
#: sound while a pass was a hundred albums and is dead code now that one is
#: two or three: a counter that resets every ten minutes can never reach five,
#: so an outage would be met with a fresh slice of requests every tick, forever,
#: which is the opposite of what #349 is for. Held here, five failures end the
#: tick they land in and every tick after it ends on its first failure — one
#: request and one line per ten minutes — until something succeeds. Filling in
#: new NFOs (#1186) shares the count but ends only itself, so that costs a second
#: request while any are waiting: the check going on regardless is what stops an
#: artist MusicBrainz always fails on from holding it up.
#:
#: In memory, like `_asked`: a restart re-learns it at the cost of one slice.
_consecutive_failures = 0

#: Sorts before every real timestamp, so "never asked" is the stalest thing
#: there is and an album nobody has ever looked at goes to the front of the
#: queue. Those are the albums the flag is silent about (see
#: `Album.update_available`), which makes them the ones a pass is worth most on.
_NEVER = datetime.min.replace(tzinfo=UTC)

#: When this process last ASKED about a release id, as distinct from when a
#: payload was last stored under one (`mb_cache.fetch_times`). Normally the same
#: fact; two cases separate them, and in both the album is asked about on every
#: pass forever without this:
#:
#: * a **merged** release — the fetch follows MusicBrainz's redirect and the row
#:   lands under the id it gave back (#268), so the id the sidecar names never
#:   gets a fresher row;
#: * a **deleted** release — the fetch raises and nothing is stored at all,
#:   which is right (a negative is never cached), but leaves the same gap on an
#:   album whose remedy is a human decision that re-asking brings no closer.
#:
#: In memory, because it paces a pass rather than describing the library:
#: losing it on a restart costs one extra request for each affected album and
#: nothing else. One entry per distinct release id asked about, so it is bounded
#: by the size of the library — the same order as the album list itself.
_asked: dict[str, datetime] = {}

#: When MusicBrainz last failed on an artist whose new NFO waits to be filled in
#: (#1186), until it answers. Not in `_asked`, which would leave one for a week,
#: or with the check off for good: the user asked for these, so each is tried
#: again at the next tick, behind the rest (`new_nfos_due`). In memory for the
#: same reason as `_asked`.
_unanswered: dict[str, datetime] = {}

#: What the log calls each half of a pass.
_CHECKING: Final = "update check"
_FILLING_IN: Final = "filling in artist NFOs"

#: When the scheduler will next start a pass, as it last said (#623). Set from
#: `periodic.run_periodically`'s `on_schedule`; None until the timer is running,
#: which it never is under a bare TestClient.
_next_pass: datetime | None = None


def note_next_pass(at: datetime) -> None:
    """The scheduler's hook: the next pass is due at `at`."""
    global _next_pass
    _next_pass = at


def reset_pacing(*, keep_timer: bool) -> None:
    """A new library owes no retries from its predecessor. Demo keeps its timer."""
    global _consecutive_failures, _next_pass
    _asked.clear()
    _unanswered.clear()
    _consecutive_failures = 0
    if not keep_timer:
        _next_pass = None


@dataclass(frozen=True)
class SweepStatus:
    """Where the background pass is, for the Settings page (#623)."""

    matched: int  # albums with a release to ask about
    due: int  # of those, albums whose release has gone unasked-about too long
    next_pass: datetime | None
    backing_off: bool  # MusicBrainz failing: each pass stops at its first failure

    @property
    def checked(self) -> int:
        return self.matched - self.due


def status(
    albums: Sequence[Album], *, times: Mapping[str, datetime], now: datetime | None = None
) -> SweepStatus:
    """Derive counts from a timestamp snapshot using the pass's scheduling rules."""
    now = now or datetime.now(UTC)
    due = sum(
        len(group) for _, group in _due(albums, times=times, recheck_after=RECHECK_AFTER, now=now)
    )
    matched = sum(1 for a in albums if a.sidecar is not None and a.sidecar.mb_release_id)
    return SweepStatus(
        matched=matched,
        due=due,
        next_pass=_next_pass,
        backing_off=_consecutive_failures >= _GIVE_UP_AFTER,
    )


@dataclass(frozen=True)
class PassResult:
    """What one pass did — the log line reads off this, and so will #274's
    digest."""

    #: Releases fetched from MusicBrainz. The pass's whole budget cost.
    asked: int
    #: Of those, the ones whose files were then read — because the payload had
    #: moved, or because there was nothing stored to compare it against. The gap
    #: between this and `asked` is the early exit doing its job.
    assessments: tuple[Assessment, ...]
    #: Of those, the ones that did NOT have one before this pass looked. The
    #: digest counts these and not `flagged`, and the difference is the whole of
    #: #274's discipline: an album the user has been sitting on for a fortnight
    #: is still outstanding every time MusicBrainz touches the release, so
    #: `flagged` would announce it again on an edit that changed nothing for
    #: them. A transition is news; a standing state is not (#272). The albums
    #: themselves rather than a count, so the digest can name them (#600).
    #: At any level, Settings included (`_is_news`); the digest decides which
    #: levels it records.
    newly_flagged: tuple[Album, ...]
    #: Releases MusicBrainz no longer has (#194/#210), and artists it has no
    #: record of.
    gone: int
    #: Fetches that failed — a network error, a 503. Not an answer either way.
    failed: int
    #: Whether the pass stopped early because MusicBrainz kept failing. Read by
    #: the closing log line, so a short pass says why it was short rather than
    #: leaving a small number of albums looking like a quiet night.
    gave_up: bool = False
    #: Identified artists the pass asked about (#1072), a request apiece, as
    #: `asked` counts releases. `gone` and `failed` count theirs too.
    artists_asked: int = 0
    #: The artists whose update a read of this pass found new, for the digest.
    artist_news: tuple[artist_updates.News, ...] = ()

    @property
    def examined(self) -> int:
        return sum(a.examined for a in self.assessments)

    @property
    def flagged(self) -> int:
        return sum(a.examined and a.accepted and a.album.update_available for a in self.assessments)


def _slice_size(due_count: int, *, tick: timedelta, window: timedelta) -> int:
    """How many of `due_count` releases this tick's share of `window` is worth.

    The whole of #349's rate change, and deliberately one line of arithmetic
    with its reasoning around it rather than a constant somebody chose. A tick
    is `tick / window` of the goal, so the pass asks about that fraction of
    whatever is outstanding — which means the rate answers to the size of the
    backlog instead of to a number picked when the library was a different size.

    Rounded **up**, so a due list smaller than the ratio still moves. Left at
    exactly zero it would stall: a one-album backlog is 1/144th of a tick's
    worth, and a floor would never let that album be asked about at all.

    Capped so the slice fits inside the tick that scheduled it (see
    `_TICK_FETCH_BUDGET`). A pass that outran its tick would be refused by the
    lock rather than queued, so the excess is dropped either way; bounding it
    here is the version that has a reason attached.
    """
    share = math.ceil(due_count * (tick / window))
    return max(0, min(share, _fits(tick)))


def _fits(tick: timedelta) -> int:
    """How many requests one pass may make and still fit inside its tick."""
    return int(tick.total_seconds() * _TICK_FETCH_BUDGET / _SECONDS_PER_FETCH)


@dataclass(frozen=True)
class NewNfo:
    """An artist's NFO that Harmonist created with no more than a name and an
    ID, and that still holds exactly that (#1186): it waits to be filled in
    from MusicBrainz, which creating it agreed to."""

    path: Path
    mbid: str
    label: str
    #: When Harmonist created it, and when MusicBrainz last answered about its
    #: artist, or None if it never has.
    created_at: datetime
    read_at: datetime | None
    #: Whether the stored answer has something to add to it.
    ready: bool


def unread(new: NewNfo) -> bool:
    """Whether MusicBrainz has yet to answer about this artist since the file
    was created. Once it has, the artist belongs to the ordinary queue, however
    little it said: one it has no record of, or nothing to add about, would
    otherwise be asked about on every pass."""
    last = _last_look(new.mbid, {new.mbid: new.read_at} if new.read_at else {})
    return last is None or last < new.created_at


def new_nfos_due(waiting: Sequence[NewNfo], *, tick: timedelta = SWEEP_TICK) -> list[NewNfo]:
    """The new NFOs a pass starts with, in order.

    First the ones already read, which only need writing, then the ones to ask
    about, oldest first. They aren't part of the day-long share the rest of the
    queue is spread over, since someone asked for these, so what fits in the
    tick is the only limit.

    Any MusicBrainz failed on last time go to the end. Once a pass is backing
    off, one failure ends the filling in, so an artist it always fails on would
    otherwise keep every other one from being asked about."""
    ready = [new for new in waiting if new.ready and not unread(new)]
    asking = sorted(
        (new for new in waiting if unread(new)),
        key=lambda new: (_unanswered.get(new.mbid, _NEVER), new.created_at, new.path),
    )
    return [*ready, *asking[: _fits(tick)]]


async def fill_new_nfos(
    todo: Sequence[NewNfo],
    *,
    jobs: background.Jobs,
    read: Callable[[NewNfo], Awaitable[artist_updates.News | None]],
    write: Callable[[NewNfo], Awaitable[bool]],
) -> None:
    """Fill in each of `todo` from MusicBrainz (#1186), until it has failed too
    often in a row or Harmonist is stopping.

    `read` is the check's (`Artists.read`, and raises as it does), and isn't
    called for one already read. `write` writes what the stored answer adds, if
    the file is still as it was created, and says whether it did. It's a step
    of its own, so a read whose write never came is finished by a later pass
    without asking again.

    In the status bar, unlike the rest of the check: someone asked for these."""
    if not todo:
        return
    filled = 0
    with progress.job("Filling in artist NFOs", total=len(todo)) as job:
        for new in background.items(job.items(todo, lambda new: new.label)):
            try:
                if unread(new):
                    answer = await _ask_about_artist(
                        new.mbid, partial(read, new), jobs, doing=_FILLING_IN
                    )
                    if answer.failed:
                        _unanswered[new.mbid] = datetime.now(UTC)
                        if answer.gave_up:
                            break
                        continue
                    _unanswered.pop(new.mbid, None)
                    _asked[new.mbid] = datetime.now(UTC)
                filled += await write(new)
            except background.Stopped:
                break
        if filled:
            job.closing = (
                "1 artist NFO filled in" if filled == 1 else f"{filled} artist NFOs filled in"
            )
    log.info("%s: %d of %d filled in", _FILLING_IN, filled, len(todo))


@dataclass(frozen=True)
class _ArtistAnswer:
    """What asking MusicBrainz about one artist came to."""

    news: artist_updates.News | None = None
    gone: bool = False
    failed: bool = False
    #: MusicBrainz has failed often enough in a row to end the pass.
    gave_up: bool = False


async def _ask_about_artist(
    mbid: str,
    read: Callable[[], Awaitable[artist_updates.News | None]],
    jobs: background.Jobs,
    *,
    doing: str,
) -> _ArtistAnswer:
    """Ask MusicBrainz about one artist through `read` (`Artists.read`), and
    count the outcome towards giving up. `doing` is what the log calls the
    pass. Raises `background.Stopped` as `read` does."""
    global _consecutive_failures
    try:
        news = await read()
    except background.Stopped:
        # Shutdown closes the artist runtime before draining this pass, so the
        # read was refused or cancelled part-way. Nothing was learnt and
        # nothing failed; the rest wait for the next start.
        log.debug("%s: stopped at artist %s; Harmonist is stopping", doing, mbid)
        raise
    except mb_lookup.ArtistNotFoundError:
        # An answer, as a deleted release is, at INFO for the same reason.
        log.info("%s: MusicBrainz has no artist %s", doing, mbid)
        _consecutive_failures = 0
        return _ArtistAnswer(gone=True)
    except mb_lookup.MBError, TimeoutError:
        # Out of the Activity feed, as a release's failed fetch is.
        log.warning(
            "%s: could not read artist %s", doing, mbid, exc_info=True, extra={"_diagnostic": True}
        )
        gave_up = await activity.log_async(jobs.store.events, partial(_failed, doing))
        return _ArtistAnswer(failed=True, gave_up=gave_up)
    _answered()
    return _ArtistAnswer(news)


@dataclass(frozen=True)
class Artists:
    """The identified artists a pass may ask about, and how it reads one (#1072).

    `ids` are the IDs the library's identified artist NFOs carry. `read` reads
    one from MusicBrainz through the artist runtime's shared read, so a pass and
    a page visit to the same artist share one request, and returns the update
    it found new, for the digest. It reads MusicBrainz, and Wikipedia where a
    file wants a biography not yet looked up for the Wikidata item MusicBrainz
    links (#1074), at most two requests and once per item; never a picture,
    which fanart.tv's terms keep out of a pass over every artist. It raises
    `mb_lookup.ArtistNotFoundError` for an artist MusicBrainz has no record of,
    `mb_lookup.MBError` or `TimeoutError` when MusicBrainz didn't answer, and
    `background.Stopped` once the runtime has stopped admitting reads. A
    biography lookup failing raises nothing: the read keeps it as failed.
    """

    ids: frozenset[str]
    read: Callable[[str], Awaitable[artist_updates.News | None]]


async def sweep(
    albums: Sequence[Album],
    *,
    jobs: background.Jobs,
    artists: Artists | None = None,
    tick: timedelta = SWEEP_TICK,
    window: timedelta = SWEEP_WINDOW,
    limit: int | None = None,
    recheck_after: timedelta = RECHECK_AFTER,
) -> PassResult:
    """Ask MusicBrainz about the albums whose release we have looked at least
    recently, and update their flags from what comes back.

    The scheduled half of #32, and **detect-only**: it fetches, compares and
    sets `album.update_available` and `album.update_significance`, and writes
    nothing to anybody's files. That is not a stage of a plan, it is what the
    classifier currently permits — `owned.AUTO_APPLY` is empty, so every change
    needs a person. Two things fall out of that: the pass cannot damage a
    library, and its whole value is that the Library's Update available filter
    stops depending on somebody having happened to open the album (#287, #293).

    **It keeps asking about an album the user has ignored** (#271), which is not
    an oversight. Ignoring says *mute this until MusicBrainz moves*, so asking
    is the only thing that can ever un-mute it. Nothing about an ignore is read
    here: the flag stays a plain fact about the files against MusicBrainz, and
    the surfaces subtract the ignored albums when they draw themselves.

    **The early exit is the design.** The stored payload is read BEFORE the
    fetch, and an unchanged one ends the album there — no file reads, no plan,
    nothing recorded. So a second pass over a library MusicBrainz has not
    touched costs its requests and nothing else, which is #32's idempotency
    invariant enforced by construction rather than by care.

    An unchanged payload never *clears* a flag, only skips it. The two are easy
    to conflate and the difference is a bug: an album whose files never took the
    previous update still has one outstanding, however long MusicBrainz has sat
    still (see this module's header).

    `max_age=FRESH`, which no other read-only caller passes. Serving this the
    cached row would make the pass a no-op that costs nothing and reports
    nothing — going and looking IS the operation, and the refreshed row it
    leaves behind is what dates the next pass's queue.

    **How many it asks about is derived, not chosen** (#349). One tick gets
    `tick / window` of whatever is currently due, so the pass sweeps everything
    outstanding across `window` and no faster — see `_slice_size`. `limit`
    overrides that outright, for a caller (and for tests) that means a specific
    number rather than a rate; nothing in the app passes it.

    **Identified artists share the queue and the rate** (#1072). `artists`
    names them and reads one; the queue orders them among the releases by when
    each was last read, and the slice is a share of both together. An artist's
    read judges its files and claims what's new inside the read itself, so the
    artist page's reads announce by the same rule; the pass collects what its
    own reads found for the digest. Its failures count as a release's do, and
    the runtime stopping ends the pass.

    The pass awaits HTTP and scheduling/baseline SQLite reads; file assessment
    and recording use its owner's bounded workers. Shutdown cancels provider
    reads and stops between items; the cache owner drains accepted SQLite work.
    """
    global _consecutive_failures
    now = datetime.now(UTC)
    try:
        times = await mb_cache.fetch_times_async(jobs.store)
    except activity_store.StoreUnavailableError:
        # The store logged the failure. Unknown dates make albums due under
        # this pass's existing budget; a status display must not use this fallback.
        times = {}
    artist_times = (
        await jobs.store.artist_fetch_times() if artists is not None and artists.ids else {}
    )
    due = _queue(
        albums,
        artists.ids if artists is not None else frozenset(),
        times=times,
        artist_times=artist_times,
        recheck_after=recheck_after,
        now=now,
    )
    slice_size = limit if limit is not None else _slice_size(len(due), tick=tick, window=window)
    # DEBUG, not INFO: at one tick every ten minutes this line is 144 a day on a
    # library with nothing to say. What a healthy pass has to report is the
    # closing summary, and that only speaks up when there is something in it.
    log.debug(
        "update check: %d release(s) and artist(s) due, asking MusicBrainz about up to %d",
        len(due),
        slice_size,
    )
    asked = examined = flagged = gone = failed = artists_asked = 0
    newly_flagged: list[Album] = []
    assessments: list[Assessment] = []
    artist_news: list[artist_updates.News] = []
    gave_up = False
    reported = time.monotonic()
    for item in background.items(due[:slice_size]):
        mbid = item.mbid
        # Recorded whatever happens next, including a failure. This is "we spent
        # a request on this id", which is the thing that must not repeat every
        # pass — and the ids it protects are exactly the ones a fetch does not
        # leave a row for. MBIDs are UUIDs, so an artist's never meets a
        # release's here.
        if artists is not None and item.artist:
            _asked[mbid] = datetime.now(UTC)
            artists_asked += 1
            try:
                answer = await _ask_about_artist(
                    mbid, partial(artists.read, mbid), jobs, doing=_CHECKING
                )
            except background.Stopped:
                break
            gone += answer.gone
            failed += answer.failed
            if answer.gave_up:
                gave_up = True
                break
            if answer.news is not None:
                artist_news.append(answer.news)
            continue
        group = list(item.albums)
        # Read the baseline BEFORE the fetch: `fetch_release` replaces the row
        # on its way back, so afterwards there is nothing left to compare with.
        before = await mb_cache.stored_release_async(mbid, jobs.store)
        _asked[mbid] = datetime.now(UTC)
        asked += 1
        try:
            release = await jobs.read(
                partial(mb_cache.fetch_release_async, mbid, jobs.store, max_age=mb_cache.FRESH)
            )
        except background.Stopped:
            break  # Shutdown cancelled/refused the read; this is not a failure.
        except mb_lookup.ReleaseGoneError:
            # An answer, not a failure — so it does not count towards giving up.
            # INFO rather than WARNING on purpose: a release deleted last year is
            # still deleted tonight, and a mirrored WARNING would post that
            # non-news to the Activity feed every pass forever. The album page
            # already says so whenever the user looks (#194/#210), and #271 is
            # what turns it into something waiting for them.
            log.info("update check: MusicBrainz no longer has release %s", mbid)
            gone += 1
            _consecutive_failures = 0
            continue
        except mb_lookup.MBError:
            failed += 1
            # Kept out of the Activity feed (`_diagnostic`): nothing was lost,
            # the next pass retries, and a MusicBrainz wobble is not the user's
            # to act on. The log still has it, with the traceback.
            log.warning(
                "update check: could not fetch release %s",
                mbid,
                exc_info=True,
                extra={"_diagnostic": True},
            )
            if await activity.log_async(jobs.store.events, partial(_failed, _CHECKING)):
                gave_up = True
                break
            continue
        _answered()
        # URL-only edits can settle contributions without changing any tag.
        cached = await mb_cache.stored_release_snapshot_async(mbid, jobs.store)
        group = [
            _publish_contribution(
                album,
                await contributions.observe_async(
                    album, release, cached.fetched_at if cached else None, jobs.store
                ),
            )
            for album in group
        ]
        try:
            group = await _browse_siblings(release, group, jobs)
        except background.Stopped:
            break  # Keep earlier findings; the remaining albums wait for restart.
        if before is not None and _same_release(before, release):
            assessments.extend(
                Assessment(plan=None, verdict=None, album=a, examined=False) for a in group
            )
            continue  # MusicBrainz has said nothing new; read no files
        examined += len(group)
        for album in group:
            # Judged BEFORE the refresh, because the refresh overwrites the
            # fields it reads. The digest is a statement about the difference
            # between the two verdicts, and this is the only moment both are
            # knowable.
            assessment = await refresh_after_fetch_async(
                album, release, jobs, before=before, announce=False
            )
            assessments.append(assessment)
            album = assessment.album
            if assessment.accepted and album.update_available:
                flagged += 1
                if assessment.news:
                    newly_flagged.append(album)
        if time.monotonic() - reported >= _PROGRESS_EVERY.total_seconds():
            reported = time.monotonic()
            log.info("update check: %d asked, %d with something new", asked, examined)
    result = PassResult(
        asked=asked,
        assessments=tuple(assessments),
        newly_flagged=tuple(newly_flagged),
        gone=gone,
        failed=failed,
        gave_up=gave_up,
        artists_asked=artists_asked,
        artist_news=tuple(artist_news),
    )
    await activity.log_async(jobs.store.events, lambda: _record_digest(result))
    # INFO only when the tick has something to report (#349). At an hourly tick
    # asking about a hundred albums this line was always worth reading; at one
    # every ten minutes asking about two it is 144 lines a day saying nothing
    # happened, which is how a log stops being read. A tick that found something
    # — a payload that moved, a release gone, a fetch that failed — still says
    # so; the digest above is what turns the rest into something a user sees.
    notable = bool(
        result.examined or result.artist_news or result.gone or result.failed or result.gave_up
    )
    log.log(
        logging.INFO if notable else logging.DEBUG,
        "update check: %s — asked about %d release(s) and %d artist(s), %d release(s) had "
        "moved, %d album(s) have an update, %d artist(s) a new one, %d gone from "
        "MusicBrainz, %d request(s) failed",
        "gave up early" if result.gave_up else "done",
        result.asked,
        result.artists_asked,
        result.examined,
        result.flagged,
        len(result.artist_news),
        result.gone,
        result.failed,
    )
    return result


def _failed(doing: str) -> bool:
    """Count one MusicBrainz failure towards giving up, and say whether the
    pass gives up now. Releases and artists share the run: either failing is
    MusicBrainz not answering. `doing` is what to say gave up: new NFOs are
    filled in with the update check off, so it may not be that."""
    global _consecutive_failures
    _consecutive_failures += 1
    if _consecutive_failures < _GIVE_UP_AFTER:
        return False
    # Only the FIRST tick to give up says so out loud. This warning IS mirrored
    # into the Activity feed — a check that stopped looking is a thing the user
    # can only find out from us — and the counter now spans ticks (#349), so
    # without the transition test a sustained outage would post the same
    # non-news every ten minutes for as long as it lasted. The same "one line
    # per episode" rule `run_periodically` follows.
    if _consecutive_failures == _GIVE_UP_AFTER:
        log.warning(
            "%s: giving up after %d MusicBrainz failures in a row; backing off until one succeeds",
            doing,
            _consecutive_failures,
        )
    else:
        log.debug("%s: still backing off after %d failures in a row", doing, _consecutive_failures)
    return True


def _answered() -> None:
    """MusicBrainz answered, which ends a run of failures."""
    global _consecutive_failures
    if _consecutive_failures:
        log.info(
            "update check: MusicBrainz answered again after %d failure(s) in a row",
            _consecutive_failures,
        )
    _consecutive_failures = 0


#: An earlier verdict nobody can state (see `_earlier_verdict`). No update is
#: news over one.
_UNKNOWN: Final = "unknown"


def _earlier_verdict(
    album: Album, before: Release | None, after: Release, *, tagging: TaggingChoices
) -> owned.Significance | Literal["unknown"] | None:
    """How far `album`'s update reached against `before`, the payload
    MusicBrainz gave us last time, or None if it had none. This is the planning
    baseline; acceptance rechecks any verdict published in the meantime.

    **Already judged against `after` is unknown.** Something else fetched the
    same payload and judged the album first (the album page and the
    background check, at once), and recorded the update if it was news.

    The in-memory flag answers this only when it was computed against `before`,
    which `mb_version` says. It was not after a restart the warm-up has not
    reached yet, nor after a rescan rebuilt the album, and in both cases it reads
    False. Trusting it anyway re-announced updates that had been waiting all
    along (#600). Then the old verdict is taken from `before` directly, at the
    cost of one more read of the files. That happens only for albums whose
    payload moved and whose flag nobody has computed, so it is rare.

    **No baseline is unknown.** With nothing stored, nothing says MusicBrainz
    moved: a first look at a release (a new install, or a cache orphaned by an
    include change, #599) may find an update that has been waiting for years.
    The flag still goes up; it just is not announced.

    Nor is a verdict nobody could reach. If the files cannot be read,
    `refresh_flag` logs it as they are read again straight after, and the flag
    stays as it was, so there is nothing to announce either way. A tracklist
    that did not fit then is outstanding too, at a level nobody knows.
    """
    if before is None:
        return _UNKNOWN
    if album.mb_version is not None and album.mb_version == release_version(after):
        return _UNKNOWN
    version = release_version(before)
    if version is not None and album.mb_version == version:
        return owned.Significance(album.update_significance) if album.update_significance else None
    try:
        return verdict_for(plan_for(album, before, tagging=tagging))
    except tagger.TagMismatchError:
        return _UNKNOWN
    except formats.READ_ERRORS:
        return _UNKNOWN  # reported by `refresh_flag`, which reads the same files next


def _is_news(
    earlier: owned.Significance | Literal["unknown"] | None, now: owned.Significance | str | None
) -> bool:
    """Whether an album's update, now at `now`, is news over `earlier` (#274,
    #600): a transition, not a standing state.

    **An update from MusicBrainz is news over a Settings one** (#685). A
    waiting Settings change isn't announced, so counting it as outstanding
    would leave a real edit from MusicBrainz unannounced for as long as the
    album waited on the user's setting.

    **A Settings update is news only over none** (#1024): MusicBrainz moved
    and the user's setting turned that into a change of spelling, a
    disambiguation arriving under the transform that writes it. One that was
    already waiting is not news when MusicBrainz moves again, and nothing here
    sees one a change of setting causes: the re-check that finds those
    records nothing.
    """
    if now is None or earlier == _UNKNOWN:
        return False
    if now == owned.Significance.SETTINGS:
        return earlier is None
    return earlier is None or earlier == owned.Significance.SETTINGS


def _record_digest(result: PassResult) -> None:
    """Tell the Activity feed which albums the pass found an update for (#274).

    **One entry per album, up to `NAMED_UPDATES_MAX`** (#600), each linked to
    its album. #274 wrote a single counted line on the assumption that a pass
    would find many. At #349's pace it finds one or two, and a bare count left
    the user to spot the new tile in the Update available filter. Past the cap it
    falls back to one counted line, so a burst still cannot bury the rest of the
    feed.

    **Only the transition.** `newly_flagged`, not `flagged`: an album whose
    update the user has yet to take is outstanding on every pass, so counting
    the standing state would re-announce it whenever MusicBrainz touched the
    release at all — the same "narrating a state rather than a change" #272 took
    out of the tagger.

    **From the Activity level, not the Inbox's** (#1024). Activity is a record
    the user reads when they choose to, and the Inbox is what needs them, so
    an update left in the Library is recorded too: the flag is derived and
    never stored, so nothing else says when it arrived. #273 recorded only what
    the Inbox took, treating the feed as a notification the user had declined.
    One in the apply range is still left out: it is about to be written, and
    the write records itself.

    **Silence is a valid digest**, and the common one. Nothing else the pass can
    report belongs to the user:

    * a release MusicBrainz no longer has is a standing fact, not tonight's news
      — it is still gone next week, and the album's own page has said so since
      #194/#210;
    * a failed fetch is a MusicBrainz wobble the next pass retries, kept out of
      the feed on purpose (`_diagnostic`);
    * a pass that gave up already posts its own warning, once per episode.

    So the digest speaks exactly when a person has something new to look at. No
    action scope: nothing was changed, so there is nothing to correlate or
    revert. The album id is safe to read here because the pass writes nothing
    that could move it.

    Artists whose read found a new update are named beside the albums (#1072),
    and count towards the same cap.
    """
    _record_updates(result.newly_flagged, result.artist_news)


def record_artist_update(news: artist_updates.News) -> None:
    """Record an artist update a read outside the pass found new (#1072): the
    artist page's read behind itself, or its ↻. As an album page's read does
    (`refresh_after_fetch`), by the rules the digest follows, and like the
    digest in no action: ↻ runs in one, and what it read isn't what it wrote."""
    with activity_store.outside_action():
        _record_updates((), (news,))


def _record_updates(
    newly_flagged: Sequence[Album], artist_news: Sequence[artist_updates.News] = ()
) -> None:
    """Record the albums and artists whose update is news, as `_record_digest`
    describes: those the Activity level takes, a line each up to the cap."""
    routing = _routing_now()
    albums = [
        a
        for a in newly_flagged
        if a.update_significance is not None
        and _recorded(owned.Significance(a.update_significance), routing)
    ]
    # The Activity level alone: no apply threshold reaches an artist's update
    # yet (#1034's fourth piece), so none is about to be written and recorded
    # by its write. What fills in a new NFO never gets here (#1186).
    artists = [n for n in artist_news if records(n.significance, routing.activity_from)]
    if len(albums) + len(artists) > NAMED_UPDATES_MAX:
        # No pointer to where they wait: some may be in the Inbox and some in
        # the Library.
        counted = [
            f"{n} {noun}{'' if n == 1 else 's'}"
            for n, noun in ((len(albums), "album"), (len(artists), "artist"))
            if n
        ]
        activity.record(f"Update check: {' and '.join(counted)} now have an update available")
        return
    for album in albums:
        activity.record(
            f"Update available from MusicBrainz ({album.update_significance})",
            album_id=album.id,
            album_label=album.label,
        )
    for news in artists:
        activity.record(
            f"Update available from MusicBrainz ({news.significance})",
            artist_id=news.key,
            artist_label=news.label,
        )


def _due(
    albums: Sequence[Album],
    *,
    times: Mapping[str, datetime],
    recheck_after: timedelta,
    now: datetime,
) -> list[tuple[str, list[Album]]]:
    """The releases worth asking about, stalest first, grouped by release id.

    **Grouped**, because two albums can name the same release — a duplicate rip
    in two folders (#243), or one album split across directories that resolved
    apart. One fetch answers for all of them, and asking twice would spend a
    second rate-limited request on a payload we already have in hand.

    An album whose update the user has ignored (#271) is still due, and that is
    the point of ignoring rather than dismissing: what they are waiting for is
    MusicBrainz to move, and asking is the only way anyone finds out that it
    has.
    """
    queue = _queue(
        albums,
        frozenset(),
        times=times,
        artist_times={},
        recheck_after=recheck_after,
        now=now,
    )
    return [(item.mbid, list(item.albums)) for item in queue]


@dataclass(frozen=True)
class _Due:
    """One request's worth of the queue: a release and the albums on it, or
    an identified artist, which has no albums (#1072)."""

    mbid: str
    last: datetime | None
    albums: tuple[Album, ...] = ()
    artist: bool = False


def _queue(
    albums: Sequence[Album],
    artists: frozenset[str],
    *,
    times: Mapping[str, datetime],
    artist_times: Mapping[str, datetime],
    recheck_after: timedelta,
    now: datetime,
) -> list[_Due]:
    """The releases and identified artists worth asking about, stalest first:
    `_due`'s releases, and the artists by the same clock, when each was last
    read (#1072). One queue, so one slice covers both and neither starves the
    other: identified NFOs are few beside albums, and an artist is one request.
    """
    by_release: dict[str, list[Album]] = {}
    for album in albums:
        sc = album.sidecar
        if sc is None or not sc.mb_release_id:
            continue  # nothing to ask about; not an error
        by_release.setdefault(sc.mb_release_id, []).append(album)
    candidates = [
        _Due(mbid, _last_look(mbid, times), tuple(group)) for mbid, group in by_release.items()
    ]
    if artists:
        candidates += [
            _Due(mbid, _last_look(mbid, artist_times), artist=True) for mbid in sorted(artists)
        ]
    # A stamp in the FUTURE — a NAS clock corrected backwards by NTP — reads as
    # due rather than as fresh for however long the clock is out, so the worst
    # a bad clock can do here is cost a request. Same reading `mb_cache._fresh`
    # takes.
    due = [
        item
        for item in candidates
        if item.last is None or not timedelta(0) <= now - item.last < recheck_after
    ]
    due.sort(key=lambda item: item.last or _NEVER)
    return due


def is_ignored(album: Album, ignored: Mapping[str, activity_store.IgnoredUpdate]) -> bool:
    """Whether the user's Ignore for `album` still holds (#271).

    It holds exactly while MusicBrainz has not moved: the stored version is what
    was on offer when they pressed Ignore, and `album.mb_version` is what is on
    offer now. An edit upstream makes those differ and the album comes back —
    which is the whole point, because the reason to ignore an update is that you
    are off to go and fix the release, and this is how you find out that
    something landed.

    Compared against the in-memory version rather than re-reading and re-hashing
    the cached payload, so a Library grid of two thousand tiles costs two
    thousand string compares rather than two thousand database reads.

    An album with no `mb_version` — never looked at, or looked at and unreadable
    — is never ignored. It is not flagged either, so there is nothing to mute.

    Nor is an album whose update is only the user's own setting arriving (#685).
    Ignore is about MusicBrainz; the way out of a Settings change is the
    setting. A bookmark can still match one — a mixed update ignored, then
    MusicBrainz's half taken by another tool — and the album page offers no box
    to untick for a Settings-only update, so honouring it would hide the change
    with no way back.
    """
    entry = ignored.get(album.id)
    return (
        entry is not None
        and entry.release_version == album.mb_version
        and album.update_significance != owned.Significance.SETTINGS
    )


def reviews(significance: owned.Significance, review_from: ReviewFrom) -> bool:
    """Whether an update reaching `significance` waits in the Inbox (#273).

    The chosen level and everything ranked above it, by `owned.ORDER`.
    """
    return review_from != "none" and owned.ranked(significance) >= owned.ranked(review_from)


def applies(significance: owned.Significance, apply_up_to: ReviewFrom) -> bool:
    """Whether an update reaching `significance` is written without asking (#273).

    The chosen level and everything ranked below it, never Structure: the config
    refuses it as a threshold, and this refuses it as a level, so a Structure
    update is never applied whatever the threshold says.
    """
    return (
        apply_up_to != "none"
        and significance != owned.Significance.STRUCTURE
        and owned.ranked(significance) <= owned.ranked(apply_up_to)
    )


def records(significance: owned.Significance, activity_from: ReviewFrom) -> bool:
    """Whether a newly found update reaching `significance` is recorded in the
    Activity feed (#1024): the chosen level and everything ranked above it, as
    for the Inbox."""
    return activity_from != "none" and owned.ranked(significance) >= owned.ranked(activity_from)


def outcome(significance: owned.Significance, routing: GardenerConfig) -> str:
    """Where an update reaching `significance` goes: "apply", "review" or
    "library". What the Settings grid ticks for each level, from the same rules
    the pass and the Inbox follow, so the two cannot describe different things."""
    if applies(significance, routing.apply_up_to):
        return "apply"
    if reviews(significance, routing.review_from):
        return "review"
    return "library"


def _recorded(significance: owned.Significance, routing: GardenerConfig) -> bool:
    """Whether a newly found update is recorded in the Activity feed (#1024):
    the Activity level takes it and it is not about to be applied, since the
    write records itself."""
    return records(significance, routing.activity_from) and not applies(
        significance, routing.apply_up_to
    )


def waiting_at(
    album: Album, ignored: Mapping[str, activity_store.IgnoredUpdate]
) -> owned.Significance | None:
    """How far the update of a Library album reaches, if it has one the user
    has not ignored.

    Library albums only: one still in an Inbox state is listed there under that
    state, and its update is not the next thing to do about it.
    """
    if (
        album.state not in _LIBRARY_STATES
        or not album.update_available
        or album.update_significance is None
        or is_ignored(album, ignored)
    ):
        return None
    return owned.Significance(album.update_significance)


def for_review(
    albums: Sequence[Album],
    ignored: Mapping[str, activity_store.IgnoredUpdate],
    routing: GardenerConfig,
    held: Callable[[Album], bool] = lambda _: False,
) -> list[Album]:
    """The albums whose update waits in the Inbox (#273).

    Those reaching the review level, less those about to be applied, plus those
    in the apply range that `held` says could not be: the Inbox is where an
    update Harmonist was trusted with and could not write turns up.
    """
    routed = []
    for album in albums:
        level = waiting_at(album, ignored)
        if level is None:
            continue
        if applies(level, routing.apply_up_to):
            if held(album):
                routed.append(album)
        elif reviews(level, routing.review_from):
            routed.append(album)
    return routed


def artists_for_review(
    waiting: Sequence[artist_updates.Waiting], routing: GardenerConfig
) -> list[artist_updates.Waiting]:
    """The artist updates that wait in the Inbox (#1078): those whose level the
    review threshold takes, and a merge with nothing else, which has no level
    for a threshold to place.

    The review threshold alone, without the apply range taken out as
    `for_review` takes it out: no apply threshold reaches an artist's update
    yet (#1034's fourth piece), so none is about to be applied. What fills in
    a new NFO isn't among `waiting` (#1186). Activity's gate
    makes the same exception (`_record_updates`). Until then a merge waits
    here too, since nothing else would bring it to anyone: it's never
    announced, having no level."""
    return [w for w in waiting if w.level is None or reviews(w.level, routing.review_from)]


def waiting_by_level(
    albums: Sequence[Album], ignored: Mapping[str, activity_store.IgnoredUpdate]
) -> dict[owned.Significance, int]:
    """How many Library albums wait at each level, every level present.

    What the Settings page counts beside each level, so a threshold is chosen
    knowing how many albums it moves into or out of the Inbox.
    """
    counts = dict.fromkeys(owned.ORDER, 0)
    for album in albums:
        if (level := waiting_at(album, ignored)) is not None:
            counts[level] += 1
    return counts


def _last_look(mbid: str, times: Mapping[str, datetime]) -> datetime | None:
    """When this release was last looked at, by either measure, or None if it
    never has been. See `_asked` for why there are two."""
    seen = [t for t in (times.get(mbid), _asked.get(mbid)) if t is not None]
    return max(seen) if seen else None


def _publish_contribution(before: Album, after: Album) -> Album:
    if _owner is not None and not _owner.publish_observations(before, after, valid=lambda: True):
        _owner.recheck(before)
        return before
    return after


def _observe_release(group: list[Album], release: Release) -> list[Album]:
    return [
        _publish_contribution(
            album,
            contributions.observe(album, release, mb_cache.fetched_at(str(release["id"]))),
        )
        for album in group
    ]


async def _browse_siblings(
    release: Release, group: list[Album], jobs: background.Jobs
) -> list[Album]:
    """Browse the release's group when an album on it needs sibling evidence (#618).

    Only when needed: an album with a finding, since neither Library filter
    places one until a complete browse of its group exists. A release the user
    explicitly confirmed needs it only while that browse is missing or incomplete — its
    mismatch evidence no longer matters, only whether the group was compared.
    A provisional dismissal keeps looking for new candidate evidence (#779).
    Incomplete browses are retried, since MusicBrainz fills in unspecified
    media. At most one request per release this pass already fetched, so the
    pass's pacing bounds it. A failure keeps the previous browse and costs
    nothing but the log line.
    """

    def wanted() -> bool:
        for album in group:
            assessment = contributions.assess(album)
            siblings = assessment.siblings
            settled = assessment.confirmed and siblings is not None and siblings.complete
            if assessment.eligible and assessment.has_findings and not settled:
                return True
        return False

    group_id = (release.get("release-group") or {}).get("id")
    if not group_id or not await jobs.io.run(wanted):
        return group
    try:
        releases, total = await jobs.read(
            lambda: mb_cache.fetch_release_group_editions_async(str(group_id), jobs.store)
        )
    except mb_lookup.MBError:
        log.warning(
            "update check: could not browse release group %s",
            group_id,
            exc_info=True,
            extra={"_diagnostic": True},
        )
        return group
    return await jobs.io.run(
        lambda: [
            _publish_contribution(album, contributions.observe_group(album, releases, total))
            for album in group
        ]
    )


def _same_release(before: Release, after: Release) -> bool:
    """Whether MusicBrainz has new tag-relevant data.

    URL relationships are excluded: contributions have already consumed those
    observations before this early exit, and URL edits cannot change a tag.

    Compared as canonical JSON rather than as dicts, because the question is
    whether any tag-relevant part of the stored payload changed —
    and it is immune to the one way a dict comparison here can lie. A payload
    that has round-tripped through `json.dumps` has had any tuple flattened to a
    list, so a fresh payload carrying one would compare unequal to its own
    stored copy forever. Nothing would break: the pass would simply read every
    album's files every night for no reason, and no assertion about the *answer*
    would ever notice.

    An unserialisable payload answers "not the same", which sends the album to
    the plan — the direction that costs file reads rather than the one that
    silently skips an album that might have an update outstanding.
    """
    try:
        return _canonical(_tag_payload(before)) == _canonical(_tag_payload(after))
    except TypeError, ValueError:
        log.warning(
            "update check: could not compare release payloads; reading the files instead",
            exc_info=True,
            extra={"_diagnostic": True},
        )
        return False


def _canonical(release: Release) -> str:
    """`release` as the exact string `activity_store.store_release` would write.

    `sort_keys=True` is what makes a stored payload compare equal to the fresh
    fetch it came from, so it is borrowed from the store rather than chosen
    here. Raises `TypeError` / `ValueError` on a payload that will not
    serialise; both callers below decide for themselves what that means.
    """
    return json.dumps(release, sort_keys=True)


def _tag_payload(release: Release) -> Release:
    """URL relationships do not change tags or unmute an ignored tag update."""
    return {key: value for key, value in release.items() if key != "url-relation-list"}


def release_version(release: Release) -> str | None:
    """A short, stable name for the tag-relevant release payload.

    URL relationships belong to contribution checks and cannot unmute an
    ignored tag update. All other fields retain the existing version contract.

    What a finding is judged against (#271), and the whole of how suppression
    stays honest: a dismissal remembers the version the user declined, so it
    lapses precisely when MusicBrainz moves the release and not before, and an
    open finding whose cached payload no longer matches its version is
    detectably stale rather than silently describing a change nobody is looking
    at any more.

    A content hash rather than anything MusicBrainz supplies, because it supplies
    nothing that would do: a release has no version counter, and its edit history
    is a separate request per release — the one thing this feature cannot spend.

    Truncated to 16 hex characters. This names one release's own payloads across
    a handful of versions, not a global namespace, so 64 bits is far past enough
    and the untruncated digest would only make the row harder to read in a
    `sqlite3` shell.

    None when the payload will not serialise, which means it cannot be named —
    and a finding that cannot say what it was judged against is worse than no
    finding, since it could never be retired or re-raised correctly.
    """
    try:
        return hashlib.sha256(_canonical(_tag_payload(release)).encode()).hexdigest()[:16]
    except TypeError, ValueError:
        log.warning(
            "update check: could not name this version of a release payload",
            exc_info=True,
            extra={"_diagnostic": True},
        )
        return None
