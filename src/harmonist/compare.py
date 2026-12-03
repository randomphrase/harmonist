"""Comparing an album's on-disk tags against its MusicBrainz release (#106).

Pure functions over values — no I/O, no file parsing, no MusicBrainz client. The web
layer gathers the values and renders the result; the audit log (#86) wants the
same comparison rendered differently, so the model lives here rather than inside
either of them.

Three ideas, in the order they matter:

**Agreement is the answer, not a diff.** Harmonist's job is to say what differs,
and most fields don't. A field that matches carries no runs, no emphasis, and
renders as one plain line. The register is deliberately not a code diff: most
real differences here are formatting (a Bandcamp `Artist A | Artist B` credit vs
MusicBrainz's join phrases, a featured credit MB keeps out of the title), and
calling those errors would be wrong.

**A per-album field is really N per-track fields.** They usually agree; when they
don't there is no single on-disk value, so `consensus()` reports what most tracks
say, how many, and which disagree — and refuses to pick on a tie rather than
inventing an answer.

**"Couldn't read it" is a third state** (#112), distinct from both "matches" and
"differs". A file Harmonist failed to open must not be reported as untagged.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Hashable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from difflib import SequenceMatcher
from enum import StrEnum
from typing import TYPE_CHECKING

# The field set, its labels and its scopes, at runtime: the album panel's rows
# are DERIVED from `Owned` rather than listed beside it (#295), so this module
# needs the real values, not just their types. `owned` is pure stdlib itself,
# and `tag_history` — the sibling that describes itself as "pure functions over
# values, like `compare`" — already imports it the same way.
from .formats.owned import ALBUM_FIELDS, ALBUM_WIDE, LABELS, TRACK_FIELDS, Owned, is_absent

# This only averages already-read stream values; comparison never opens files.
from .formats.quality import average

if TYPE_CHECKING:
    # Keep the file-reading and artwork APIs out of comparison. The mark
    # is decided there — an artwork fact, rendered in the tracklist (#404) — and
    # only travels through here on the row it belongs to.
    from .artwork import TrackMark
    from .formats.types import TagSet, TrackTags

    #: One present, readable track as the column rules see it (#309): the file's
    #: tags beside the MusicBrainz track it was paired with. The MusicBrainz half
    #: is None for a video track (#226) and throughout the disk-only view (#228)
    #: — both cases where there is nothing to compare against, rather than a
    #: comparison that found nothing.
    _Present = tuple[TrackTags, "MBTrack | None"]

# Emphasis is dropped only when a change is BOTH large and scattered. Size alone
# is the wrong test: "2019" -> "2019-03-15" changes 60% of the characters and is
# precisely the case worth marking, while "Kaskade" -> "Rainbow Connection"
# changes a similar proportion across half a dozen fragments and is unreadable.
# What makes it confetti is fragmentation, so both conditions must hold.
MAX_EMPHASIS_RATIO = 0.34
MAX_CHANGED_RUNS = 2

# Changed runs closer together than this are merged. Character-level diffing of
# "Galán | Spieth" against "Galán, Spieth" otherwise yields a scatter of
# one-character fragments that reads worse than the difference it marks.
_MERGE_GAP = 3

# Per-track length tolerance. Anything within this is "close enough" — small
# encoder differences, gapless playback edits, a fade trimmed differently.
#
# Lives HERE, in the pure module, and is imported by `match`: the matcher uses
# it to decide whether a release fits the files at all, and the tracklist
# comparison uses it to decide whether a length is worth showing as a
# difference. Two constants would let the album page report a track as differing
# from the very release Harmonist accepted as an exact match — the page
# contradicting a decision Harmonist has already made and acted on.
LENGTH_TOLERANCE_MS = 4000


class Agreement(StrEnum):
    """What the comparison found for one field."""

    MATCHES = "matches"
    DIFFERS = "differs"
    #: Absent from the files, present on MusicBrainz (label, catalogue number).
    #: Drawn as MusicBrainz's value after a placeholder for the files' missing
    #: one (#1103). It is not a conflict and must not be dressed as one.
    ONLY_MB = "only_mb"
    #: On disk with no MusicBrainz counterpart — the comment carrying the
    #: Bandcamp URL, and eventually arbitrary tags. MusicBrainz has no opinion,
    #: so offering a comparison would invent a difference.
    ONLY_DISK = "only_disk"
    #: Harmonist could not read the file(s) (#112). NOT the same as "no value":
    #: an unreadable file reported as untagged is how a failing disk gets an
    #: album re-tagged.
    UNREADABLE = "unreadable"


class Kind(StrEnum):
    """How the field wants to be shown. Long text stacks (both values flush
    left, one above the other); short scalars sit inline with an arrow."""

    TEXT = "text"
    SCALAR = "scalar"


@dataclass(frozen=True)
class Run:
    """A slice of a value, flagged as differing or not — for in-value emphasis."""

    text: str
    changed: bool


@dataclass(frozen=True)
class Consensus:
    """What the album's tracks say about one field.

    `value` is None when the tracks disagree with no majority; `outliers` names
    the files that don't carry `value`, so the UI can show them on demand
    without re-reading anything.
    """

    value: str | None
    agreeing: int
    total: int
    outliers: tuple[tuple[str, str | None], ...] = ()
    #: How many distinct non-empty values the tracks carry. Load-bearing: it is
    #: the only thing separating "no track has this field" (0 — the field is
    #: simply absent) from "the tracks disagree with no majority" (2+ on a tie).
    #: Both leave `value` None, and treating them the same would report an
    #: untagged album as inconsistent.
    distinct: int = 0
    #: Whether this field is a flag, whose absence is the value "No" rather than
    #: a gap (#383). Load-bearing for `odd_summary` alone: every track carries
    #: one of the two spellings, so none of them is missing anything.
    flag: bool = False

    @property
    def is_unanimous(self) -> bool:
        return self.total > 0 and self.agreeing == self.total

    @property
    def missing_count(self) -> int:
        """Outliers that carry no value at all, as opposed to a different one.

        The distinction the old `title=` tooltip couldn't express: it rendered
        both as a filename followed by a dash, so "this track says Ambient too,
        just spelled differently" and "this track has no genre" looked alike.
        """
        return sum(1 for _, value in self.outliers if value is None)

    @property
    def odd_summary(self) -> str:
        """What the pill says: the finding, not a ratio (#164).

        "6 of 7" states arithmetic and leaves the reader to work out both what
        was counted and what is wrong with it — and, sitting under a note about
        matching MusicBrainz, invites them to read it as a second opinion on
        that. Naming the anomaly can't be misread the same way.

        Absence and disagreement get different words because they need
        different fixes: a missing tag is filled in, a differing one is
        reconciled.

        A flag has neither problem, so it gets neither word. Its outliers are
        not missing a tag — they carry the other spelling of it — and counting
        them says nothing a reader wants: what they want is how far the tag
        actually spread, which is the count of tracks carrying it (#383).
        """
        if self.flag:
            return f"on {self.agreeing} of {self.total} tracks"
        odd = len(self.outliers)
        one = odd == 1
        tracks = "track" if one else "tracks"
        if self.missing_count == odd:
            return f"missing on {odd} {tracks}"
        # The verb agrees with the count too, not just the noun — "1 track
        # differ" is the kind of thing a plural helper produces when only the
        # noun is asked about.
        if self.missing_count:
            return f"{odd} {tracks} {'differs or is' if one else 'differ or are'} missing"
        return f"{odd} {tracks} {'differs' if one else 'differ'}"


@dataclass(frozen=True)
class FieldComparison:
    """One row of the album's tag comparison."""

    label: str
    kind: Kind
    agreement: Agreement
    disk: str | None = None
    mb: str | None = None
    #: Empty unless the difference is small enough to mark in place — see
    #: MAX_EMPHASIS_RATIO. Callers render plain text when these are empty.
    disk_runs: tuple[Run, ...] = ()
    mb_runs: tuple[Run, ...] = ()
    consensus: Consensus | None = None
    #: Whether MusicBrainz has a counterpart for this field at all. False for a
    #: track's length, which MusicBrainz has but a re-tag never writes; every
    #: album row has one since Genre left the panel (#224).
    #:
    #: NOT derivable from `agreement`: a field with no MB counterpart lands in
    #: ONLY_DISK, but so does a comparable field MusicBrainz happens to have no
    #: value for — an album whose barcode MB doesn't know. Treating those the
    #: same is what let "All 9 fields match MusicBrainz" count two fields
    #: MusicBrainz was never asked about (#164).
    comparable: bool = True
    #: The MusicBrainz entity this row's value(s) identify — "artist",
    #: "release-group" — or None for an ordinary row (#298). Both the mark that
    #: the value is a set of MBIDs rather than something to read, and the path
    #: segment their links need.
    #:
    #: The NAME each id stands for is deliberately not here. It comes from the
    #: release payload, which this module never sees, and it exists only for the
    #: ids MusicBrainz just told us about — an id on disk that MB has moved away
    #: from has no name to give. That asymmetry is load-bearing: it is what stops
    #: a differing row rendering two identical names and reading as a match.
    entity: str | None = None
    #: Whether this row's values are artist CREDIT phrases, so each may be drawn
    #: as the named artists it is built from (#309) — see `_CREDITED`. A property
    #: of the FIELD, like `entity`: the two strings being compared cannot say
    #: whether they are a credit or an album title that reads like one.
    credit: bool = False
    #: Whether this row is a FLAG, whose two values are the tag's presence and
    #: its absence (#383) — see `_FLAGS`. A property of the field, like the two
    #: above: "Yes" and "No" are ordinary strings by the time they get here, and
    #: nothing about them says one of them is written by deleting the tag. The
    #: page says so, on a differing row, because a user watching a re-tag remove
    #: a tag deserves to know it is recording *false* rather than discarding
    #: what they had.
    flag: bool = False
    #: Which field this row IS — the `Owned` value. `label` is prose and free to
    #: be reworded; this is the identity, and it is what lets the page hang a
    #: per-field annotation off one row without matching on its wording (#329).
    #:
    #: The annotation itself is deliberately not here, for the reason the NAME
    #: behind an id isn't: it comes from the release payload, which this module
    #: never sees. This is the join key, not the data.
    key: str | None = None

    @property
    def differs(self) -> bool:
        """Whether this row is something the user should look at.

        **An uncomparable field is never a finding, whatever its agreement**
        (#550). What `comparable` stands for throughout is "a field Harmonist
        writes from MusicBrainz", and a field it does not write has no action
        behind it — so a difference in one can be stated, but never asked about.
        Length is the field that makes this bite: nothing writes a duration into
        a file, so eight rows of length differences were eight findings with no
        way out, under an **Apply updates** button whose re-tag moved not one of
        them. See `advisory` for what the page does with them instead.

        The rule below is the same rule read the other way round, and the one
        this used to be: ONLY_DISK is a finding when the field is COMPARABLE and
        silent when it is not (#340). The two cases look identical in the
        agreement alone, and `comparable` is the only thing that tells them
        apart:

        * Harmonist doesn't write the field — a track's length today, and the
          genre and the recovered Bandcamp URL in `comment` when the panel
          still showed them (#224, #634). Nothing is pending; a re-tag
          preserves them. Calling the comment a finding would have put every
          adopted album permanently in the Inbox over a URL Harmonist put there
          itself, which is the case the blanket exclusion was written for.
        * MusicBrainz has a counterpart and simply no value — a barcode it does
          not know. **A re-tag deletes that**, so it is exactly the kind of
          pending change this table exists to state. Excluding it left the page
          saying "1 of 18 tags differ" about an album the update flag had
          flagged for two others, because `owned.diff` counts `'X' -> None` and
          this did not.
        """
        if not self.comparable:
            return False
        if self.agreement is Agreement.ONLY_DISK:
            return True
        return self.agreement in (
            Agreement.DIFFERS,
            Agreement.ONLY_MB,
            Agreement.UNREADABLE,
        )

    @property
    def advisory(self) -> bool:
        """A real difference that no action can clear — shown, never marked.

        The other half of `differs` for an uncomparable field: MusicBrainz holds
        a value, it disagrees with the file's, and neither a re-tag nor anything
        else on the page will reconcile them. Length is the only field that
        reaches this today, and it is worth showing — a whole release skewed one
        way says "a different master than MusicBrainz describes", which is
        evidence the user deserves even though it is not a task.

        Scoped to DIFFERS deliberately, rather than to "uncomparable and has an
        `mb`". An UNREADABLE row's fields all carry MusicBrainz's values and all
        belong on its MusicBrainz line, including its length; excusing them here
        would blank a cell that is the only thing that line has to say.
        """
        return self.agreement is Agreement.DIFFERS and not self.comparable


def consensus(values: Sequence[tuple[str, str | None]]) -> Consensus:
    """What most tracks say for one field, from `(file_name, value)` pairs, in
    track order.

    On a tie — a 4/4 split, with no most-common value — **the first track with a
    value wins**. Deliberately a rule that fits in one sentence: "when your
    tracks disagree evenly, Harmonist shows what track 1 says." The count beside
    it (`4 of 8`) already tells the user this isn't the album's settled answer
    and the outliers are one hover away, so an arbitrary-looking pick is less
    confusing than a field that refuses to show anything at all.

    Tracks with no value are counted in `total` but can't win: a field present
    on six of eight tracks is "what the album says", with two outliers, not a
    field with no value. `value` is None only when NO track has one.
    """
    total = len(values)
    if total == 0:
        return Consensus(value=None, agreeing=0, total=0)
    counts = Counter(v for _, v in values if v is not None)
    if not counts:
        return Consensus(value=None, agreeing=0, total=total, distinct=0)
    ranked = counts.most_common()
    top_count = ranked[0][1]
    tied = [v for v, c in ranked if c == top_count]
    if len(tied) > 1:
        # Tie broken by track order: the first track carrying one of the joint-
        # winning values. `Counter.most_common` orders ties by first insertion,
        # which is close but not the same thing — it ranks by first *occurrence
        # of that value*, which coincides here only because we scan in order.
        # Being explicit costs a line and means the rule is the documented one.
        winner = next(v for _, v in values if v in tied)
    else:
        winner = ranked[0][0]
    top_count = counts[winner]
    outliers = tuple((name, v) for name, v in values if v != winner)
    return Consensus(
        value=winner, agreeing=top_count, total=total, outliers=outliers, distinct=len(counts)
    )


def diff_runs(a: str, b: str) -> tuple[tuple[Run, ...], tuple[Run, ...]]:
    """Split two values into runs, marking what differs between them.

    Returns empty tuples when the change is too large to mark usefully — the
    caller then renders both values plain. Character-level, because the
    differences worth marking here are punctuation and separators that a
    word-level diff would swallow whole ("2019" vs "2019-03-15" marks exactly
    "-03-15").
    """
    if a == b:
        return (), ()
    matcher = SequenceMatcher(None, a, b, autojunk=False)
    opcodes = matcher.get_opcodes()
    edits = [op for op in opcodes if op[0] != "equal"]
    changed = sum(max(i2 - i1, j2 - j1) for _, i1, i2, j1, j2 in edits)
    if len(edits) > MAX_CHANGED_RUNS and changed > max(len(a), len(b)) * MAX_EMPHASIS_RATIO:
        return (), ()
    a_runs: list[Run] = []
    b_runs: list[Run] = []
    for tag, i1, i2, j1, j2 in opcodes:
        equal = tag == "equal"
        if i2 > i1:
            a_runs.append(Run(a[i1:i2], not equal))
        if j2 > j1:
            b_runs.append(Run(b[j1:j2], not equal))
    return _merge(a_runs), _merge(b_runs)


def _merge(runs: list[Run]) -> tuple[Run, ...]:
    """Fold short unchanged gaps into the surrounding change, then join
    neighbours that ended up with the same flag."""
    for i in range(1, len(runs) - 1):
        bridges_a_change = runs[i - 1].changed and runs[i + 1].changed
        if not runs[i].changed and len(runs[i].text) < _MERGE_GAP and bridges_a_change:
            runs[i] = Run(runs[i].text, True)
    out: list[Run] = []
    for run in runs:
        if out and out[-1].changed == run.changed:
            out[-1] = Run(out[-1].text + run.text, run.changed)
        else:
            out.append(run)
    return tuple(out)


def compare_value(
    label: str,
    *,
    kind: Kind = Kind.TEXT,
    disk: str | None = None,
    mb: str | None = None,
    unreadable: bool = False,
    tracks: Consensus | None = None,
    also_matches: _Accepted = (),
) -> FieldComparison:
    """Compare one on-disk value against one MusicBrainz value.

    The core of the model. A per-track field has exactly one on-disk value, so
    this is what the tracklist uses directly; `compare_field` wraps it for the
    album panel, where the on-disk value is a consensus across the tracks.

    `also_matches` holds the other on-disk spellings that count as agreement —
    exact strings, never patterns. It exists because a field can have more than
    one correct form on disk, and two fields do:

    * an album title with the release disambiguation appended, which Picard
      writes when told to and which is the same album (#283);
    * any release country THIS release names, since Picard writes whichever of
      them `preferred_release_countries` matches while MusicBrainz's scalar
      `country` is only the first (#346).

    A set rather than one string because of the second: a release is issued in
    as many countries as it is issued in. Spelled as a union of concrete
    containers rather than `Collection[str]`, deliberately: `str` satisfies
    `Collection[str]`, so a future `also_matches="DE"` would type-check and
    quietly become a SUBSTRING test — the shape of bug this repo keeps paying
    for, since it works on the value that prompted it.

    This module stays deliberately free of runtime imports, so it is told the
    accepted spellings rather than deriving them; what makes a second spelling
    legitimate is MusicBrainz's business, and `models.title_with_disambiguation`
    and `tagger.release_events` are where that knowledge lives.
    """
    if unreadable:
        return FieldComparison(label, kind, Agreement.UNREADABLE, mb=mb, consensus=tracks)
    if disk is None and mb is None:
        return FieldComparison(label, kind, Agreement.MATCHES, consensus=tracks)
    if disk is None:
        return FieldComparison(label, kind, Agreement.ONLY_MB, mb=mb, consensus=tracks)
    if mb is None:
        return FieldComparison(label, kind, Agreement.ONLY_DISK, disk=disk, consensus=tracks)
    if disk == mb or disk in also_matches:
        return FieldComparison(label, kind, Agreement.MATCHES, disk=disk, mb=mb, consensus=tracks)
    disk_runs, mb_runs = diff_runs(disk, mb)
    return FieldComparison(
        label,
        kind,
        Agreement.DIFFERS,
        disk=disk,
        mb=mb,
        disk_runs=disk_runs,
        mb_runs=mb_runs,
        consensus=tracks,
    )


def compare_field(
    label: str,
    *,
    kind: Kind = Kind.TEXT,
    disk: Consensus | None = None,
    mb: str | None = None,
    unreadable: bool = False,
    also_matches: _Accepted = (),
) -> FieldComparison:
    """Build one row of the ALBUM panel.

    `disk` is a `Consensus` rather than a bare value so the row can report both
    what the album says and how united it is about it.

    A consensus `value` is None only when no track carries the field at all — a
    tie is resolved in `consensus`, so uneven tagging never suppresses the row.
    How united the tracks are travels alongside for the UI to annotate; it
    doesn't change which comparison is made.
    """
    return compare_value(
        label,
        kind=kind,
        disk=disk.value if disk else None,
        mb=mb,
        unreadable=unreadable,
        tracks=disk,
        also_matches=also_matches,
    )


#: Which owned fields want the stacked (TEXT) treatment rather than an inline
#: arrow. Prose and identifiers stack because they are long; everything else is
#: short enough to sit on one line. Total over `Owned` — a field added later
#: without an entry fails the test beside `SCOPE`'s, rather than silently
#: rendering as a scalar.
_KINDS: dict[str, Kind] = {
    Owned.MB_ALBUM_ID: Kind.TEXT,
    Owned.ALBUM: Kind.TEXT,
    Owned.ALBUM_ARTIST: Kind.TEXT,
    Owned.ALBUM_ARTIST_SORT: Kind.TEXT,
    Owned.ALBUM_ARTISTS: Kind.TEXT,
    Owned.MB_ALBUM_ARTIST_IDS: Kind.TEXT,
    Owned.MB_RELEASE_GROUP_ID: Kind.TEXT,
    Owned.MB_ALBUM_TYPE: Kind.SCALAR,
    Owned.MB_ALBUM_STATUS: Kind.SCALAR,
    Owned.MB_ALBUM_COUNTRY: Kind.SCALAR,
    Owned.COMPILATION: Kind.SCALAR,
    Owned.DATE: Kind.SCALAR,
    Owned.ORIGINAL_DATE: Kind.SCALAR,
    Owned.SCRIPT: Kind.SCALAR,
    Owned.LABEL: Kind.TEXT,
    # TEXT since #334: a release can name several catalogue numbers, and a
    # joined pair stacks better than it fits beside an arrow.
    Owned.CATALOG_NUMBER: Kind.TEXT,
    Owned.BARCODE: Kind.SCALAR,
    Owned.ASIN: Kind.SCALAR,
    Owned.DISC_TOTAL: Kind.SCALAR,
    Owned.TITLE: Kind.TEXT,
    Owned.ARTIST: Kind.TEXT,
    Owned.ARTIST_SORT: Kind.TEXT,
    Owned.ARTISTS: Kind.TEXT,
    Owned.TRACK_NUM: Kind.SCALAR,
    Owned.TRACK_TOTAL: Kind.SCALAR,
    Owned.DISC_NUM: Kind.SCALAR,
    Owned.DISC_SUBTITLE: Kind.TEXT,
    Owned.MEDIA: Kind.SCALAR,
    Owned.MB_TRACK_ID: Kind.TEXT,
    Owned.MB_RELEASE_TRACK_ID: Kind.TEXT,
    Owned.MB_ARTIST_IDS: Kind.TEXT,
    Owned.ISRCS: Kind.TEXT,
    Owned.WORKS: Kind.TEXT,
    Owned.MB_WORK_IDS: Kind.TEXT,
    Owned.COMPOSERS: Kind.TEXT,
    Owned.COMPOSER_SORT: Kind.TEXT,
    Owned.MB_COMPOSER_IDS: Kind.TEXT,
    Owned.LYRICISTS: Kind.TEXT,
    Owned.WRITERS: Kind.TEXT,
}

#: No rows the panel shows without comparing. There used to be two, for tags
#: Harmonist does not write (#164), and both have gone:
#:
#: * **The comment** moved to the page's Additional info (#634). It answers a
#:   different question — not "does this match MusicBrainz" but "where did these
#:   files come from" — and sits there with the other tags that answer that one.
#: * **Genre** was dropped (#224). `RELEASE_INCLUDES` does not request `genres`,
#:   so there was never anything to compare it against, and all the row could
#:   report was the user's own files disagreeing about a tag nothing here will
#:   change. Writing one is #12; when that lands genre becomes owned and joins
#:   the table below on its own, because the table is derived rather than listed.


def _disk_value(tags: TrackTags, key: str) -> str | None:
    """One field's value as this file carries it, as a display string.

    Owned fields come from the `owned` snapshot `read_tags` took off the handle
    it already had open (#295), which is why widening this panel to thirty
    fields costs no extra file reads. A field that isn't owned falls back to
    its named attribute.

    Lists join with "; " and numbers stringify, matching how the same values are
    rendered in a History entry — the panel and the record must not describe one
    tag two ways. Whatever `owned.is_absent` calls absent collapses to None, the
    way `owned.values_differ` treats it, so a field the tagger considers unset
    never renders as a difference against MusicBrainz having nothing either.
    """
    return _as_display(tags.owned[key] if key in tags.owned else getattr(tags, key, None))


def _as_display(raw: object) -> str | None:
    """A raw owned value as the page shows it, or None when it counts as absent.

    Shared by both sides of every row so the disk and MusicBrainz halves are
    formatted by the same code. When they were two expressions they were free to
    disagree, and a list joined one way here and another way there would render
    as a difference in a field that matched.
    """
    if is_absent(raw):
        return None
    if isinstance(raw, (list, tuple)):
        return "; ".join(str(v) for v in raw)
    return str(raw)


def _and_list(labels: Sequence[str]) -> str:
    """`["a"]` → "a", `["a", "b"]` → "a and b", `["a", "b", "c"]` → "a, b and c".

    Both callers NAME the tags they are talking about rather than counting them,
    for the reason #112 gives: a reader told "2 tags differ" under a band of
    eight rows still has to go and find which two. Callers guard the empty case
    themselves — there is no sentence to build without a label in it.
    """
    return labels[0] if len(labels) == 1 else f"{', '.join(labels[:-1])} and {labels[-1]}"


def _rows(fields: Sequence[Owned]) -> tuple[tuple[str, str, str | None, Kind], ...]:
    """`(label, disk key, mb attr, kind)` for each owned field, in the given order."""
    return tuple((LABELS[f], f.value, f.value, _KINDS[f]) for f in fields)


#: The one album-scoped tag the panel does NOT show (#298).
#:
#: `mb_album_id` is the release the sidecar names, and this comparison is fetched
#: BY that id — so it matches on every album in the library except one case, and
#: the album header already shows and links the release above. What it bought for
#: that permanent row was nineteen hex characters in a panel whose job is to be
#: scannable.
#:
#: The case it can differ in is a MusicBrainz merge: the fetch redirects and
#: returns a different `id` than the one asked for. That is real, and it is not
#: dropped — it is said as a finding of its own, an album-level statement about
#: the identity rather than a row among the tags (#361, `_mb_merged.html`), which is
#: also why `PANEL_FIELDS` names this field even though no row derives it. #268
#: owns the merge itself.
#:
#: An exception to "derived, not listed" below, and the only one. It is written
#: as a set to subtract rather than by hand-listing the survivors, so a field
#: added to `Owned` still arrives in the panel on the day it exists.
_NOT_COMPARED: frozenset[Owned] = frozenset({Owned.MB_ALBUM_ID})


#: The order the panel shows its rows in (#307).
#:
#: The grid fills row-major, two label/value pairs per row (#295), so this
#: sequence decides which COLUMN each field lands in — and `Owned` order, which
#: the panel used until now, was never chosen for that. It put the artist fields
#: in both columns and the release fields in both, so reading down either one
#: gave three subjects interleaved: Album, Album artist sort, Release group,
#: Release status.
#:
#: Paired up here instead: the release block down one column, the artist block
#: down the other, and then the pairs that belong together side by side — Date
#: with Original date, Label with Cat. no., Barcode with ASIN.
#:
#: **A sort key, not a replacement.** `_ALBUM_FIELDS` is derived rather than
#: listed precisely so a field added to `Owned` is compared from the day it
#: exists (#295), and a second hand-written list is exactly what let the panel
#: omit twenty-one fields. So a field missing from here sorts to the END and is
#: still shown; it never disappears. `test_display_order_cannot_drop_a_field`
#: holds that.
#:
#: Below 60rem the panel is one column and this sequence is what it reads top to
#: bottom, where the interleaving is the other way round: Album, Album artist,
#: Release group, Album artist sort. Accepted deliberately — one order cannot be
#: grouped for one column and for two, and the wide layout is the one being read
#: on the machine someone tags from.
_DISPLAY_ORDER: tuple[Owned, ...] = (
    # Row 1-4: what the release IS, beside who it is BY. `album_artists` sits
    # directly under the singular phrase it unjoins (#322), and `compilation`
    # (#323) under the release facts it belongs with — it is set from the
    # release artist, so it faces that artist's ids across the row.
    Owned.ALBUM,
    Owned.ALBUM_ARTIST,
    Owned.MB_RELEASE_GROUP_ID,
    Owned.ALBUM_ARTISTS,
    Owned.MB_ALBUM_TYPE,
    Owned.ALBUM_ARTIST_SORT,
    Owned.COMPILATION,
    Owned.MB_ALBUM_ARTIST_IDS,
    # Row 5-6: which edition, and when.
    Owned.MB_ALBUM_STATUS,
    Owned.MB_ALBUM_COUNTRY,
    Owned.DATE,
    Owned.ORIGINAL_DATE,
    # Row 7-9: the release's paperwork.
    Owned.LABEL,
    Owned.CATALOG_NUMBER,
    Owned.BARCODE,
    Owned.ASIN,
    Owned.DISC_TOTAL,
    Owned.SCRIPT,
)


def _in_display_order(fields: Sequence[Owned]) -> list[Owned]:
    """`fields` sorted by `_DISPLAY_ORDER`, with anything unlisted at the end.

    Stable, so unlisted fields keep their `Owned` order among themselves — a
    field added to `Owned` and forgotten here appears in the panel, at the
    bottom, rather than vanishing from it.
    """
    last = len(_DISPLAY_ORDER)
    order = {f: i for i, f in enumerate(_DISPLAY_ORDER)}
    return sorted(fields, key=lambda f: order.get(f, last))


#: The album panel's rows: every album-scoped tag Harmonist writes bar the one
#: above, in the display order above, and nothing else (#224).
#:
#: **Derived, not listed.** It used to be a hand-written tuple of nine, and the
#: gap between it and `Owned` grew to twenty-one fields without anyone noticing
#: — so an album whose release had gained an `original_date` differed on disk
#: while this panel reported every field matching, and its "N of M fields
#: differ" count measured a denominator that had nothing to do with what a
#: re-tag would write (#295). Deriving it means a field added to `Owned` is
#: compared from the day it exists.
_ALBUM_FIELDS: tuple[tuple[str, str, str | None, Kind], ...] = _rows(
    _in_display_order([f for f in ALBUM_FIELDS if f not in _NOT_COMPARED])
)

#: The disk keys of the album fields a file left unassigned is written.
_ALBUM_WIDE: frozenset[str] = frozenset(f.value for f in ALBUM_WIDE)


#: The one album field with a second legitimate on-disk spelling the PANEL
#: accepts — see `album_fields`. Named rather than inlined so the special case
#: is visible from the table above rather than buried in the loop.
#:
#: The album title used to be a second entry here and is deliberately not any
#: more (#547). See `album_fields` for why the two parted company.
_MULTI_VALUED_FIELD = Owned.MB_ALBUM_COUNTRY.value

#: The accepted-spellings container — see `compare_value`. Concrete types, never
#: `Collection[str]`, so a bare string cannot be passed by mistake.
type _Accepted = frozenset[str] | tuple[str, ...]


def _accepted(disk_attr: str, accepted_countries: _Accepted) -> _Accepted:
    """The other on-disk values that count as agreement on this row.

    Empty for every row but one, and that is the point: a tolerance wide enough
    to apply generally would stop the panel reporting real drift. See
    `album_fields` for what makes this one legitimate.
    """
    if disk_attr == _MULTI_VALUED_FIELD:
        return accepted_countries
    return ()


#: Which MusicBrainz entity each id-carrying row points at, which is both what
#: makes a row linkable and the path segment its URL needs (#298).
#:
#: The per-track ids joined this table in #309. They were deliberately left out
#: when it was written, on the grounds that nothing rendered them through a
#: `FieldComparison` and an entry would be a claim with no reader — which was
#: true right up until the tracklist started giving them columns. They are read
#: through `_track_list.html` now, and a column of raw hex is exactly the wall
#: #298 removed from the panel.
_ENTITY: dict[str, str] = {
    Owned.MB_ALBUM_ARTIST_IDS: "artist",
    Owned.MB_RELEASE_GROUP_ID: "release-group",
    Owned.MB_ARTIST_IDS: "artist",
    Owned.MB_TRACK_ID: "recording",
    # MusicBrainz has no page of its own for a release track; /track/<id>
    # resolves to the release at that track's position, which is the thing a
    # reader following this link is actually asking to see.
    Owned.MB_RELEASE_TRACK_ID: "track",
    Owned.MB_WORK_IDS: "work",
    Owned.MB_COMPOSER_IDS: "artist",
}


#: The fields whose value is an artist CREDIT — a phrase MusicBrainz assembles
#: from named artists and the words between them (#309).
#:
#: The mark that a value may be rendered as its parts: the page looks the value
#: up in the credits `tagger.artist_credits` built and, on an exact hit, draws
#: each artist as a link joined by MusicBrainz's own " feat. " / " & " / ", ".
#: A miss renders the flat string, which is what a tag that has drifted from
#: MusicBrainz gets — and what every disk value gets on a field where the two
#: disagree, since the file carries no structure to recover.
#:
#: Scoped to these rather than applied to any value that happens to match a
#: credit phrase: an album named after its artist would otherwise turn its Album
#: row into an artist link.
#:
#: The four relationship credits are here since #863, which is what lets their
#: columns stand in for the ids beside them: a work or a composer drawn as a
#: link to its MusicBrainz page shows the id a re-tag writes. Lyricists and
#: writers have no id tag, and are linked for the same reading.
_CREDITED: frozenset[str] = frozenset(
    {
        Owned.ALBUM_ARTIST,
        Owned.ARTIST,
        Owned.WORKS,
        Owned.COMPOSERS,
        Owned.LYRICISTS,
        Owned.WRITERS,
    }
)


#: The fields whose ABSENCE is a value rather than a gap (#383).
#:
#: `compilation` is written only when true — "not a compilation" IS the missing
#: tag, and `owned.as_flag` deliberately never returns False (#323). Everywhere
#: else in this module an absent value means "nobody said", so the generic
#: reading makes the panel state something false: that MusicBrainz has no
#: opinion, when it has a definite one — this release is not credited to Various
#: Artists — that it happens to spell by omission. The row then lands in
#: ONLY_DISK and renders like a match, while the headline counts it among the
#: differences, and a stray `cpil` XLD wrote on a bonus disc goes unexplained.
#:
#: Named as a table, beside `_ENTITY` and `_CREDITED`, for the reason they are:
#: which fields are flags is a property of the FIELDS, and by the time a value
#: reaches `compare_field` it is a string like any other. `compilation` is the
#: only member today and the only owned field read through `as_flag`; a second
#: one joins by being added here, not by teaching the comparison a new rule.
_FLAGS: frozenset[str] = frozenset({Owned.COMPILATION})

#: How a flag's two states are spelled ON THE PAGE. Prose rather than `True` /
#: `False`, because both halves of the row are read as English by someone
#: deciding whether to press Re-tag — and never as the empty string, which is
#: what would put the row back in ONLY_DISK.
#:
#: `_tag_comparison.html` names the "No" spelling in the note under a differing
#: flag row, so these two are prose the page depends on rather than internal
#: tokens: reword one and the sentence there has to follow.
FLAG_YES = "Yes"
FLAG_NO = "No"


def flag_consensus(values: Sequence[tuple[str, str | None]]) -> Consensus:
    """What the album says about one flag, from raw `(file_name, value)` pairs.

    **Presence anywhere wins**, where `consensus` takes the majority. A flag is
    a claim about the album, and players read it off each file: four files out
    of eleven carrying `cpil` is an album claiming to be a compilation on four
    of its tracks, not an album that isn't one. The majority rule would answer
    "No" here, agree with MusicBrainz, and drop the row out of the findings
    entirely — leaving the panel silent about four tags a re-tag deletes, which
    is exactly the hole #340 closed for the fields MusicBrainz has no value for.

    Outliers carry the OTHER spelling rather than None, so `missing_count` is 0
    and nothing about this field is ever reported as missing.
    """
    total = len(values)
    if total == 0:
        return Consensus(value=None, agreeing=0, total=0, flag=True)
    spelt = [(name, FLAG_YES if value is not None else FLAG_NO) for name, value in values]
    winner = FLAG_YES if any(v == FLAG_YES for _, v in spelt) else FLAG_NO
    return Consensus(
        value=winner,
        agreeing=sum(1 for _, v in spelt if v == winner),
        total=total,
        outliers=tuple((name, v) for name, v in spelt if v != winner),
        distinct=len({v for _, v in spelt}),
        flag=True,
    )


def album_fields(
    tracks: Sequence[tuple[str, TrackTags]],
    mb: TagSet | None,
    *,
    accepted_countries: _Accepted = (),
) -> tuple[FieldComparison, ...]:
    """Compare an album's per-track tags against what tagging would write.

    `tracks` is `(file_name, tags)` in track order — per-track rather than a
    single album value because the tracks are what actually exist, and their
    agreement is itself information.

    `mb` is any one track's TagSet: every field here is album-level, so they're
    identical across tracks. None when there's no MusicBrainz release to compare
    against, which leaves every field ONLY_DISK rather than pretending MB
    disagrees.

    `accepted_countries` is every country that counts as agreement on the
    Country row (#346): the ones the release names, from
    `tagger.release_events`, of which MusicBrainz's scalar `country` is only the
    first. Picard writes whichever one `preferred_release_countries` matches, so
    a library tagged that way carries a code that is every bit as true of the
    release. It is the only row with a legitimate second form.

    **The Album row used to have one too, and no longer does** (#547). The two
    cases looked identical and are not, and what separates them is whether the
    user can do anything about it:

    * A second release country is unresolvable. Harmonist has no
      `preferred_release_countries` setting, so reporting it would put a row on
      the page that the reader can only silence by accepting MusicBrainz's
      answer — noise, permanently, on every Picard-tagged multi-country album.
    * A disambiguated album title is resolvable, since #544. Tick the transform
      and the two spellings agree and the row goes quiet for the right reason;
      leave it off and a re-tag really will rewrite the title, which is a thing
      worth being told. Accepting it here told nobody, and — because
      `compare.advisory` is what puts the **Apply updates** button on the page —
      left the user with a change they wanted and no control that offered it.

    That is also what makes this panel's question the honest one: not "do my
    files match MusicBrainz" in the abstract, but "do my files match what
    Harmonist would write from this release" (see `tagger.tagsets_for`). Under a
    transform, a plain title does not.

    The **flag** stays tolerant either way — `gardener._countable` skips both,
    so neither is an update to take and neither reaches the Inbox. Panel and
    flag answer different questions, which is the whole of #545's design.
    """
    unreadable = all(t.unreadable for _, t in tracks) if tracks else False
    release_id = mb.mb_album_id if mb is not None else None
    out: list[FieldComparison] = []
    for label, disk_attr, mb_attr, kind in _ALBUM_FIELDS:
        # Unreadable files contribute no value — they'd otherwise vote "absent"
        # and drag a field to ONLY_MB, reporting a tag as missing when the truth
        # is that Harmonist couldn't look (#112).
        #
        # Nor does a file left unassigned, for a field it is never written
        # (#1004): its vote would be a "missing on 1 track" no re-tag clears,
        # which is why a video has none either (#226).
        values = [
            (name, _disk_value(t, disk_attr))
            for name, t in tracks
            if not t.unreadable
            and not (disk_attr not in _ALBUM_WIDE and left_unassigned(t, release_id))
        ]
        mb_value = _as_display(getattr(mb, mb_attr)) if (mb is not None and mb_attr) else None
        # A flag's absence is a value, but only where there is a MusicBrainz
        # answer to hold it against (#383). The disk-only view (#228) makes no
        # claim about what a missing tag means — there is nothing to compare, so
        # nothing to translate — and reading "No" into every album MusicBrainz
        # has deleted would invent an opinion out of a fetch that never happened.
        flag = disk_attr in _FLAGS and mb is not None
        row = compare_field(
            label,
            kind=kind,
            disk=flag_consensus(values) if flag else consensus(values),
            mb=(FLAG_YES if mb_value is not None else FLAG_NO) if flag else mb_value,
            unreadable=unreadable,
            also_matches=_accepted(disk_attr, accepted_countries),
        )
        # Marked here rather than threaded through `compare_value`, because THIS
        # table is where the knowledge lives: a field is comparable iff it names
        # a TagSet attribute. The comparison functions only ever see values, and
        # an absent MB value is not the same fact as an absent MB counterpart.
        # Same for the entity — which MusicBrainz thing an id names is a property
        # of the field, not of the two strings being compared.
        out.append(
            replace(
                row,
                comparable=bool(mb_attr),
                entity=_ENTITY.get(disk_attr),
                credit=disk_attr in _CREDITED,
                flag=flag,
                key=disk_attr,
            ),
        )
    return tuple(out)


@dataclass(frozen=True)
class AlbumComparison:
    """Every field of one album, plus the headline the section needs."""

    fields: tuple[FieldComparison, ...] = field(default_factory=tuple)
    #: Whether there was a MusicBrainz release to compare against at all. False
    #: for the disk-only view (#228): the tags are still shown — they never
    #: depended on MusicBrainz — but nothing here was compared, and every field
    #: lands in ONLY_DISK for want of a counterpart rather than because
    #: MusicBrainz has nothing to say about it. Without this the summary would
    #: read "All 7 fields match MusicBrainz" for a release MusicBrainz has
    #: deleted, since ONLY_DISK is deliberately not a finding.
    mb_available: bool = True

    @property
    def differing(self) -> tuple[FieldComparison, ...]:
        return tuple(f for f in self.fields if f.differs)

    @property
    def comparable(self) -> tuple[FieldComparison, ...]:
        """The fields MusicBrainz actually has an opinion on.

        Every album row is one today (#224). Genre and the comment used to be
        shown without being compared, and counting them in a sentence about
        matching MusicBrainz overstated what was checked — see
        `FieldComparison.comparable` (#164). The filter stays so a row like
        that can't quietly inflate the count again.
        """
        return tuple(f for f in self.fields if f.comparable)

    @property
    def summary(self) -> str:
        """The TAGS clause of the MusicBrainz note (#328) — see `headline`.

        A whole clause rather than a count to be glued to a label, so the two
        cases read naturally; assembling that in a template would scatter the
        wording across two files.

        It no longer names MusicBrainz. The note it sits in is the MusicBrainz
        note — it carries the hexagon — and since #328 joined this to the
        tracklist's clause in one line, saying it in both said it twice.

        It DOES say "album tags", and that word is the whole of #553 (#328 is
        why it has to be here rather than in the template). Beside the
        tracklist's clause this read "2 of 18 tags differ · All 9 tracks match",
        which contrasts tags with tracks — and they are not opposites, because a
        track's rows are tags too. The distinction the reader needs is SCOPE:
        these belong to the album, those belong to each track. One word makes
        the line say that, and it is the same word the section heading above the
        panel now uses.

        Counted over `comparable` on BOTH sides. It used to say "All 9 fields
        match MusicBrainz" for an album whose genre and comment MusicBrainz had
        never been asked about — and, with unreadable files, could reach
        "9 of 7 differ", since every field goes UNREADABLE while only seven of
        them were ever comparable.

        Assumes there was a release to compare against. `headline` answers for
        the disk-only view (#228) before reaching here, so that "nothing was
        compared" is said once for the whole note rather than twice in it.
        """
        fields = self.comparable
        n = len([f for f in fields if f.differs])
        if not fields:
            return "No album tags to compare"
        if n == 0:
            return f"All {len(fields)} album tags match"
        return f"{n} of {len(fields)} album tags differ"


# ---------------------------------------------------------------------------
# The tracklist (#135)
# ---------------------------------------------------------------------------


class TrackState(StrEnum):
    """What a row of the tracklist IS, before any field is compared.

    The album panel needs no equivalent: an album is always there. A track may
    not be, and the four cases have four different remedies — which is why they
    are four states rather than an "ok / not ok" flag.
    """

    PRESENT = "present"
    #: MusicBrainz lists the track; no file on disk carries it.
    MISSING = "missing"
    #: The file is there and would not open (#112, #126). NOT "untagged", and
    #: not "missing" either: the bytes exist, so the remedy is a re-download or
    #: a look at the disk, not a re-rip.
    UNREADABLE = "unreadable"
    #: A file with no counterpart in the MusicBrainz tracklist. Often legitimate
    #: (a bonus track MusicBrainz doesn't carry), so it is stated, not warned
    #: about.
    EXTRA = "extra"


@dataclass(frozen=True)
class MBTrack:
    """One MusicBrainz track, as the comparison needs it.

    `tags` is what tagging WOULD write for this track (a `tagger.TagSet`), so
    the comparison is against Harmonist's own output rather than a second
    reading of the release — the same guarantee `album_fields` gets, for the
    same reason.

    `length_ms` rides alongside instead of inside because a length is not a tag:
    nothing writes it to a file, and MusicBrainz doesn't always know it.
    """

    tags: TagSet
    length_ms: int | None = None


@dataclass(frozen=True)
class ComparedTrack:
    """One row of the tracklist: what state it's in, and its fields compared.

    `fields` is always the full set, in a fixed order, whatever the state — a
    missing track's fields are all ONLY_MB and an unreadable one's are all
    UNREADABLE. Uniform rows are what let the table keep its columns aligned
    instead of special-casing its own shape per row.
    """

    state: TrackState
    fields: tuple[FieldComparison, ...] = field(default_factory=tuple)
    #: Which medium of the release this track belongs to. Carried structurally
    #: rather than left encoded in the rendered "2-4" position string, so the
    #: tracklist can be GROUPED by disc (#216) instead of prefixing every row
    #: with a number the reader has to decode.
    disc: int = 1
    #: The file this row is about, for the rows that need to name it — the
    #: unreadable one especially, where "which file?" is the user's next
    #: question. None when there is no file.
    file_name: str | None = None
    #: A video file: on disk, readable, and never tagged by Harmonist (#66).
    #: The row says so, because otherwise the page shows a track that silently
    #: never takes part in anything — no comparison, no change when the album
    #: is re-tagged — and leaves the user to wonder which of those is a bug.
    video: bool = False
    #: This track's artwork, when it is not the album's (#404): its own image, or
    #: none at all. A pointer into the Artwork section below rather than a
    #: comparison — MusicBrainz has no opinion on which image a file carries, so
    #: this is never a difference and never takes the purple.
    #:
    #: On the ROW rather than looked up beside the table, because the tracklist is
    #: re-rendered by responses that build no artwork view at all (#485) and a
    #: mark that came from the view would disappear on a MusicBrainz re-read.
    art: TrackMark | None = None
    #: Whether every difference on this row's MusicBrainz line is in an
    #: identifier column, and so hidden until the reader asks for it (#319).
    #: An addition or removal told in its own cell (#1103) is not on the line,
    #: and in view it doesn't make a line of hidden cells worth showing.
    #:
    #: The MusicBrainz line has to hide with them. `shows_mb` exists to stop a
    #: row being given "an empty purple row carrying only a hexagon — a
    #: difference marked against nothing", and hiding the CELLS while leaving the
    #: line recreated exactly that, one #319 later.
    #:
    #: A display state rather than a finding, which is why it is a second flag
    #: instead of a change to `shows_mb`: there is a line worth drawing here, and
    #: it is drawn the moment the identifiers are revealed.
    mb_only_identifiers: bool = False
    #: Accepted combined audio belongs to this file, not a missing-track row.
    #: Derived from the reviewed release; no tags or sidecar values are changed.
    pregap_note: str | None = None
    pregap_length: str | None = None
    #: This track's lines for the tags that earned a column and lost to
    #: `MAX_EARNED_COLUMNS` (#863), in column order: each one the track has,
    #: matching or not, as its credits are listed (#951). A line under the row
    #: rather than cells in it, since there are no columns for them to sit in.
    overflow: tuple[FieldComparison, ...] = ()
    #: This track's credit list (#948), drawn in the Credits column (#1101): a
    #: line for each tag in `_LISTED` without a column (#1035) the track has on
    #: either side, matching or not, and a line for a companion only where it
    #: changes and its credit doesn't. Empty for a track with no file, whose
    #: row already says the whole of it.
    credits: tuple[FieldComparison, ...] = ()

    @property
    def differs(self) -> bool:
        """Whether this row is something the user should look at.

        Any state other than PRESENT counts on its own: an extra file's fields
        are all ONLY_DISK, which is deliberately not a field-level finding (it's
        how the Bandcamp comment stays quiet), but a whole track MusicBrainz has
        never heard of is one.
        """
        return self.state is not TrackState.PRESENT or any(
            f.differs for f in (*self.fields, *self.overflow, *self.credits)
        )

    @property
    def shows_mb(self) -> bool:
        """Whether there is a MusicBrainz line worth drawing beneath this row.

        Not the same as `differs`: an extra file, and an unreadable one that
        matched no MusicBrainz track, have nothing on the MusicBrainz side to
        put there. Drawing the line anyway would give them an empty purple row
        carrying only a hexagon — a difference marked against nothing.

        Nor does a track whose only differences are told in their own cells.
        """
        return any(f.differs and self.on_mb_line(f) for f in self.fields)

    def on_mb_line(self, field: FieldComparison) -> bool:
        """Whether the MusicBrainz line beneath this row draws `field`'s value.

        MusicBrainz's value wherever the row doesn't already show it: a change's
        second reading, and a missing track's every value. Not an advisory
        difference, which its own cell states (#550), nor an addition or a
        removal, told whole in its cell (#1103). Not always a difference,
        either: a missing track's length is no finding, and is drawn.

        The one answer the table has to it. The line draws these cells, and
        every other cell of a row with a line spans down beside it, so a
        column the line fills can never also be spanned.
        """
        return (
            bool(field.mb)
            and field.agreement in (Agreement.DIFFERS, Agreement.ONLY_MB, Agreement.UNREADABLE)
            and not field.advisory
            and not self.whole_in_cell(field)
        )

    def whole_in_cell(self, field: FieldComparison) -> bool:
        """Whether `field` is an addition or a removal, told in this row's own cell (#1103).

        A change has two readings, and the MusicBrainz line is where the second
        lines up under the first. An addition or a removal has one. On the
        line, a track's added work sat a row below its title while the added
        composer beside it, in the Credits cell (#1101), sat on the title's row,
        and a removal, with no MusicBrainz value to draw there, was not drawn at
        all. In its own cell it is the pair a credit is: a placeholder before
        MusicBrainz's value, or the file's value before "removed".

        Only on a track with a file. A missing track's line is what says which
        track is gone, and an extra file's values are no finding.
        """
        return (
            self.state is TrackState.PRESENT
            and field.differs
            and field.agreement in (Agreement.ONLY_MB, Agreement.ONLY_DISK)
        )


@dataclass(frozen=True)
class Medium:
    """One disc of the release, as MusicBrainz describes it.

    `title` is the medium's own name where it has one — MusicBrainz calls
    Hybrid's two discs *Wide Angle* and *Live Angle*, which is a good deal more
    use than "Disc 1" and "Disc 2" (#216). Most releases have none.
    """

    position: int
    title: str | None = None
    format: str | None = None

    @property
    def label(self) -> str:
        """ "Disc 2 — Live Angle", or plain "Disc 2" when it has no name."""
        return f"Disc {self.position} — {self.title}" if self.title else f"Disc {self.position}"


@dataclass(frozen=True)
class HeadingSlot:
    """One cell of a disc heading (#320).

    The heading lays out three of them — the disc's name, its medium, its track
    count — and the MusicBrainz line beneath repeats ONLY the ones that changed,
    each held in its own column so it sits directly under its counterpart. The
    register the track rows already use: a difference is a vertical scan, and a
    cell that agrees stays blank rather than saying the same thing twice.

    `mb` is therefore None on a slot that matches, which is not the same as a
    slot MusicBrainz has no value for — that one has nothing to restate either,
    and both correctly render as empty.
    """

    disk: str | None
    mb: str | None = None
    #: Rendered in the quiet voice the medium and the track count share, rather
    #: than as the heading's name. A property of the SLOT, so the template
    #: doesn't have to know which of the three it is drawing.
    meta: bool = False


@dataclass(frozen=True)
class DiscHeading:
    """What a disc heading states, compared against the files that make it up.

    The three tags `_MEDIUM_DERIVED` names, rolled up out of the tracklist and
    into the one place on the page that already belongs to the disc (#320).

    They are track-scoped for a real reason — `owned.Scope` explains it: they
    describe the MEDIUM, and a multi-disc release genuinely carries a different
    one per track. But that makes them per-disc CONSTANTS wearing per-track
    clothes: a column of them says "Live Angle" twenty-nine times, or worse,
    "— → Live Angle" twenty-nine times. #309's uniform-difference rule doesn't
    catch it, because across the whole album the readings aren't uniform — they
    vary by disc, which is exactly what the heading above each disc is for.

    Only built where it can state the whole truth — see `_per_disc_constant`.
    """

    position: int
    subtitle: FieldComparison
    media: FieldComparison
    track_total: FieldComparison

    @property
    def fields(self) -> tuple[FieldComparison, ...]:
        return (self.subtitle, self.media, self.track_total)

    @property
    def differs(self) -> bool:
        """Whether a MusicBrainz line is worth drawing under this heading."""
        return any(f.differs for f in self.fields)

    def _name(self, subtitle: str | None) -> str:
        """ "Disc 2 — Live Angle", or plain "Disc 2" when the disc has no name.

        The same shape `Medium.label` builds, from whichever side is being
        rendered — the heading's whole point is that the disc's NAME is the disc
        subtitle, so the two cannot be allowed to disagree about how it reads.
        """
        return f"Disc {self.position} — {subtitle}" if subtitle else f"Disc {self.position}"

    def _count(self, total: str | None) -> str | None:
        """ "16 tracks", from a track total that is a bare number on disk."""
        if total is None:
            return None
        return f"{total} track{'' if total == '1' else 's'}"

    @property
    def slots(self) -> tuple[HeadingSlot, ...]:
        """The three cells, in the order they are laid out.

        A slot's `mb` is filled only where that field differs, so the second line
        carries the change and nothing else. The name slot is the exception worth
        noting: it restates the WHOLE name rather than the subtitle alone,
        because "Disc 2" over "Disc 2 — Live Angle" is how a disc that has gained
        a name reads, and a bare "Live Angle" under a bare "Disc 2" would not.
        """
        return (
            HeadingSlot(
                self._name(self.subtitle.disk),
                self._name(self.subtitle.mb) if self.subtitle.differs else None,
            ),
            HeadingSlot(
                self.media.disk,
                self.media.mb if self.media.differs else None,
                meta=True,
            ),
            HeadingSlot(
                self._count(self.track_total.disk),
                self._count(self.track_total.mb) if self.track_total.differs else None,
                meta=True,
            ),
        )


@dataclass(frozen=True)
class DiscGroup:
    """A disc and the tracklist rows belonging to it."""

    medium: Medium
    tracks: tuple[ComparedTrack, ...]
    #: What the files say this disc is, against what MusicBrainz says (#320).
    #:
    #: None wherever there is nothing to compare, and the template then renders
    #: the heading from `medium` alone, exactly as it did before: a disc NOBODY
    #: ripped (a difference against files that do not exist has nothing to say),
    #: a disc whose files Harmonist could not read (#112 — it must not report
    #: tags it never managed to look at), the disk-only view where MusicBrainz
    #: has no opinion at all (#228), and every single-disc album, which draws no
    #: heading to roll anything up into.
    heading: DiscHeading | None = None
    #: The release has no such disc (#402) — every row here is a file whose disc
    #: number no medium answers to, and `medium` is what the FILES say it is
    #: rather than MusicBrainz's description of it.
    #:
    #: The exact mirror of `absent`, and the heading states it the way the rows
    #: below already do: "Not in MusicBrainz". Without it the disc had no
    #: heading of its own at all — its rows fell into whichever group came first
    #: and read as part of that disc, so a Blu-ray ripped into a folder of
    #: digital-download discs made *Ep1 Dust* fifteen tracks long.
    #:
    #: A disc, not a defect. Assembling one album out of two releases is #403;
    #: this says only that the release does not have this disc, which is a fact
    #: about the release and not a claim about the files.
    unknown: bool = False

    @property
    def absent(self) -> bool:
        """True when NOT ONE of this disc's tracks is on disk.

        The whole disc is missing rather than the album being short — a bonus
        DVD never ripped, a box set half copied. Worth distinguishing because
        the reading is different, and because spelling out forty-four "Not on
        disk" rows for a disc the user knowingly does not have buries the
        album's actual tracks under it.
        """
        return bool(self.tracks) and all(t.state is TrackState.MISSING for t in self.tracks)

    @property
    def summary(self) -> str:
        n = len(self.tracks)
        return f"{self.medium.format or 'Disc'}, {n} track{'s' if n != 1 else ''}"


@dataclass(frozen=True)
class TracklistComparison:
    """Every track of one album, plus the headline the section needs."""

    tracks: tuple[ComparedTrack, ...] = field(default_factory=tuple)
    #: The release's media, in position order. Empty for a caller that has none
    #: to give, in which case `discs` falls back to what the tracks say.
    media: tuple[Medium, ...] = field(default_factory=tuple)
    #: The discs the FILES claim and the release does not have (#402), described
    #: from those files — MusicBrainz has nothing to describe them with.
    #:
    #: Kept apart from `media` rather than appended to it, because `media` is
    #: what the RELEASE has and one list holding both could not tell a reader
    #: which of its entries came from where. `discs` marks a group built from
    #: one of these `unknown`, which is the whole difference.
    #:
    #: Empty whenever `media` is, and that is not an omission: a caller with no
    #: media to give has said nothing about which discs the release has, so
    #: nothing here may conclude it is missing one.
    extra_media: tuple[Medium, ...] = field(default_factory=tuple)
    # `mb_available` lived here, the tracklist half of the same flag the album
    # panel carries (#228). It went in #328, when its last two readers did: the
    # summary's "no comparison" branch (moved to `headline`, which asks the album
    # once for the whole note) and `collapsed_summary`'s conditional tail
    # (dropped — see above).
    #
    # Deleted rather than left for a future reader, and deliberately: "was there
    # a release?" is ONE fact, and two flags for one fact is a pair that can
    # disagree. They were only ever set together, by `_album_disk_view`, which is
    # exactly the shape that holds right up until someone sets one of them.
    #: The table's columns, in order, matching each row's `fields` positionally
    #: (#309), except the Credits column, which holds each row's `credits`
    #: rather than a field (#1101); `cells` pairs them. A property of THIS
    #: comparison rather than a module constant: which per-track tags are worth
    #: a column is a fact about this album's tags, not about Harmonist.
    columns: tuple[TrackColumn, ...] = field(default_factory=tuple)
    #: The per-track tags with no column because every track agreed and matched
    #: MusicBrainz, each with the one value behind it. Named under the table so
    #: a collapsed column can't be mistaken for a field nobody looked at (#112).
    collapsed: tuple[CollapsedField, ...] = field(default_factory=tuple)
    #: The disc headings that carry a comparison of their own (#320), by
    #: position. Empty when the medium-derived tags were not rolled up — see
    #: `_per_disc_constant` — in which case every heading renders from `media`
    #: alone, as it did before.
    headings: tuple[DiscHeading, ...] = field(default_factory=tuple)
    #: The per-track tags that earned a column and lost to `MAX_EARNED_COLUMNS`,
    #: stated under each track they change on instead (#863) — see
    #: `ComparedTrack.overflow`.
    overflowed: frozenset[str] = frozenset()
    #: The per-track tags each track's credit list accounts for (#948), with the
    #: companions that ride on their lines — see `ComparedTrack.credits`.
    credited: frozenset[str] = frozenset()

    def cells(self, track: ComparedTrack) -> tuple[tuple[TrackColumn, FieldComparison | None], ...]:
        """Each column, with the track's cell in it (#1101).

        The track's fields in order, and None in the Credits column, whose cell
        is the track's credit list rather than one field. Paired here so a
        caller walking the columns never has to count past that one.
        """
        fields = iter(track.fields)
        cells = tuple((c, None if c.credits else next(fields, None)) for c in self.columns)
        if next(fields, None) is not None or any(f is None for c, f in cells if not c.credits):
            raise ValueError(
                f"{len(track.fields)} fields for {sum(not c.credits for c in self.columns)} columns"
            )
        return cells

    @property
    def heading_fields(self) -> frozenset[str]:
        """The per-track tags the DISC HEADINGS account for (#320).

        A fourth disposition and not a fourth place, exactly as #319's absorbed
        set is: the tag is on the page, in the heading above the disc it belongs
        to. So it gets no column, no collapsed entry and no re-tag-box row —
        which is only true because the headings state it for every disc, the
        condition `_per_disc_constant` enforces before any of this is built.

        All three or none. The heading is one line describing one disc's shape,
        and half of it comparing against the files while the other half quietly
        described MusicBrainz would be two registers in one sentence.
        """
        return frozenset(f.value for f in _MEDIUM_DERIVED) if self.headings else frozenset()

    @property
    def shown_fields(self) -> frozenset[str]:
        """The per-track owned tags this section states, in a column or under it.

        The tracklist's half of the page's account of every tag Harmonist
        writes; the panel's half is `PANEL_FIELDS`. It scoped the re-tag box
        (#291, #297) until #863 removed the box. Read off what is rendered rather
        than recomputed, so "no field appears in both places" holds by
        construction rather than by two tables agreeing.

        The disc headings are included, because they show what they account for
        (#320) — a tag rolled up into them has been stated, per disc, and the box
        restating it underneath would be the same row printed twice.

        **The collapsed set is included too, since #360.** It used to be left out
        on the grounds that a collapsed field matched MusicBrainz everywhere, so
        a re-tag had nothing to say about it and it could not reach the box — and
        that omission doubled as a net: *"if one ever did, that is a real
        difference the page had better state somewhere rather than swallow."*
        The band now carries differing readings deliberately, so the net is no
        longer needed and has become the bug it was guarding against: leaving
        collapsed out would print every one of those rows a second time, in the
        box, in another section.

        What replaces the net is the band rendering the difference. A field in
        `collapsed` is stated either way — this is the assertion that it is.

        **And the overflow, since #863**, which took the last case the box had:
        a tag over the column cap is stated under each track it changes on. The
        box went with it, so this no longer filters anything on the page. With
        `PANEL_FIELDS` it is the claim that no change a re-tag makes is left
        without a place to appear, which the box used to catch at run time and
        the tests now hold.

        The credit lists under each track are the last place (#948).
        """
        return (
            frozenset(f for c in self.columns for f in c.fields)
            | self.heading_fields
            | frozenset(f.field for f in self.collapsed if f.field)
            | self.overflowed
            | self.credited
        )

    @property
    def identifier_columns(self) -> tuple[TrackColumn, ...]:
        """The columns the "Show identifiers" control reveals (#319)."""
        return tuple(c for c in self.columns if c.identifier)

    @property
    def reveal_identifiers(self) -> bool:
        """Whether the identifier columns should start SHOWN (#339).

        True exactly when hiding them would leave a stated difference with
        nothing visible behind it: at least one row whose every difference is in
        a hidden column. A change's MusicBrainz line is suppressed too — by
        `mb_only_identifiers`, which exists so a row cannot get "an empty purple
        row carrying only a hexagon" — and an addition or a removal is told in
        the hidden cell itself (#1103), so the table shows the reader nothing at
        all while the summary above it counts the row as differing.

        Deliberately narrower than "any identifier differs". A track differing on
        its title AND its ISRC already has a visible difference accounting for
        the count, so the identifiers stay behind their control and the table
        stays narrow — which is what #319 was for. Revealing on any identifier
        difference would undo it on most albums that have one.
        """
        return any(self._differs_out_of_sight(t) for t in self.tracks)

    def _differs_out_of_sight(self, track: ComparedTrack) -> bool:
        """Whether `track` has a difference, and every one is in an identifier column."""
        found = [c.identifier for c, f in self.cells(track) if f is not None and f.differs]
        return bool(found) and all(found)

    @property
    def identifier_summary(self) -> str:
        """What sits beside that control, naming what is behind it.

        Only actual differences, not columns earned by values varying between
        tracks. Different recording IDs on different tracks can all agree with
        MusicBrainz; their presence alone must not claim a mismatch.
        """
        rows = [self.cells(t) for t in self.tracks]
        labels = [
            c.label
            for i, c in enumerate(self.columns)
            if c.identifier and any((f := row[i][1]) is not None and f.differs for row in rows)
        ]
        if not labels:
            return ""
        return f"{_and_list(labels)} {'differs' if len(labels) == 1 else 'differ'} here."

    # `collapsed_summary` lived here: "Artist sort, ISRC and 3 others are the
    # same on every track and match MusicBrainz", the label on a <details> that
    # hid the values (#309).
    #
    # Both halves of it went in #328. The values are now shown IN THE OPEN, in
    # the same label/value grid the album panel uses, so a sentence naming the
    # fields directly above a grid that names them again was the same list
    # twice — and the grid is the better proof that they were checked, which is
    # all #112 ever wanted from it. What is left is a static caption in the
    # template, so there is nothing here to compute.
    #
    # "and match MusicBrainz" went with it, and that removed a conditional
    # rather than shortening a string: the clause was guarded on `mb_available`
    # because a disk-only view (#228) compared nothing and could claim nothing.
    # With no claim about MusicBrainz in the caption at all, both views tell the
    # truth with one sentence. Agreement is already carried visually — a value
    # that differs gets a hexagon and a purple line, and this band has neither.

    @property
    def discs(self) -> tuple[DiscGroup, ...]:
        """The tracks grouped by disc, in position order.

        A single-disc album comes back as ONE group, and the template renders no
        heading for it — nearly every album is one disc, and a heading above the
        only disc is noise.

        A disc the release does not have is still a disc (#402), so it gets a
        group of its own here — in position order with the rest, described by
        `extra_media`, and marked `unknown`. It used to get none: grouping is by
        `ComparedTrack.disc`, an extra file carried the default 1, and a
        separately ripped Blu-ray was filed under disc 1's name.
        """
        by_position: dict[int, list[ComparedTrack]] = {}
        for t in self.tracks:
            by_position.setdefault(t.disc, []).append(t)
        known = {m.position: m for m in self.media}
        unknown = {m.position: m for m in self.extra_media}
        headings = {h.position: h for h in self.headings}
        return tuple(
            DiscGroup(
                known.get(pos) or unknown.get(pos) or Medium(position=pos),
                tuple(rows),
                headings.get(pos),
                unknown=pos in unknown,
            )
            for pos, rows in sorted(by_position.items())
        )

    @property
    def differing(self) -> tuple[ComparedTrack, ...]:
        return tuple(t for t in self.tracks if t.differs)

    @property
    def clean(self) -> bool:
        """Nothing in the tracklist for the user to act on (#352).

        The other half of what decides whether the note is drawn as an advisory
        or as a finding. Deliberately enumerated against `summary`'s clauses —
        a differing track, one missing / unreadable / not in MusicBrainz, a
        disc heading that differs, a disc absent from disk, a tag the band under
        the table states a change in — because the two are one statement in two
        registers, and a tint that disagrees with the sentence beside it is
        worse than no tint at all. Add a clause there, add it here; every clause
        it can emit has a test that would go red.

        That last one was a clause added to neither (#373), and it cost more
        than a contradiction: on an album whose ONLY difference is a collapsed
        per-track field, both halves read clean, the note went advisory, and
        `_album_update.html` drew no section at all — no chip, no **Re-tag from
        MB** — while the Library listed the album under Update available.

        `not counted` is NOT clean: "No tracks to compare" is the disk-only view
        saying nothing was checked, which is not the same as nothing being wrong.
        """
        absent = {g.medium.position for g in self.discs if g.absent}
        counted = [t for t in self.tracks if t.disc not in absent]
        if not counted or absent:
            return False
        # `differs` covers the three states as well as a mismatch: a track that
        # is MISSING, UNREADABLE or EXTRA differs by virtue of being one — which
        # is why the count alone is enough here, and why the tests pin it.
        if any(t.differs for t in counted):
            return False
        if any(f.differs for f in self.collapsed):
            return False
        return not any(g.heading and g.heading.differs for g in self.discs)

    @property
    def length_note(self) -> str | None:
        """What the MusicBrainz length column says on hover (#550), or None.

        It names the count, says why the page offers nothing for what those
        figures show, and names the two remedies that exist — both of which live
        outside the re-tag path: a different master, or MusicBrainz being wrong.
        That is the question the column raises the moment it appears, and it is
        answered at the column rather than anywhere else on the page.

        Deliberately NOT a clause of `summary`, and so never part of `headline`:
        that note sits in the finding band beside **Apply updates**, and a length
        stated there would be read as something that button acts on.

        Composed here rather than in the template for the reason `headline` is:
        the wording of a sentence belongs in one place. It is one sentence-pair
        and no markup, because a `title` can hold neither a line break nor a
        link — it went under the table as a paragraph first, where at the width
        prose wants it wrapped to three short lines and read as a warning notice
        rather than as a footnote.
        """
        n = sum(1 for t in self.tracks if any(f.advisory for f in t.fields))
        if not n:
            return None
        count = "One track is" if n == 1 else f"{n} tracks are"
        return (
            f"{count} a different length to MusicBrainz. A length isn't a tag, so no"
            " re-tag can change one: either your files are a different master, or"
            " MusicBrainz's lengths for this release are wrong and want correcting there."
        )

    @property
    def summary(self) -> str:
        """The TRACKS clause of the MusicBrainz note (#328) — see `headline`.

        Missing, unreadable and extra tracks get their own clause rather than
        being folded into the count: "3 of 10 tracks differ" is true of an album
        with a dead file, but it isn't what the user needs to be told. So does a
        tag the band under the table states a change in (#373) — the count only
        speaks for what the ROWS show, and that band is the rest of the table.

        MusicBrainz is not named here, for the reason `AlbumComparison.summary`
        gives: since #328 this and the tags clause share one line under one
        hexagon, and naming it in both said it twice.

        Assumes there was a release to compare against — `headline` answers for
        the disk-only view (#228) before reaching here.
        """
        if not self.tracks:
            return "No tracks to compare"

        # A disc with NOTHING on disk is reported ONCE, as an absent disc, and
        # its tracks are excluded from every count here. Counted individually
        # they made a bonus DVD the user knowingly never ripped into the album's
        # dominant problem — "44 of 60 tracks differ" — and buried the sixteen
        # they actually have (#216).
        absent_discs = [g for g in self.discs if g.absent]
        absent_positions = {g.medium.position for g in absent_discs}
        counted = [t for t in self.tracks if t.disc not in absent_positions]

        clauses: list[str] = []
        total = len(counted)
        n = sum(1 for t in counted if t.differs)
        # A tag with no column, stated as a pending change by the band under the
        # table (#360). Named, not counted, and NOT folded into the track count:
        # it reaches every track, so "24 of 24 tracks differ" would point the
        # reader at a table where every row is unmarked.
        stated = [f.label for f in self.collapsed if f.differs]
        if total and n:
            verb = "differs" if n == 1 else "differ"
            clauses.append(f"{n} of {total} tracks {verb}")
        elif total and not stated:
            # "All 24 tracks match" is not a second clause beside one of these,
            # it is its contradiction (#373): a re-tag would change a tag on
            # every one of them. The band's clause is the whole of what the
            # tracks have to say, so this one stands down.
            clauses.append(f"All {total} tracks match" if total > 1 else "The track matches")
        if stated:
            clauses.append(
                f"{_and_list(stated)} {'differs' if len(stated) == 1 else 'differ'} on every track"
            )

        # A disc whose DESCRIPTION differs (#320). Its own clause, because the
        # roll-up moved those three tags off the rows: without this the album
        # above reads "All 7 tracks match" over a heading drawing a difference in
        # purple, which is the headline contradicting the table. Not folded into
        # the track count either — nothing is wrong with the tracks, and saying
        # "7 of 7 differ" over a disc that is merely named differently would
        # point at the wrong thing.
        #
        # By NUMBER, not by `medium.label` (#328). #216 put the medium's name in
        # here — "Disc 1 — Bonus DVD not on disk" — because at the time the disc
        # heading rendered at the column headings' size and colour and could not
        # be read (the cascade bug #320 fixed). The heading carries the name
        # legibly now, so repeating it here is the same fact twice on a line that
        # already holds three clauses.
        def named(discs: list[DiscGroup]) -> str:
            return ", ".join(f"Disc {g.medium.position}" for g in discs)

        odd_discs = [g for g in self.discs if g.heading and g.heading.differs]
        if odd_discs:
            clauses.append(f"{named(odd_discs)} {'differs' if len(odd_discs) == 1 else 'differ'}")
        if absent_discs:
            clauses.append(f"{named(absent_discs)} not in your files")
        # "not in your files", not "not on disk" (#326). Three spellings of one
        # syllable — disk, Disc 2, DVD-Video — landed inside eleven words, which
        # is the pun #245 already removed from the Library tile one surface over.
        # The phrase that replaces it is chosen to MIRROR "not in MusicBrainz"
        # below: they are the two opposite findings this table can reach, and
        # reading as a pair is worth more than three characters of length.
        for state, phrase in (
            (TrackState.MISSING, "not in your files"),
            (TrackState.UNREADABLE, "unreadable"),
            (TrackState.EXTRA, "not in MusicBrainz"),
        ):
            count = sum(1 for t in counted if t.state is state)
            if count:
                clauses.append(f"{count} {phrase}")
        return " · ".join(clauses)


def headline(album: AlbumComparison, tracks: TracklistComparison) -> str:
    """The legend of the page's ONE MusicBrainz note (#328).

    The hexagon band used to be drawn twice — once over the Tags panel, once
    over the tracklist — saying the same thing about the same fetch in two
    places. It is now drawn once, in the album panel beside **Apply updates**,
    which is the action a difference leads to.

    Composed HERE rather than in the template, for the reason each half is a
    whole clause rather than a count: the wording of a sentence belongs in one
    place, and a template joining fragments is how "MusicBrainz" ends up in a
    line twice.

    The disk-only view (#228) is answered once, for the whole note, instead of
    each half saying "no comparison" beside the other. Neither clause has to
    carry that case, which is why neither of them does.
    """
    if not album.mb_available:
        n = len(tracks.tracks)
        return f"No comparison — showing your own tags and {n} track{'s' if n != 1 else ''}"
    return f"{album.summary} · {tracks.summary}"


def advisory(album: AlbumComparison, tracks: TracklistComparison) -> bool:
    """Is the note `headline` composed purely advisory — nothing to act on (#352)?

    The note is one band whichever it is saying, and on a clean album a tinted
    band reads as a warning about a page where nothing is wrong. This is what
    lets the tint drop to neutral there while a note carrying findings keeps its
    colour, so the two stay tellable apart at a glance.

    Both halves must be clean, and there must have been something to compare:
    the disk-only view (#228) is not an advisory that all is well, it is a note
    saying MusicBrainz could not be reached for an answer.

    The tags half is counted over `comparable`, not over `differing`, for the
    reason `AlbumComparison.summary` is: a tint drawn from a wider set than the
    sentence beside it would contradict it on exactly the album that reads "All
    22 tags match", as it could while Genre was shown uncompared (#224).
    """
    fields = album.comparable
    if not (album.mb_available and fields):
        return False
    return not any(f.differs for f in fields) and tracks.clean


#: The owned fields the album PANEL accounts for — every compared row of it, plus
#: the release id, which it states as a note instead of a row (#361).
#:
#: Half of the page's account of every tag Harmonist writes. The other half is
#: per-album and lives on the tracklist — see `TracklistComparison.shown_fields`.
#: It scoped the re-tag plan's box (#291, #297), which stated what a re-tag
#: would change in the fields nothing else on the page showed, until #863 left
#: the box nothing to state.
#:
#: **Derived from the rendering table, not listed beside it**, for the reason
#: `_ALBUM_FIELDS` is: a hand-kept copy drifts, and here the drift shows up as a
#: row printed twice — the exact complaint #297 was filed about. Taken from
#: `_ALBUM_FIELDS` rather than `ALBUM_FIELDS` so it tracks what the panel
#: RENDERS rather than what the album scope contains; a row the panel drops
#: drops out of the account by itself. The `mb_attr` guard keeps out a row the panel
#: displays without comparing — there are none since Genre went (#224) — because
#: a tag Harmonist doesn't write is not one a plan can ever carry.
#:
#: `MB_ALBUM_ID` is named by hand, and is the one member that has to be: it has
#: no row in `_ALBUM_FIELDS` to be derived from (`_NOT_COMPARED` took it out in
#: #298), and the surface that replaced the row is prose rather than a table —
#: `_mb_merged.html`, a finding of the album's own, carrying a re-tag. The
#: name is here rather than the whole of `_NOT_COMPARED` because membership of
#: that set is only a statement that the panel does not COMPARE a field; a
#: second field joining it would need a surface of its own before it belonged
#: here, and inheriting the exemption silently is how a finding goes missing.
PANEL_FIELDS: frozenset[str] = frozenset(
    disk_attr for _, disk_attr, mb_attr, _ in _ALBUM_FIELDS if mb_attr
) | {Owned.MB_ALBUM_ID.value}


# ---------------------------------------------------------------------------
# Which per-track fields get a column (#309)
# ---------------------------------------------------------------------------
#
# A column is EARNED, not declared. There are eleven per-track tags with no
# other surface and the table cannot be eleven wide — but "which of them
# matter" was never the right question either. In the usual case a per-track
# value is the same on every track and matches MusicBrainz, and a column of N
# identical rows restates a fact the page already carries. That was already true
# of the `Artist` column before this: a single-artist release printed its album
# artist once per row and said nothing by doing so.
#
# So a field earns a column when ANY of these holds, judged over the tracks that
# are present and readable:
#
#   1. **It differs from MusicBrainz, and not identically on every track.** The
#      finding the page exists to show — and the one the re-tag box could only
#      ever state in the aggregate, as "1 of 7 tracks", leaving the reader to
#      work out which.
#
#      The second half is what keeps that from meaning "every field a re-tag
#      would touch". Where the change is the SAME on every track — every file
#      missing `media`, every one gaining "Digital Media" — one line under the
#      table already says the whole of it, and a column repeating "— → Digital Media"
#      eleven times adds a position nobody needed and spends one of three slots
#      doing it. A column earns its place by answering *which track*, so it is
#      drawn exactly when that question has an answer: some tracks differ and
#      others don't, or they differ in different ways.
#   2. **The tracks disagree with each other.** An album tagged unevenly over
#      decades; the compilation whose `Artist` column is the whole point.
#   3. **It differs from its album-level counterpart.** The featured credit,
#      where one track is credited to two artists and the album to one.
#
# None of them holding means every track says the same thing, that thing matches
# MusicBrainz, and it matches the album-level value. The column is then dropped
# and the field NAMED under the table with its one value a disclosure away — so
# checked-and-agrees still reads differently from never-examined (#112), which
# a silently missing column would not.


#: How many EARNED columns the table will take, over and above the three it
#: always has: the number, the title and the length.
#:
#: The second limit on rule 1, and the one that does not depend on judgment.
#: Rule 1's own "not identically on every track" clause is what keeps the
#: uninteresting fields out; this is what stops the interesting ones from
#: arriving all at once, on the album tagged unevenly over decades where a dozen
#: of them genuinely part company track by track.
#:
#: Above the cap a tag goes on a line under each track it changes on (#863).
#: That keeps a change beside its track, which is what a column is for, without
#: widening the table. It used to go to a box in the Tags section, which listed
#: it by track number away from the tracks.
MAX_EARNED_COLUMNS = 3


#: The row's identity: a column whatever the rules say.
#:
#: `Artist` is deliberately NOT here, and that was the judgment call of #309
#: rather than an oversight. It earns its column by the same rules as everything
#: else, because a single-artist album repeating one name down a column is
#: exactly the noise this change removes — and rules 2 and 3 bring it straight
#: back the moment a track's credit differs from the album's or from its
#: neighbours'.
_PINNED_COLUMNS: frozenset[Owned] = frozenset({Owned.TITLE})


#: The order columns appear in, and so which ones survive the cap.
#:
#: **A sort key, not a replacement** — the discipline `_DISPLAY_ORDER` states at
#: length: a field added to `Owned` and forgotten here sorts to the END and is
#: still eligible, rather than silently losing the ability to be shown at all.
#:
#: Readable fields first and the MusicBrainz ids last. An id is the widest thing
#: this table can carry and the least use at a glance even as a named link, and
#: the line under a track states one perfectly well — so when something must
#: overflow, it is an id rather than an ISRC or a sort name.
_COLUMN_ORDER: tuple[Owned, ...] = (
    Owned.TITLE,
    Owned.ARTIST,
    Owned.ARTIST_SORT,
    Owned.ARTISTS,
    # Beside the credits: on a classical album the work is often the most
    # telling thing about a track after its title.
    Owned.WORKS,
    Owned.COMPOSERS,
    Owned.LYRICISTS,
    Owned.WRITERS,
    Owned.COMPOSER_SORT,
    Owned.ISRCS,
    Owned.DISC_SUBTITLE,
    Owned.MEDIA,
    Owned.TRACK_TOTAL,
    Owned.DISC_NUM,
    Owned.MB_ARTIST_IDS,
    Owned.MB_TRACK_ID,
    Owned.MB_RELEASE_TRACK_ID,
    Owned.MB_WORK_IDS,
    Owned.MB_COMPOSER_IDS,
)


#: Tags derived from the MEDIUM rather than from the track.
#:
#: Exempt from rule 2 on a multi-disc release, and only there. `owned.Scope`
#: already states the fact this rests on: these "genuinely differ per track on a
#: multi-disc release — or a CD+DVD set", which is why they are track-scoped at
#: all. So their disagreeing across an album is the release's structure, not the
#: uneven tagging rule 2 exists to surface, and the disc heading above each group
#: already says "DVD, 29 tracks".
#:
#: Rule 1 applies to them only where the disc HEADINGS have not taken them — on
#: a multi-disc release they normally have, and the heading is then the one place
#: each of them appears (#320). Where the roll-up is off, rule 1 applies in full:
#: a track total that has genuinely gone stale is a difference from MusicBrainz
#: and still earns its column.
#:
#: The order is the order the heading lays them out in, and `DiscHeading` is
#: built from the same three — one list, so the set that skips the columns and
#: the set the heading states cannot drift apart.
_MEDIUM_DERIVED: tuple[Owned, ...] = (Owned.DISC_SUBTITLE, Owned.MEDIA, Owned.TRACK_TOTAL)


#: The per-track tags that are machine identifiers (#319).
#:
#: They earn columns by the same three rules as everything else, and then get
#: two exemptions the readable tags don't:
#:
#: * **Off the cap.** They start hidden, and a hidden column has no business
#:   spending one of the three slots.
#: * **Rendered short.** `_field_value.html` trims an unnamed id to its first
#:   characters, with the whole of it in the link and the tooltip.
#:
#: `isrcs` is here despite not being an MBID: an ISRC is a recording's
#: registration code, it is no more readable than a UUID, and it is not why
#: anyone opened this page.
#:
#: The work and composer ids are here too (#863), though they are usually not a
#: column at all: `Work` and `Composer` state them as links (`_SUBSUMED_BY`).
#: They get a column only when an id changes under an unchanged name in a
#: column — a work merged into another of the same name, under Work (#1035);
#: under a listed credit, it is a line of its own in the track's list (#948) —
#: and that column is the files' old id in hex over the new one's name, an
#: identifier like the rest. A row whose only change it is reveals it anyway
#: (#339).
_IDENTIFIERS: frozenset[Owned] = frozenset(
    {
        Owned.ISRCS,
        Owned.MB_TRACK_ID,
        Owned.MB_RELEASE_TRACK_ID,
        Owned.MB_ARTIST_IDS,
        Owned.MB_WORK_IDS,
        Owned.MB_COMPOSER_IDS,
    }
)


#: A per-track tag whose column another column already says, better (#319).
#:
#: `artists` is the credit unjoined — the same names as `artist`, separated by
#: "; " instead of by MusicBrainz's own " feat. " — and since #309 renders the
#: `Artist` column as the linked artists it names, `artists` beside it is
#: strictly less informative. On a compilation both earn by rule 2, and the
#: result is one fact in two columns.
#:
#: So `Artist` ACCOUNTS for it: no column of its own, and no collapsed entry and
#: no box row either, because it is not missing from the page — it is there,
#: spelled better. The relationship `disc_num` already has with the `#` column.
#:
#: The relationship credits are the same shape (#863): `composer_sort` and
#: `mb_composer_ids` are the composers again, spelled for sorting and for
#: MusicBrainz, and `mb_work_ids` is the works. `Composer` and `Work` draw each
#: name as a link to its MusicBrainz page, with the sort name on the link, so a
#: column of either states its companions. Without this an album whose tracks
#: each have their own composer earned seven credit columns for three facts.
#:
#: Absorbed only where it changes in step with the column — see `_in_step`. A
#: column cannot stand in for a change it isn't showing.
_SUBSUMED_BY: dict[Owned, Owned] = {
    Owned.ARTISTS: Owned.ARTIST,
    Owned.MB_WORK_IDS: Owned.WORKS,
    Owned.COMPOSER_SORT: Owned.COMPOSERS,
    Owned.MB_COMPOSER_IDS: Owned.COMPOSERS,
}


#: The relationship credits, listed per track rather than given a column each
#: (#948), as MusicBrainz lists a recording's relationships. The lists share
#: one Credits column (#1101), which `_with_credit_column` adds.
#:
#: As a column each they were the worst fit in the table. An album credits some
#: works to their writers and some to their composers, so each tag took one of
#: the three earned slots for a column most rows left empty, and a track
#: credited two ways had its credits split between a column, the MusicBrainz
#: line under it and the overflow line under that. A list has a line for each
#: tag a track has, and none for one it doesn't, and takes no slot.
#:
#: Their companions (`_SUBSUMED_BY`) ride on these lines as they rode in the
#: columns, and get a line of their own only where they change alone.
#:
#: A credit that reads the same on every track is still collapsed into the
#: band under the table: a classical album says its composer once.
#:
#: Work is a column instead while a slot is free (`_COLUMN_IF_FREE`).
_LISTED: frozenset[Owned] = frozenset(
    {Owned.WORKS, Owned.COMPOSERS, Owned.LYRICISTS, Owned.WRITERS}
)


#: The listed credits that are a column instead while a slot is free (#1035).
#:
#: Work is often a track's only credit, and listed under the track, it made
#: every track two rows, its title and its work, with the table's width empty
#: beside them. A track performs one work, as a rule, so unlike the people
#: credited on it, a column of works has a value on most rows.
#:
#: It takes a slot only once every other tag has had its column, so it never
#: puts a tag that answers "which track" onto the line under its track (#863).
#: Without a slot it is listed in the Credits column (#1101). The people
#: credited stay listed either way: a track can have several of each, and an
#: album credits some works to their composers and some to their writers, the
#: columns #948 took out.
_COLUMN_IF_FREE: frozenset[Owned] = frozenset({Owned.WORKS})


#: The columns drawn muted beside the title (#942): the work, a run of linked
#: names, against a title with none. See `TrackColumn.quiet`.
_QUIET: frozenset[Owned] = frozenset({Owned.WORKS})


#: The album-level tag each per-track tag is measured against for rule 3.
#:
#: Only the three that HAVE a counterpart. An ISRC or a recording id has no
#: album-wide equivalent to differ from, and pairing one with something merely
#: adjacent would be a comparison with no meaning behind it.
_ALBUM_COUNTERPART: dict[Owned, Owned] = {
    Owned.ARTIST: Owned.ALBUM_ARTIST,
    Owned.ARTIST_SORT: Owned.ALBUM_ARTIST_SORT,
    Owned.MB_ARTIST_IDS: Owned.MB_ALBUM_ARTIST_IDS,
}


@dataclass(frozen=True)
class TrackColumn:
    """One column of the tracklist table.

    `fields` is which owned tags this column accounts for, and it is what
    `TracklistComparison.shown_fields` is built from — so a tag with a column is
    accounted for once, by the column. Usually one; empty for
    Length, which is not a tag at all; two for the number column on a multi-disc
    release, where "2-4" states the disc as well as the track.
    """

    label: str
    fields: tuple[str, ...] = ()
    #: A machine identifier rather than something to read (#319) — an MBID, an
    #: ISRC. Correct to keep and correct to link, and not what anyone opens this
    #: page to look at, so these columns start hidden behind a control and are
    #: exempt from `MAX_EARNED_COLUMNS`: a column nobody sees by default must not
    #: spend one of the three slots the readable tags are competing for.
    identifier: bool = False
    #: A column of figures, right-aligned on tabular numerals. Carried here
    #: rather than inferred from the column's POSITION, which is what the table
    #: used to do — `#` first, Length last — and which silently left-aligned a
    #: column of lengths the moment #550 put a second one after it.
    numeric: bool = False
    #: A column that states something no action on this page can change, and is
    #: drawn muted and unmarked for it (#550). MusicBrainz's length is the only
    #: one: nothing writes a duration into a file, so its column is evidence
    #: beside the file's own figure rather than a change waiting to be applied.
    advisory: bool = False
    #: A column of credits, drawn muted so the title leads the row (#942,
    #: #1035). A cell that differs from MusicBrainz keeps the full colour, so
    #: the muting never makes a difference quieter.
    quiet: bool = False
    #: The Credits column (#1101): each track's credit list, from
    #: `ComparedTrack.credits`, rather than one of its `fields`. See
    #: `TracklistComparison.cells`.
    credits: bool = False
    #: Whether the Credits column's lines name their tags. Not where every
    #: line on the album is the same tag: the heading names it once instead.
    labelled: bool = False


@dataclass(frozen=True)
class CollapsedField:
    """A per-track tag with no column, and the one reading every track carries.

    Safe to state as a single line precisely BECAUSE the column was dropped:
    rule 2 hands a column to any tag whose tracks disagree with each other, so a
    tag that got no column has one reading on disk. That is also why the band
    under the table is a short list and not a wider table — stating N identical
    rows needs one row, not N.

    It used to mean agreement as well, and only agreement. A tag reading the
    same on every track and DIFFERING from MusicBrainz fell past this into the
    re-tag box, up in the album's Tags section — a per-track fact stated away
    from the tracks, among leftovers, labelled `all tracks` forty pixels above a
    band captioned "The same on every track" (#360). Both readings are carried
    here now, and `differs` says which this is.

    `field` is the owned key, so `shown_fields` can name what the band accounts
    for. Before #360 it did not need one: nothing collapsed could reach the box,
    so there was nothing to keep out of it.
    """

    label: str
    value: str | None = None
    entity: str | None = None
    credit: bool = False
    #: The owned key this band row accounts for.
    field: str = ""
    #: What MusicBrainz reads, when there was a counterpart to read. None both
    #: when MusicBrainz has no value and when nothing was comparable at all —
    #: `differs` is what tells those apart, because only the first is a change.
    mb: str | None = None
    #: Whether a re-tag would change this tag. Decided in `_collapsed`, where the
    #: tracks are still in scope: a band row must never claim a difference in the
    #: disk-only view (#228), where MusicBrainz offered no opinion to differ from.
    differs: bool = False
    #: How the field wants to be drawn, and what marks the change inside it —
    #: the same three the album panel's rows carry, because since #386 the same
    #: partial draws both. Without them the band could not render a difference
    #: the panel's way and had its own markup for it, so one sort name stacked
    #: in the panel and sat inline under the tracklist, struck through.
    kind: Kind = Kind.TEXT
    runs: tuple[Run, ...] = ()
    mb_runs: tuple[Run, ...] = ()


@dataclass(frozen=True)
class _Candidate:
    """One per-track tag the tracklist could show, and how to render it."""

    owned: Owned
    label: str
    kind: Kind
    entity: str | None = None
    credit: bool = False


def _in_column_order(fields: Sequence[Owned]) -> list[Owned]:
    """`fields` sorted by `_COLUMN_ORDER`, with anything unlisted at the end."""
    last = len(_COLUMN_ORDER)
    order = {f: i for i, f in enumerate(_COLUMN_ORDER)}
    return sorted(fields, key=lambda f: order.get(f, last))


#: Every per-track tag that can become a column, in priority order.
#:
#: Derived from `TRACK_FIELDS` rather than listed, so a tag added to `Owned` is
#: eligible from the day it exists — the guarantee `_ALBUM_FIELDS` gives the
#: panel, and the one whose absence let that panel omit twenty-one fields.
#: `track_num` is the single exclusion and it is not an omission: the `#` column
#: IS that field.
_CANDIDATES: tuple[_Candidate, ...] = tuple(
    _Candidate(f, LABELS[f], _KINDS[f], _ENTITY.get(f), f in _CREDITED)
    for f in _in_column_order([f for f in TRACK_FIELDS if f is not Owned.TRACK_NUM])
)


def _number_column(multi_disc: bool) -> TrackColumn:
    """The `#` column, and which tags it accounts for.

    On a multi-disc release `_number` renders "2-4", so the column states the
    disc as well — and `disc_num` must not then earn a column of its own, which
    would print the same fact twice across one row. On a single-disc release
    `_number` renders `disc or 1`, saying nothing about the disc at all, so
    `disc_num` stays an ordinary candidate: a track that has gained an explicit
    disc number it lacked is a change this column genuinely cannot report.
    """
    fields = (
        (Owned.TRACK_NUM.value, Owned.DISC_NUM.value) if multi_disc else (Owned.TRACK_NUM.value,)
    )
    return TrackColumn("#", fields)


def _earns_column(candidate: _Candidate, present: Sequence[_Present], multi_disc: bool) -> bool:
    """Whether one candidate satisfies any of the three rules above."""
    key = candidate.owned.value
    disk = [_disk_value(t, key) for t, _ in present]
    mb = [_as_display(getattr(m.tags, key)) if m else None for _, m in present]

    # 1. Differs from MusicBrainz, and not identically on every track.
    #
    #    `pairs` is the set of (on disk, in MusicBrainz) readings, over the tracks
    #    MusicBrainz has an opinion about. A MusicBrainz value of None is not one
    #    — that is a video track (#226), or the disk-only view (#228), where a
    #    comparison would invent an opinion nobody offered; the same exclusion
    #    ONLY_DISK gets from `FieldComparison.differs`, for the same reason.
    #
    #    One pair means every comparable track reads the same way, so "which
    #    track" has no answer to give and the band's single line is the whole
    #    fact. Two or more means the tracks part company somewhere — some differ
    #    and others don't, or they differ differently — which is precisely what a
    #    column shows and a count cannot.
    pairs = {(d, v) for d, v in zip(disk, mb, strict=True) if v is not None}
    if len(pairs) > 1 and any(d != v for d, v in pairs):
        return True
    # 2. The tracks disagree with each other — ON EITHER SIDE. None counts as a
    #    value here: a tag on six of eight tracks is uneven tagging, and the
    #    unevenness IS the finding — the same fact `consensus` reports for the
    #    album panel. Except for the medium-derived tags on a multi-disc release,
    #    where disagreeing is the release's shape rather than a defect — see
    #    `_MEDIUM_DERIVED`.
    #
    #    The MusicBrainz half was missing until #374, and rule 1's None filter
    #    could not stand in for it: an ISRC MusicBrainz holds on one track of 24
    #    leaves a single pair once the 23 it says nothing about drop out, so
    #    "which track" was ruled unanswerable on an album where the answer is
    #    track 3. Both halves together are also the band's whole claim — one
    #    reading, on both sides — which is why `_collapsed` asks the same pair.
    shaped_by_the_discs = multi_disc and candidate.owned in _MEDIUM_DERIVED
    one_reading = _one_reading_on_disk(candidate, present)
    one_answer = _one_reading_in_mb(candidate, present)
    if not (one_reading and one_answer) and not shaped_by_the_discs:
        return True
    # 3. Differs from the album-level counterpart, on either side. Per track and
    #    per side, never across: a file's own `album_artist` is what its `artist`
    #    is measured against, so an album whose files disagree about the album
    #    artist doesn't make every track look like a featured credit.
    #
    #    Only where BOTH values are there. This rule says "this track is credited
    #    to somebody the album isn't", and an album credited to nobody supports no
    #    such claim — a file with an artist and no album artist is a missing album
    #    artist, which is the PANEL's row to report, and letting it earn a column
    #    here would spend one of three slots on it for every Picard-tagged album
    #    that skipped `aART`.
    counterpart = _ALBUM_COUNTERPART.get(candidate.owned)
    if counterpart is None:
        return False
    album_key = counterpart.value
    if any(
        d is not None and (album := _disk_value(t, album_key)) is not None and d != album
        for d, (t, _) in zip(disk, present, strict=True)
    ):
        return True
    return any(
        v is not None
        and (album := _as_display(getattr(m.tags, album_key))) is not None
        and v != album
        for v, (_, m) in zip(mb, present, strict=True)
        if m is not None
    )


def _only_identifiers(track: ComparedTrack, kept: Sequence[_Candidate]) -> bool:
    """Whether every difference on one row's MusicBrainz line sits in an
    identifier column (#319).

    By POSITION, not by label: `fields` is `[#, *kept, Length]`, and the index is
    what the table itself uses to line a cell up with its heading. Matching on the
    label would be a second, weaker way of asking the same question, and would
    answer it wrongly the day two columns share a name.
    """
    identifiers = {i + 1 for i, c in enumerate(kept) if c.owned in _IDENTIFIERS}
    marked = [i for i, f in enumerate(track.fields) if f.differs and track.on_mb_line(f)]
    return bool(marked) and all(i in identifiers for i in marked)


def _one_reading_on_disk(candidate: _Candidate, present: Sequence[_Present]) -> bool:
    """Whether every present track carries the same value for this tag (#360).

    What the band under the table claims, stated as a predicate so the claim is
    checked rather than inferred. Rule 2 makes it true of almost everything that
    reaches it — a tag whose tracks disagree earns a column — with the one
    exemption that rule carves out, the medium-derived tags on a multi-disc
    release, where per-disc variation is the release's shape and not a finding.

    `None` counts as a value here, exactly as rule 2 counts it: a tag on six of
    eight tracks is two readings, and a band line claiming one of them would be
    hiding the other.
    """
    key = candidate.owned.value
    return len({_disk_value(t, key) for t, _ in present}) <= 1


def _one_reading_in_mb(candidate: _Candidate, present: Sequence[_Present]) -> bool:
    """Whether MusicBrainz says the same thing about this tag on every track (#374).

    The other half of the band's claim, and the half that went unchecked. A band
    line is one reading and one arrow, so it can only be drawn over a field both
    sides read one way; where MusicBrainz reads two ways the line has to pick one
    of them, which is how an ISRC being ADDED to track 3 came out as an ISRC
    being removed from all 24.

    Over the tracks MusicBrainz has a counterpart for, and only those. A track it
    has never heard of offers no reading to vary — a video track (#226), and every
    row of the disk-only view (#228), where this is vacuously true and nothing can
    earn a column on MusicBrainz's account. A counterpart that simply has NO value
    for the tag is a reading like any other, and the one this rule turns on: it is
    MusicBrainz saying "not here", which is what the tracks that do have one part
    company with.
    """
    key = candidate.owned.value
    return len({_as_display(getattr(m.tags, key)) for _, m in present if m is not None}) <= 1


def _in_step(companion: Owned, column: Owned, present: Sequence[_Present]) -> bool:
    """Whether `companion` changes only on tracks where `column` changes too.

    What lets a column stand in for its companion (#319, #863). On a row where
    both change, the column's MusicBrainz line is already drawn, and what it
    draws is the companion's new value: the names linked to the ids a re-tag
    writes, the sort name on each link. On a row where only the companion
    changes, the column draws nothing — a composer merged into another artist
    of the same name keeps its name and changes its id — so the companion needs
    a place of its own.

    A change includes a removal. A tag the files carry and MusicBrainz does not
    is deliberately not a *difference* — ONLY_DISK must never read as a finding,
    or the recovered Bandcamp URL becomes one — but a re-tag removes it.

    This was "the companion matches MusicBrainz everywhere" until #863, which
    held `artists` to never changing at all. Every companion that did that
    passes this too.

    Vacuously true where MusicBrainz has no counterpart at all — a video track
    (#226), and every row of the disk-only view (#228). Nothing was compared
    there, so nothing changes.
    """

    def changes(t: TrackTags, m: MBTrack, key: str) -> bool:
        return _disk_value(t, key) != _as_display(getattr(m.tags, key))

    return not any(
        changes(t, m, companion.value) and not changes(t, m, column.value)
        for t, m in present
        if m is not None
    )


@dataclass
class _Choice:
    """Where each per-track tag is stated, as `_choose_columns` decides it."""

    #: The table's columns, before the number and the length.
    kept: list[_Candidate] = field(default_factory=list)
    #: Named once in the band under the table: one reading on every track.
    collapsed: list[CollapsedField] = field(default_factory=list)
    #: The tags a column or a credit line states besides its own (#319, #863),
    #: by the key of the tag that states them.
    absorbed: dict[str, tuple[str, ...]] = field(default_factory=dict)
    #: Earned a column and lost to `MAX_EARNED_COLUMNS` (#863): stated under each
    #: track it changes on.
    overflowed: list[_Candidate] = field(default_factory=list)
    #: The relationship credits listed under each track (#948).
    listed: list[_Candidate] = field(default_factory=list)
    #: A listed credit's companion that does not change in step with it, stated
    #: under each track where it changes and the credit doesn't (#948).
    riders: list[_Candidate] = field(default_factory=list)

    @property
    def credited(self) -> frozenset[str]:
        """Every tag the credit lists account for, theirs and their companions'."""
        return frozenset(
            f
            for c in (*self.listed, *self.riders)
            for f in (c.owned.value, *self.absorbed.get(c.owned.value, ()))
        )

    @property
    def earned(self) -> int:
        """The columns `MAX_EARNED_COLUMNS` counts: all but the pinned and the ids."""
        return sum(
            c.owned not in _PINNED_COLUMNS and c.owned not in _IDENTIFIERS for c in self.kept
        )


def _choose_columns(
    present: Sequence[_Present], multi_disc: bool, rolled_up: bool = False
) -> _Choice:
    """Decide where each per-track tag is stated: a column, a credit line, or below.

    Judged over PRESENT, readable tracks only. A missing track's fields are all
    ONLY_MB and an unreadable one's are all UNREADABLE, so counting either would
    hand a column to every one of the eleven on the strength of a row whose
    finding is the row itself rather than anything in it.

    A tag that earns by the three rules gets a column, or a line in each track's
    credit list if it is one of `_LISTED` (#948). One that doesn't is collapsed
    into the band. A tag another column or credit line already says is ABSORBED
    (#319), which is a further disposition and not a further place: the tag is
    on the page, in what absorbed it.

    `rolled_up` says the disc headings have taken the medium-derived three (#320)
    — the same disposition again, one surface further out.

    What OVERFLOWED earned a column and lost to `MAX_EARNED_COLUMNS`, and each
    row states it on a line of its own (#863).

    Decided twice where Work earns (#1035): first with it listed, to see whether
    the other tags leave a column slot free, then with it a column if they do.
    Each pass is the whole decision, so Work IDs (`_SUBSUMED_BY`) is absorbed
    by, or kept apart from, whichever of the two Work ends up as. The second
    pass loses nothing to the cap: the first overflowed nothing and had a slot
    to spare, and Work takes only that one.
    """
    choice = _place(present, multi_disc, rolled_up, frozenset())
    promoted = frozenset(c.owned for c in choice.listed) & _COLUMN_IF_FREE
    if promoted and choice.earned + len(promoted) <= MAX_EARNED_COLUMNS:
        return _place(present, multi_disc, rolled_up, promoted)
    return choice


def _place(
    present: Sequence[_Present], multi_disc: bool, rolled_up: bool, columned: frozenset[Owned]
) -> _Choice:
    """One pass of `_choose_columns`, with the listed credits in `columned` columns."""
    choice = _Choice()
    kept, absorbed = choice.kept, choice.absorbed
    for candidate in _CANDIDATES:
        if multi_disc and candidate.owned is Owned.DISC_NUM:
            continue  # the number column already states it
        if rolled_up and candidate.owned in _MEDIUM_DERIVED:
            continue  # the disc heading above each group already states it (#320)
        if candidate.owned in _PINNED_COLUMNS:
            kept.append(candidate)
            continue
        if not _earns_column(candidate, present, multi_disc):
            # Whether it agrees with MusicBrainz or not (#360) — but only if the
            # files really do read the same way, which is the band's whole claim.
            #
            # Agreement used to be the gate, and it sent a uniform DIFFERENCE up
            # into the album's Tags section to be listed among leftovers as "all
            # tracks", directly above a band captioned "The same on every track"
            # that did not carry it. Rule 2 hands a column to anything whose
            # tracks disagree, so for almost everything "no column" already means
            # one reading and the gate can simply go.
            #
            # Almost. Rule 2 exempts the medium-derived tags on a multi-disc
            # release, where disagreeing is the release's shape rather than a
            # defect — so `media` can reach here reading CD on one disc and
            # Digital Media on another. That case is `_collapsed`'s to handle,
            # and it handles it by declining to claim a change; it must still be
            # collapsed, because being NAMED under the table is what separates a
            # tag that agreed from one nobody looked at (#112), and for an album
            # of nothing but video this band is the only surface left.
            choice.collapsed.append(_collapsed(candidate, present))
            continue
        # Absorbed by a column or credit line already stating it — but only when
        # it changes in step with that, since neither can stand in for a change
        # it is not showing. Checked against what was placed rather than against
        # the rules again, so a subsumer that lost to the cap doesn't silently
        # swallow the tag that would have taken its place.
        subsumer = _SUBSUMED_BY.get(candidate.owned)
        listed = subsumer is not None and any(c.owned is subsumer for c in choice.listed)
        if subsumer is not None and (listed or any(c.owned is subsumer for c in kept)):
            if _in_step(candidate.owned, subsumer, present):
                key = subsumer.value
                absorbed[key] = (*absorbed.get(key, ()), candidate.owned.value)
                continue
            if listed:
                # Its own line, where it changes and the credit doesn't (#948):
                # a composer merged into another artist of the same name.
                choice.riders.append(candidate)
                continue
        if candidate.owned in _LISTED and candidate.owned not in columned:
            # Under each track, taking no slot (#948).
            choice.listed.append(candidate)
            continue
        if candidate.owned in _IDENTIFIERS:
            # Off the cap (#319): hidden by default, so it competes with nothing.
            kept.append(candidate)
            continue
        if choice.earned < MAX_EARNED_COLUMNS:
            kept.append(candidate)
            continue
        # Over the cap: stated under each track it changes on (#863). Deliberately
        # NOT collapsed — the collapsed set claims every track reads the same,
        # which of a tag that earned a column would simply be false.
        choice.overflowed.append(candidate)
    return choice


def _collapsed(candidate: _Candidate, present: Sequence[_Present]) -> CollapsedField:
    """The one reading behind a dropped column, and whether a re-tag would change it.

    `value` is the disk's, falling back to MusicBrainz's when no file carries the
    tag — which keeps the agreement case reading as it always has, including the
    direction where neither side has anything to say.

    `differs` is decided here rather than by the template comparing two strings,
    because it takes two pieces of context the template does not have.

    First, only tracks MusicBrainz has an opinion about count. Where none does —
    the disk-only view (#228), a video track (#226) — there is nothing to differ
    FROM, and a band row claiming a pending change would be inventing an opinion
    nobody offered. That is the same exclusion `FieldComparison.differs` makes,
    for the same reason.

    Second, it takes ONE reading on EACH SIDE. Rule 2 gives a column to any tag
    whose tracks disagree on either — so that holds for nearly everything here —
    except the medium-derived tags on a multi-disc release, which rule 2 exempts
    because varying by disc is the release's shape. `media` can therefore arrive
    reading CD on one disc and Digital Media on another, and a single "X → Y"
    line would be asserting one reading and one change where there are two of
    each. Such a field is still named — #112's distinction between a tag that
    agreed and one nobody looked at is what the band exists for — but it states
    its value only, exactly as it did before #360.

    The MusicBrainz half of that is #374's: it was assumed rather than asked, and
    `mb` was taken from the first track regardless. On a release whose one ISRC
    sits on track 3, track 1's silence became the whole album's MusicBrainz
    reading, and the band drew an addition as a removal.
    """
    key = candidate.owned.value
    disk = [_disk_value(t, key) for t, _ in present]
    comparable = [
        (d, _as_display(getattr(m.tags, key)))
        for d, (_, m) in zip(disk, present, strict=True)
        if m is not None
    ]
    uniform = _one_reading_on_disk(candidate, present) and _one_reading_in_mb(candidate, present)
    differs = uniform and any(d != v for d, v in comparable)
    # On a DIFFERENCE `value` is what the files carry, even when that is nothing:
    # it is the "before" of a change, and the row is about to state MusicBrainz's
    # reading beside it. Falling back to MusicBrainz's here — which is right for
    # agreement, where either side names the one value — printed "Digital Media →
    # Digital Media" for a tag no file carried at all, turning an addition into a
    # change from itself.
    values = [*disk, *(v for _, v in comparable)]
    value = disk[0] if differs and disk else next((v for v in values if v is not None), None)
    mb = comparable[0][1] if comparable and uniform else None
    # Marked here for the same reason the panel's rows are: a difference between
    # two spellings of one name is mostly the punctuation between them, and the
    # reader should not have to find it. Empty unless there are two values to
    # mark — an addition or a removal has nothing to compare within (#386).
    runs, mb_runs = diff_runs(value, mb) if differs and value and mb else ((), ())
    return CollapsedField(
        candidate.label,
        value,
        candidate.entity,
        candidate.credit,
        field=key,
        mb=mb,
        differs=differs,
        kind=candidate.kind,
        runs=runs,
        mb_runs=mb_runs,
    )


def _per_disc_constant(present: Sequence[tuple[int, TrackTags]]) -> bool:
    """Whether the medium-derived tags may be rolled up into the headings (#320).

    True when every disc's own present tracks agree about all three of them. Their
    readings are then per-disc constants — a column of them answers *which disc*,
    and the disc heading is where that question is already answered.

    When one disc's tracks disagree with each other, they are not constants: the
    column answers *which track*, which is a column earning its place under rule
    1, and a heading built from a majority would quietly bury the outlier. So the
    roll-up is off and all three go back to competing for columns exactly as they
    did before — which is why this is checked over the whole album before a single
    heading is built, rather than per disc.

    All three together, for the reason `heading_fields` gives: the heading is one
    line describing one disc's shape, and it states all of it or none of it.
    """
    by_disc: dict[int, list[TrackTags]] = {}
    for disc, tags in present:
        by_disc.setdefault(disc, []).append(tags)
    return all(
        len({_disk_value(t, f.value) for t in tagsets}) == 1
        for tagsets in by_disc.values()
        for f in _MEDIUM_DERIVED
    )


def _disc_headings(
    present: Sequence[tuple[int, TrackTags]],
    media: Sequence[Medium],
    mb: Sequence[MBTrack],
) -> tuple[DiscHeading, ...]:
    """One heading per disc that has files, comparing the three medium tags.

    Only for discs with present, readable, non-video tracks. A disc nobody ripped
    has no files to compare (the difference would be against nothing); one whose
    files Harmonist could not read has tags it never managed to look at (#112);
    and one holding nothing but videos has tags Harmonist will never rewrite
    (#226). All three keep the plain heading built from `media`, which describes
    the disc without claiming anything about the files.

    MusicBrainz's track total for a medium is how many tracks it HAS, which is
    what `tagger` writes into the tag and what `DiscGroup.summary` has always
    printed. Counted from `mb` rather than taken from a medium's own field, so
    the number under the heading and the rows beneath it cannot disagree.
    """
    known = {m.position: m for m in media}
    totals = Counter(t.tags.disc_num or 1 for t in mb)
    by_disc: dict[int, list[TrackTags]] = {}
    for disc, tags in present:
        by_disc.setdefault(disc, []).append(tags)

    out: list[DiscHeading] = []
    for disc, tagsets in sorted(by_disc.items()):
        medium = known.get(disc)
        # Unanimous by construction — `_per_disc_constant` is the gate — so the
        # first track's reading IS the disc's reading.
        one = tagsets[0]
        out.append(
            DiscHeading(
                position=disc,
                subtitle=compare_value(
                    LABELS[Owned.DISC_SUBTITLE],
                    disk=_disk_value(one, Owned.DISC_SUBTITLE.value),
                    mb=medium.title if medium else None,
                ),
                media=compare_value(
                    LABELS[Owned.MEDIA],
                    kind=Kind.SCALAR,
                    disk=_disk_value(one, Owned.MEDIA.value),
                    mb=medium.format if medium else None,
                ),
                track_total=compare_value(
                    LABELS[Owned.TRACK_TOTAL],
                    kind=Kind.SCALAR,
                    disk=_disk_value(one, Owned.TRACK_TOTAL.value),
                    mb=str(totals[disc]) if totals[disc] else None,
                ),
            )
        )
    return tuple(out)


def _extra_media(
    extras: Sequence[tuple[str, TrackTags]], media: Sequence[Medium]
) -> tuple[Medium, ...]:
    """The discs the files claim and the release doesn't have, named (#402).

    A `Medium` per such disc, built out of the files on it, so the heading above
    it reads the way every other disc's does: "Disc 9 — Ep9 Kitesurf", with the
    format and the track count beside it. The alternative was a bare "Disc 9"
    over rows the user's own tagger had named — a disc the page knows the name
    of and declines to say.

    **Only where `media` says something.** Empty media is a caller that has not
    told us which discs the release has — `disk_tracklist`'s view, and any
    lookup that came back without them — and concluding from silence that the
    release lacks disc 2 would mark every disc of every such album.

    A field is taken only where the disc's readable files AGREE on it, which is
    #112's rule applied one surface along: two files disagreeing about what disc
    9 is called have not named it, and picking the first file's answer would
    print a name the file beside it contradicts. Unreadable files abstain rather
    than dissent — they carry no tags because nobody could look, which is not
    the same as carrying none.
    """
    if not media:
        return ()
    known = {m.position: m for m in media}
    by_disc: dict[int, list[TrackTags]] = {}
    for _, tags in extras:
        position = tags.disc_num or 1
        if position not in known:
            by_disc.setdefault(position, []).append(tags)

    def agreed(tagsets: Sequence[TrackTags], field_: Owned) -> str | None:
        readings = {_disk_value(t, field_.value) for t in tagsets if not t.unreadable}
        return readings.pop() if len(readings) == 1 else None

    return tuple(
        Medium(position, agreed(tagsets, Owned.DISC_SUBTITLE), agreed(tagsets, Owned.MEDIA))
        for position, tagsets in sorted(by_disc.items())
    )


def tracklist(
    tracks: Sequence[tuple[str, TrackTags]],
    mb: Sequence[MBTrack],
    media: Sequence[Medium] = (),
    *,
    confirmed_mbid: str | None = None,
    art: Mapping[str, TrackMark] = {},
    included_pregaps: Mapping[str, str] = {},
) -> TracklistComparison:
    """Compare an album's files, track by track, against its MusicBrainz release.

    `tracks` is `(file_name, tags)` in file order; `mb` is the release's tracks
    in MusicBrainz order. Neither is authoritative about which file IS which
    track — see `_assign`.

    `media` describes the release's discs, so the result can be grouped by disc
    and each one named (#216). Optional: without it the discs are still grouped,
    from what the tracks themselves say, just unnamed — and nothing is marked as
    a disc the release lacks, because a caller that named no media has not said
    which discs the release has (#402).

    The columns are decided FIRST, from the pairings, and every row is then built
    to them (#309) — rather than each row deciding for itself, which is how a
    table gets cells that don't line up with its headings.

    `art` is `artwork.marks` by file name (#404), stamped onto the rows it names.
    Decided there and passed in, because this module opens no files: a mark is a
    fact about the image inside one, and the only thing the tracklist does with it
    is point at the section that shows it. Empty by default — a caller with no
    artwork answer marks nothing, which is exactly right for one that never read
    the files' images.
    """
    assigned, extras = _assign(tracks, mb, confirmed_mbid=confirmed_mbid)
    # The caller supplies effective, release-scoped decisions. An included
    # pregap describes the first file's contents; it has no file of its own to
    # compare. Keep its title/length as a note without manufacturing tag or ID
    # differences for a missing row. Separately present pregaps stay ordinary rows.
    combined = {
        included_pregaps[pregap_id]: t
        for i, t in enumerate(mb)
        if i not in assigned
        and (pregap_id := t.tags.mb_release_track_id) is not None
        and pregap_id in included_pregaps
    }
    # The EXTRAS count towards this too (#402). A disc the release doesn't have
    # is one only its files know about, so a release with a single medium plus a
    # separately ripped Blu-ray still shows two discs — and "2-1" is what a row
    # on the second one has to read, or the table numbers it as though the first
    # disc ran on.
    #
    # Only the extras, never every file: a file that says disc 1 while its
    # release track id places it on disc 2 is #232's case, and letting what it
    # CLAIMS decide the album's shape is the mistake that issue exists to stop.
    # An extra has no release track id to be measured against, so its own tags
    # are not a claim contradicted by anything — they are the only account there
    # is.
    multi_disc = any((t.tags.disc_num or 1) > 1 for t in mb) or any(
        (tags.disc_num or 1) > 1 for _, tags in extras
    )
    # The disc comes from MusicBrainz, like the rows' own does, and NOT from the
    # file: a file that says disc 1 while its release track id places it on disc
    # 2 is exactly the case #232 exists for, and grouping it by what it claims
    # would file its tags under the wrong heading.
    #
    # Videos take no part (#226). Harmonist reads their tags and never writes
    # them, so a bonus DVD whose files carry no `discsubtitle` would get a purple
    # heading stating a change no re-tag will ever make — the finding-you-cannot-
    # act-on that #226 removed from the rows, reappearing one level up. A disc
    # with nothing but videos on it therefore has no comparison at all, and its
    # heading stays MusicBrainz's description of the disc.
    on_disc: list[tuple[int, TrackTags]] = [
        (mb[i].tags.disc_num or 1, tags)
        for i, (_, tags) in sorted(assigned.items())
        if not tags.unreadable and not tags.video
    ]
    present: list[_Present] = [
        (tags, None if tags.video else mb[i])
        for i, (_, tags) in sorted(assigned.items())
        if not tags.unreadable
    ]
    # The medium-derived tags go to the disc headings where they can (#320),
    # which is what keeps them out of the columns and the collapsed set.
    #
    # The columns are told to skip them BY the headings existing, not by the same
    # condition evaluated twice: an album of nothing but video discs satisfies
    # every part of the test and still builds no heading, and two readings of one
    # rule would then drop three tags off the page entirely — no column, no
    # heading, nothing. Asking `bool(headings)` makes the two agree by
    # construction rather than by staying in step.
    headings = (
        _disc_headings(on_disc, media, mb) if multi_disc and _per_disc_constant(on_disc) else ()
    )
    choice = _choose_columns(present, multi_disc, bool(headings))
    kept = choice.kept

    rows: list[ComparedTrack] = []
    for i, mb_track in enumerate(mb):
        # From MusicBrainz, never from the file: missing tracks have no tags to
        # ask. Accepted included pregaps are the exception to one row per release
        # track; their contents are described on the file that carries them.
        disc = mb_track.tags.disc_num or 1
        entry = assigned.get(i)
        if entry is None:
            if mb_track.tags.mb_release_track_id in included_pregaps:
                continue
            rows.append(
                ComparedTrack(
                    TrackState.MISSING,
                    _track_fields(None, mb_track, multi_disc, kept),
                    disc=disc,
                )
            )
            continue
        name, tags = entry
        if tags.unreadable:
            rows.append(
                ComparedTrack(
                    TrackState.UNREADABLE,
                    _track_fields(None, mb_track, multi_disc, kept, unreadable=True),
                    file_name=name,
                    disc=disc,
                )
            )
            continue
        if tags.video:
            # Present, and that is the whole claim (#226). Compared against
            # `mb_track` every field would be a finding the user cannot act on:
            # Harmonist will not re-tag a video, so a title MusicBrainz spells
            # differently would sit on the page for good. Length is worse than
            # unactionable — a DVD track's runtime is the VIDEO's, intros and
            # all, and MusicBrainz frequently has no length for one at all.
            #
            # `mb=None` is how the module already says "MusicBrainz has no
            # opinion here": every field lands in ONLY_DISK, which is explicitly
            # not a difference, so the row draws one plain line of the file's own
            # values — the same shape `disk_tracklist` produces for #228.
            rows.append(
                ComparedTrack(
                    TrackState.PRESENT,
                    _track_fields(tags, None, multi_disc, kept),
                    file_name=name,
                    disc=disc,
                    video=True,
                    overflow=_overflow(tags, None, choice.overflowed),
                    credits=_credit_lines(tags, None, choice),
                )
            )
            continue
        pregap = combined.get(mb_track.tags.mb_release_track_id or "")
        pregap_note = None
        if pregap is not None:
            pregap_note = f"Includes pregap: {pregap.tags.title}"
        rows.append(
            ComparedTrack(
                TrackState.PRESENT,
                _track_fields(tags, mb_track, multi_disc, kept, compare_length=pregap is None),
                file_name=name,
                disc=disc,
                pregap_note=pregap_note,
                pregap_length=_mmss(pregap.length_ms) if pregap is not None else None,
                overflow=_overflow(tags, mb_track, choice.overflowed),
                credits=_credit_lines(tags, mb_track, choice),
            )
        )

    for name, tags in extras:
        rows.append(
            ComparedTrack(
                TrackState.UNREADABLE if tags.unreadable else TrackState.EXTRA,
                _track_fields(
                    None if tags.unreadable else tags,
                    None,
                    multi_disc,
                    kept,
                    unreadable=tags.unreadable,
                ),
                file_name=name,
                # From the FILE, which is the one row where that is right (#402).
                # Every other row takes its disc from MusicBrainz because a file
                # can be wrong about which track it is; this one has no
                # MusicBrainz track to be wrong against, so its own tag is the
                # only thing that says which disc it belongs to. Left at the
                # default it said "disc 1" about every one of them, and a
                # separately ripped disc 9 was drawn under disc 1's heading.
                disc=tags.disc_num or 1,
                video=tags.video,
                overflow=() if tags.unreadable else _overflow(tags, None, choice.overflowed),
                credits=() if tags.unreadable else _credit_lines(tags, None, choice),
            )
        )
    # MusicBrainz's lengths earn a column, or there isn't one (#550). Decided
    # here rather than in `_choose_columns` with the tag columns because the
    # answer is not a property of the tags: it is whether any PAIRING ended up
    # outside LENGTH_TOLERANCE_MS, which only exists once the rows are built.
    #
    # Appended to every row, never to some of them — a row short of a cell is a
    # row whose values slide left under the wrong headings, which is the whole
    # reason `_track_fields` emits the full set whatever the row's state.
    columns = _columns(kept, multi_disc, choice.absorbed)
    if any(f.advisory for r in rows for f in r.fields):
        columns = (*columns, MB_LENGTH_COLUMN)
        rows = [replace(r, fields=(*r.fields, _mb_length_cell(r.fields))) for r in rows]
    view = TracklistComparison(
        tracks=tuple(
            replace(
                r,
                mb_only_identifiers=_only_identifiers(r, kept),
                # By name, so a row with no file — a track MusicBrainz lists that
                # nobody ripped — can't be given one (#404). `marks` holds only
                # readable audio, which is what leaves an unreadable file unmarked
                # as well: it has no artwork answer, and saying it has no artwork
                # would be #112's mistake in a new place.
                art=art.get(r.file_name or ""),
            )
            for r in rows
        ),
        media=tuple(media),
        extra_media=_extra_media(extras, media),
        columns=columns,
        collapsed=tuple(choice.collapsed),
        headings=headings,
        overflowed=frozenset(c.owned.value for c in choice.overflowed),
        credited=choice.credited,
    )
    return _with_credit_column(_with_formats(view, tracks), kept)


def disk_tracklist(
    tracks: Sequence[tuple[str, TrackTags]], *, art: Mapping[str, TrackMark] = {}
) -> TracklistComparison:
    """The album's own tracks, with no MusicBrainz release to compare them to.

    For a release MusicBrainz has DELETED (#228). The tracks never depended on
    MusicBrainz — Harmonist read them off the files, and they are still there —
    so declining to show them drops the wrong half: this is exactly the evidence
    the user needs to go and find the replacement release.

    Deliberately not `tracklist(tracks, mb=[])`. That reaches a similar shape by
    a different route, and calls every row EXTRA — "not in MusicBrainz", which
    is a finding about the track. Nothing here is a finding: MusicBrainz was
    never asked. The rows are PRESENT with no counterpart, and the panel's
    `mb_available` is what makes `headline` say so once, at the top.
    """
    multi_disc = any((t.disc_num or 1) > 1 for _, t in tracks)
    # Rule 1 can never fire here — there is no MusicBrainz side — so a column is
    # earned only by the tracks disagreeing with each other or with the album's
    # own values. That is the right reading of this view: it shows what the files
    # say, and what they say that is inconsistent is the only finding available.
    # What overflows here earned by the tracks disagreeing alone, which is that
    # finding, so each row lists its value under it as the files have it (#951).
    choice = _choose_columns(
        [(tags, None) for _, tags in tracks if not tags.unreadable], multi_disc
    )
    kept = choice.kept
    rows = [
        ComparedTrack(
            TrackState.UNREADABLE if tags.unreadable else TrackState.PRESENT,
            _track_fields(
                None if tags.unreadable else tags,
                None,
                multi_disc,
                kept,
                unreadable=tags.unreadable,
            ),
            file_name=name,
            disc=tags.disc_num or 1,
            video=tags.video,
            # Marked here too (#404). A deleted release takes MusicBrainz away;
            # the images in the user's own files are untouched, and this view
            # exists precisely to show what those files say.
            art=art.get(name),
            overflow=() if tags.unreadable else _overflow(tags, None, choice.overflowed),
            credits=() if tags.unreadable else _credit_lines(tags, None, choice),
        )
        for name, tags in tracks
    ]
    view = TracklistComparison(
        tracks=tuple(rows),
        columns=_columns(kept, multi_disc, choice.absorbed),
        collapsed=tuple(choice.collapsed),
        overflowed=frozenset(c.owned.value for c in choice.overflowed),
        credited=choice.credited,
    )
    return _with_credit_column(_with_formats(view, tracks), kept)


def _audio_label(codec: str | None, quality: str | None) -> str | None:
    return " · ".join(part for part in (codec, quality) if part) or None


def _with_formats(
    view: TracklistComparison, tracks: Sequence[tuple[str, TrackTags]]
) -> TracklistComparison:
    """Place stream facts beside their files, or once below a uniform album.

    No owned-field key or MusicBrainz counterpart: format must never become a
    change a re-tag could apply. Compare the same quality keys as the scanner,
    so ordinary VBR bitrate variation doesn't earn a column. Unknown/unreadable
    audio prevents a claim that every file agrees; absent release tracks and
    video have no audio-format reading at all.
    """
    audio = {name: tags for name, tags in tracks if not tags.video}
    keys = [
        (name, None if tags.unreadable else _audio_label(tags.codec, tags.quality.key))
        for name, tags in audio.items()
    ]
    c = consensus(keys)
    if not c.distinct:
        return view
    if c.is_unanimous:
        first = next(iter(audio.values()))
        value = _audio_label(first.codec, average([t.quality for t in audio.values()]).label)
        return replace(view, collapsed=(*view.collapsed, CollapsedField("Format", value)))

    # Insert before Length, preserving the existing positional alignment of
    # headings and every row, including absent tracks and unassigned files.
    index = next(i for i, column in enumerate(view.columns) if column.label == "Length")
    rows = []
    for row in view.tracks:
        tags = audio.get(row.file_name or "")
        value = (
            _audio_label(tags.codec, tags.quality.label) or "Unknown"
            if tags and not tags.unreadable
            else None
        )
        cell = replace(
            compare_value("Format", kind=Kind.SCALAR, disk=value, mb=None), comparable=False
        )
        rows.append(replace(row, fields=(*row.fields[:index], cell, *row.fields[index:])))
    return replace(
        view,
        tracks=tuple(rows),
        columns=(*view.columns[:index], TrackColumn("Format"), *view.columns[index:]),
    )


@dataclass(frozen=True)
class TrackIdentity:
    """What a file — or a MusicBrainz track — says about which track it is.

    The three things either side can offer, in descending order of how much they
    are worth. Deliberately a value with no tags, no paths and no MusicBrainz
    dicts in it: the ladder below is the same question for the album page and
    for the tagger, and they must not be able to answer it differently (#232).
    """

    release_track_id: str | None = None
    disc: int | None = None
    track: int | None = None

    @classmethod
    def of_tagset(cls, tags: TagSet) -> TrackIdentity:
        """The identity of a MusicBrainz track, as tagging would write it."""
        return cls(tags.mb_release_track_id, tags.disc_num, tags.track_num)


def identity_of(tags: TrackTags) -> TrackIdentity:
    """The identity one file claims for itself.

    An unreadable file claims nothing: it has no tags to read (#112), which is
    not the same as a readable file that carries no numbers, and inventing
    (disc 1, track None) for it would be a claim it never made.
    """
    if tags.unreadable:
        return TrackIdentity()
    return TrackIdentity(tags.release_track_id, tags.disc_num, tags.track_num)


def is_unassigned(release_track_id: str | None, recording_id: str | None) -> bool:
    """Whether a file on a confirmed album records no track decision at all (#538).

    The release-track id is the decision Harmonist and Picard write. A recording
    id is the decision every *other* tagger writes — XLD names the recording it
    ripped and stops there — and it is still a file that knows which track it is,
    so the ladder is entitled to place it.

    Carrying neither is the only combination that means nobody ever said, and it
    is exactly what a reviewed confirmation leaves behind: `tagger._prepare`
    refuses to leave a file unassigned while it holds either id. That refusal is
    what makes an absence here readable as a decision rather than as a gap in
    somebody else's tags.
    """
    return not release_track_id and not recording_id


def left_unassigned(tags: TrackTags, release_id: str | None) -> bool:
    """Whether `tags` is a file a confirmation of `release_id` left unassigned:
    it carries the release's ID and records no track decision."""
    return (
        release_id is not None
        and tags.owned.get("mb_album_id") == release_id
        and is_unassigned(tags.release_track_id, tags.owned.get("mb_track_id"))
    )


def _by_release_track_id(identity: TrackIdentity) -> Hashable | None:
    return identity.release_track_id


def _by_number(identity: TrackIdentity) -> Hashable | None:
    # Paired with the disc, because track 4 exists on both halves of a 2-CD
    # release. A file that names no track names nothing.
    return None if identity.track is None else (identity.disc or 1, identity.track)


#: The ladder, best rung first. Each is tried for every file before the next is
#: tried for any — so one file's missing id can't cost another file its own.
_RUNGS: tuple[Callable[[TrackIdentity], Hashable | None], ...] = (
    _by_release_track_id,
    _by_number,
)


def assign(files: Sequence[TrackIdentity], tracks: Sequence[TrackIdentity]) -> list[int | None]:
    """Which MusicBrainz track each file is: the index of its track, or None.

    **By the release track id first — the one rung that is not a guess** (#232).
    That id names one position in one release, Harmonist writes it on every
    track it tags, and Picard writes the same. For anything either has touched,
    this is a lookup.

    Nothing else here can say that. TISM's *The White Albun* was tagged when
    MusicBrainz's release held only its CD; MusicBrainz later added two DVDs and
    moved the CD to position 2, and every one of those files — still correctly
    saying disc 1 — then keyed onto a video track, so a complete CD read as
    sixteen tracks that all differed and a disc that wasn't on disk. The ids in
    those same files named their true slots exactly, and Picard used them to
    re-file the album without being asked.

    Then, for files carrying no id — an adopted album Harmonist has never
    tagged — **the disc-and-track number**, trusted only where it is
    unambiguous: unique among the files, unique among MusicBrainz's tracks.

    Then **file order**, for whatever is left: files with no numbers, duplicate
    numbers, numbers MusicBrainz doesn't have, and unreadable files. An album
    with no numbers anywhere therefore behaves exactly as positional pairing
    always did.

    The last two rungs are guesses and can be wrong — a file mis-numbered as
    track 1 when it is really track 2 is compared against the wrong track, and
    so is the one it displaced. #136 is the escape hatch, letting the user say
    which track a file actually is. The first rung is what removes most albums
    from needing it at all.

    There is deliberately no length-similarity rung. A duration is not an
    identity: two recordings of the same length are common on one release, the
    odds get worse the longer the release, and being wrong writes another
    track's title and ids into the file with nothing on the page to show for it.
    """
    out: list[int | None] = [None] * len(files)
    taken: set[int] = set()

    for rung in _RUNGS:
        slot_of = _unique_slots(tracks, rung)
        claims = Counter(k for k in (rung(f) for f in files) if k is not None)
        for i, identity in enumerate(files):
            if out[i] is not None:
                continue
            key = rung(identity)
            # Two files claiming one key are two copies of a track, or a
            # mis-tag; either way the claim isn't unique and settles nothing.
            if key is None or claims[key] != 1:
                continue
            slot = slot_of.get(key)
            if slot is None or slot in taken:
                continue
            out[i] = slot
            taken.add(slot)

    free = iter([i for i in range(len(tracks)) if i not in taken])
    for i, slot in enumerate(out):
        if slot is None:
            out[i] = next(free, None)
    return out


def _unique_slots(
    tracks: Sequence[TrackIdentity], rung: Callable[[TrackIdentity], Hashable | None]
) -> dict[Hashable, int]:
    """MusicBrainz's side of one rung, keeping only the keys it answers once.

    A key MusicBrainz repeats identifies nothing, so it is dropped rather than
    resolved to its first holder — the ambiguity is the finding.
    """
    keys = [rung(t) for t in tracks]
    counts = Counter(k for k in keys if k is not None)
    return {k: i for i, k in enumerate(keys) if k is not None and counts[k] == 1}


def _assign(
    tracks: Sequence[tuple[str, TrackTags]],
    mb: Sequence[MBTrack],
    *,
    confirmed_mbid: str | None = None,
) -> tuple[dict[int, tuple[str, TrackTags]], list[tuple[str, TrackTags]]]:
    """Decide which file is which MusicBrainz track — see `assign`.

    Returns `{mb_index: (file_name, tags)}` and the files that found no slot.
    """
    slots = assign(
        [identity_of(t) for _, t in tracks],
        [TrackIdentity.of_tagset(t.tags) for t in mb],
    )
    if confirmed_mbid:
        ids = [t.tags.mb_release_track_id for t in mb]
        disk_ids = [t.release_track_id for _, t in tracks]
        for i, (_, tags) in enumerate(tracks):
            if tags.video or tags.owned.get("mb_album_id") != confirmed_mbid:
                continue
            ref = tags.release_track_id
            if ref:
                slots[i] = (
                    ids.index(ref) if ids.count(ref) == 1 and disk_ids.count(ref) == 1 else None
                )
            elif is_unassigned(ref, tags.owned.get("mb_track_id")):
                slots[i] = None
            # Otherwise another tagger placed this file and said so with a
            # recording id. The ladder has already read that placement, and
            # overwriting it here is what made a correct rip render as two
            # disjoint columns (#538).
    assigned: dict[int, tuple[str, TrackTags]] = {}
    leftover: list[tuple[str, TrackTags]] = []
    for entry, slot in zip(tracks, slots, strict=True):
        if slot is None:
            leftover.append(entry)
        else:
            assigned[slot] = entry
    return assigned, leftover


def _columns(
    kept: Sequence[_Candidate], multi_disc: bool, absorbed: Mapping[str, tuple[str, ...]] = {}
) -> tuple[TrackColumn, ...]:
    """The table's headings, matching what `_track_fields` emits, in that order.

    `absorbed` widens a column's `fields` to the tags it also accounts for, which
    is what keeps them out of the collapsed set — they are on the page, inside
    the column that absorbed them (#319, #863).
    """
    return (
        _number_column(multi_disc),
        *(
            TrackColumn(
                c.label,
                (c.owned.value, *absorbed.get(c.owned.value, ())),
                identifier=c.owned in _IDENTIFIERS,
                quiet=c.owned in _QUIET,
            )
            for c in kept
        ),
        # Not a tag: nothing writes a length to a file, so it accounts for no
        # owned field.
        TrackColumn("Length", numeric=True),
    )


def _with_credit_column(
    view: TracklistComparison, kept: Sequence[_Candidate]
) -> TracklistComparison:
    """`view` with a Credits column, where any track lists a credit (#1101).

    Listed under each track (#948), the credits spanned every column, so their
    names began at a point that lined up with nothing, and every track was two
    rows or more. In a column, each track's list sits beside its title, in the
    place `_COLUMN_ORDER` gives the credit tags: after Work, before the
    identifiers. It spends none of the earned slots, as the list under the
    track spent none, so it never pushes a tag that answers "which track" onto
    the line under its track (#863).

    Headed by the tag where every line on the album is the same one, which is
    the Composer column a classical or soundtrack album wants, and its lines
    then carry no label. "Credits" otherwise, each line labelled: a Composer
    column is wrong about the track credited to its writer, which is what took
    the columns of #940 out.

    Added after `_with_formats`, which pairs columns with fields by position.
    """
    labels = {f.label for t in view.tracks for f in t.credits}
    if not labels:
        return view
    labelled = len(labels) > 1
    column = TrackColumn(
        "Credits" if labelled else next(iter(labels)),
        tuple(f.value for f in _in_column_order([Owned(f) for f in view.credited])),
        credits=True,
        labelled=labelled,
    )
    order = {f: i for i, f in enumerate(_COLUMN_ORDER)}
    at = 1 + sum(order.get(c.owned, len(order)) < order[Owned.COMPOSERS] for c in kept)
    return replace(view, columns=(*view.columns[:at], column, *view.columns[at:]))


#: MusicBrainz's lengths, as a column of their own — EARNED, like the tag columns
#: (#550), and appended by `tracklist` only where some row has one to show.
#:
#: A column rather than a second value inside the Length cell, which is where
#: this started: a cell carrying "0:01  MB 0:13" pushes its own figure left by
#: however wide MusicBrainz's is, so a table of them has its lengths stepping in
#: and out and nothing lines up. Two columns is what a table is for.
MB_LENGTH_COLUMN = TrackColumn("MusicBrainz", numeric=True, advisory=True)


def _line(c: _Candidate, tags: TrackTags, mb: MBTrack | None) -> FieldComparison:
    """One tag of one track, compared, for a line under the track (#863, #948).

    `comparable` is False where MusicBrainz has no counterpart for the row — a
    video (#226), an extra file, the disk-only view (#228) — so the line states
    the file's value and claims no change, as `_track_fields` does for the row.
    """
    key = c.owned.value
    return replace(
        compare_value(
            c.label,
            kind=c.kind,
            disk=_disk_value(tags, key),
            mb=_as_display(getattr(mb.tags, key)) if mb else None,
        ),
        entity=c.entity,
        credit=c.credit,
        comparable=mb is not None,
    )


def _overflow(
    tags: TrackTags, mb: MBTrack | None, overflowed: Sequence[_Candidate]
) -> tuple[FieldComparison, ...]:
    """One track's lines for the tags over the column cap (#863).

    Every one the track has on either side, matching or not, as its credits are
    listed (#951). This used to be only the ones that change, and a tag earns
    its column by saying something about WHICH track, most often by the tracks
    disagreeing; one whose tracks disagree and each agree with MusicBrainz was
    then stated nowhere, since the band takes only a tag that reads the same on
    every track. None for a tag neither side has, a line saying nothing.
    """
    lines = (_line(c, tags, mb) for c in overflowed)
    return tuple(f for f in lines if f.disk is not None or f.mb is not None)


def _credit_lines(
    tags: TrackTags, mb: MBTrack | None, choice: _Choice
) -> tuple[FieldComparison, ...]:
    """One track's credit list (#948), in column order, for its Credits cell (#1101).

    A line for each listed credit the track has on either side, matching or
    not, as MusicBrainz lists a recording's relationships: the list is the
    track's credits, not only its changes. None for a credit neither side has,
    which would be a line saying nothing.

    A rider gets a line only where it changes and its credit doesn't. Where both
    change, the credit's line already draws the new names, linked to the new
    ids with the new sort names on them.

    `mb=None` for a row MusicBrainz has no counterpart for: see `_line`.
    """
    riders = {c.owned for c in choice.riders}
    lines: list[FieldComparison] = []
    for c in sorted((*choice.listed, *choice.riders), key=lambda c: _CANDIDATES.index(c)):
        line = _line(c, tags, mb)
        if line.disk is None and line.mb is None:
            continue
        if c.owned in riders:
            credit = _SUBSUMED_BY[c.owned].value
            theirs = _as_display(getattr(mb.tags, credit)) if mb else None
            if not line.differs or _disk_value(tags, credit) != theirs:
                continue
        lines.append(line)
    return tuple(lines)


def _track_fields(
    tags: TrackTags | None,
    mb: MBTrack | None,
    multi_disc: bool,
    kept: Sequence[_Candidate],
    *,
    unreadable: bool = False,
    compare_length: bool = True,
) -> tuple[FieldComparison, ...]:
    """The compared fields of one row, always in `_columns` order.

    Always the FULL set of columns whatever the row's state, so the table keeps
    its alignment instead of special-casing its own shape per row — a missing
    track's fields are all ONLY_MB and an unreadable one's are all UNREADABLE.
    """
    fields = [
        compare_value(
            "#",
            kind=Kind.SCALAR,
            disk=_number(tags.disc_num, tags.track_num, multi_disc) if tags else None,
            mb=_number(mb.tags.disc_num, mb.tags.track_num, multi_disc) if mb else None,
            unreadable=unreadable,
        )
    ]
    for c in kept:
        key = c.owned.value
        row = compare_value(
            c.label,
            kind=c.kind,
            # Through `_disk_value`, the same reader the album panel uses, so a
            # list joins and a number stringifies identically in both — and so
            # the twenty-odd tags that live only in the `owned` snapshot can be
            # read at all. A named attribute read reached two of them.
            disk=_disk_value(tags, key) if tags else None,
            mb=_as_display(getattr(mb.tags, key)) if mb else None,
            unreadable=unreadable,
        )
        # Marked here rather than inside `compare_value` for the reason
        # `album_fields` states: which MusicBrainz thing an id names, and whether
        # a value is a credit, are properties of the FIELD. The two strings being
        # compared cannot say.
        #
        # `comparable` is per-ROW here, not per-field, and that is load-bearing
        # since #340 made a comparable ONLY_DISK field a finding. A video track
        # (#226) and every row of the disk-only view (#228) have `mb=None` for
        # ALL their fields, so without this each of them would light up as a row
        # full of pending removals — when the whole claim of a video row is
        # "present, and that is all". MusicBrainz has no counterpart for the row,
        # which is precisely what `comparable` means.
        fields.append(replace(row, entity=c.entity, credit=c.credit))
    fields.append(
        _length_field(
            tags.duration_ms if tags else None,
            # An accepted combined rip has no separate track-one duration to
            # compare. Show the file's actual length without an advisory.
            mb.length_ms if mb and compare_length else None,
            unreadable=unreadable,
        )
    )
    # `comparable` is per-ROW here, not per-field, and it is load-bearing since
    # #340 made a comparable ONLY_DISK field a finding. A video track (#226) and
    # every row of the disk-only view (#228) have no MusicBrainz counterpart at
    # all, so all their fields land in ONLY_DISK — and without this each row
    # would light up as a set of pending removals, when the whole claim of a
    # video row is "present, and that is all".
    #
    # Applied to the WHOLE row rather than inside the loop above: `#` and Length
    # are built outside it, and marking only the tag columns left those two
    # still reading as findings on exactly the rows this protects.
    if mb is None:
        return tuple(replace(f, comparable=False) for f in fields)
    return tuple(fields)


def _length_field(disk_ms: int | None, mb_ms: int | None, *, unreadable: bool) -> FieldComparison:
    """Length, compared through LENGTH_TOLERANCE_MS *before* anything is shown.

    Within tolerance is not a difference at all — it's the same audio, encoded
    or trimmed a shade differently — so it renders as one plain line. Applying
    the tolerance first, rather than diffing "3:47" against "3:49" and hoping
    the user forgives it, is what keeps this page from contradicting the
    matcher's verdict on the very same release.
    """
    within_tolerance = (
        disk_ms is not None and mb_ms is not None and abs(disk_ms - mb_ms) <= LENGTH_TOLERANCE_MS
    )
    if within_tolerance and not unreadable:
        return FieldComparison(
            "Length", Kind.SCALAR, Agreement.MATCHES, disk=_mmss(disk_ms), mb=_mmss(mb_ms)
        )
    # `comparable=False`, always, and it is the one field that needs saying
    # explicitly (#340). A length is NOT a tag — nothing writes one to a file —
    # so a length MusicBrainz does not carry can never be a pending removal, and
    # the rule that makes a comparable ONLY_DISK field a finding would otherwise
    # report every digital release whose lengths MusicBrainz lacks. What
    # `comparable` is really standing in for throughout is "a field Harmonist
    # writes from MusicBrainz", which everywhere else it names exactly.
    #
    # Since #550 the flag also carries a length that genuinely DIFFERS: that is
    # `FieldComparison.advisory`, stated on the row and counted as nothing. A
    # length is the one difference on this page no action can clear, so it is
    # the one difference that must not be raised as a finding.
    return replace(
        compare_value(
            "Length", kind=Kind.SCALAR, disk=_mmss(disk_ms), mb=_mmss(mb_ms), unreadable=unreadable
        ),
        comparable=False,
    )


def _mb_length_cell(fields: Sequence[FieldComparison]) -> FieldComparison:
    """One row's cell under `MB_LENGTH_COLUMN` (#550).

    Filled only where the row's length is `advisory` — a difference MusicBrainz
    and the files genuinely disagree about. Blank everywhere else, including the
    rows that agree: the table's standing rule is that a cell saying the same
    thing as the one beside it stays empty, and a full column of repeated
    figures would bury the two rows that have something to say.

    MusicBrainz's reading goes in `disk`, which is the slot the table prints on
    a row's own line, because this column HAS no second side — the whole column
    is MusicBrainz's, and its heading says so. Pairing it against the file's
    length again would put the same disagreement on the page twice.

    MATCHES and `comparable=False` together are the module's way of saying "this
    cell compares nothing": it can never be a finding, never join an update plan,
    and never appear on the MusicBrainz line below the row.
    """
    length = next((f for f in fields if f.label == "Length"), None)
    return FieldComparison(
        MB_LENGTH_COLUMN.label,
        Kind.SCALAR,
        Agreement.MATCHES,
        disk=length.mb if length and length.advisory else None,
        comparable=False,
    )


def _number(disc: int | None, track: int | None, multi_disc: bool) -> str | None:
    """A track's position as one displayable value — "4", or "2-4" on a release
    with more than one medium, where the number alone doesn't identify it."""
    if track is None:
        return None
    return f"{disc or 1}-{track}" if multi_disc else str(track)


def _mmss(ms: int | None) -> str | None:
    """A duration as "3:47". Rounded to the nearest second, so a length shown as
    equal to MusicBrainz's is equal to the second displayed."""
    if ms is None:
        return None
    seconds = (ms + 500) // 1000
    return f"{seconds // 60}:{seconds % 60:02d}"
