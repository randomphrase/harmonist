"""Format-agnostic tag types shared across all audio modules.

`TagSet` is what the orchestrating tagger hands to a per-format
`write_tags(path, tagset, cover)` call. Each format module knows how to
serialise it to its native tag representation (MP4 atoms, ID3v2 frames,
Vorbis comments, etc.).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from mutagen import MutagenError

from ..images import Size, digest, dimensions, mime_of
from .lyrics import Cleanup as LyricCleanup
from .lyrics import Field as LyricField
from .lyrics import Local as LocalLyrics
from .lyrics import Source as LyricSource
from .quality import AudioQuality


class ProvenanceTags(NamedTuple):
    """Tags read ONLY as evidence of where a file came from (#632).

    The other half of a split: `Owned` is what Harmonist writes from
    MusicBrainz, and these are never written, never cleared and never compared
    with MusicBrainz. A tag joins only when an analysis reads it — what each
    one proves is `provenance`'s to decide, and docs/design/tagging.md keeps the
    table.
    """

    # Literal UPC, as a store sells the files. Barcode evidence once a download
    # is established, never proof of one: CD rippers write it too. Every value
    # is kept, malformed ones included, so a bad one can't hide beside a good one.
    upcs: tuple[str, ...] = ()
    # Every non-empty comment, in order. The first may carry a Bandcamp URL; any
    # may carry a store's purchase note — Beatport's follows its genre comment.
    comments: tuple[str, ...] = ()
    # Qobuz's per-track id (`QBZ:TID`), which XLD carries across a transcode.
    qobuz_track_id: str | None = None
    # dBpoweramp's AccurateRip tags (`AccurateRipResult`, `AccurateRipDiscID`):
    # a verification of a physical disc, which nothing but a rip can produce.
    # Unlike a CD table of contents (`iTunes_CDDB_1`), which XLD synthesizes on
    # any transcode. Both are per-track: each carries its track's CRC.
    accuraterip_result: str | None = None
    accuraterip_disc_id: str | None = None

    @property
    def accuraterip(self) -> bool:
        return bool(self.accuraterip_result or self.accuraterip_disc_id)


class ScanFields(NamedTuple):
    """The tag fields the scanner needs per file, read in a SINGLE file open
    (instead of one open per field). `codec` is the short format label;
    `has_cover` is True when the file carries embedded cover art."""

    album_title: str | None
    album_id: str | None
    artist: str | None
    codec: str | None
    has_cover: bool = False
    # Album-level artist (Picard: aART / TPE2 / ALBUMARTIST). Authoritative for
    # display; "Various Artists" on a compilation. None when the tag is absent.
    album_artist: str | None = None
    # True when the file could not be opened at all — a permission error, a
    # truncated file, a failing disk. WITHOUT this, every field reads None and
    # the result is byte-identical to a perfectly readable untagged file, so a
    # COMPLETE album on a dying drive reappears in the inbox as stuck
    # mid-tagging and invites the user to re-tag it (#112). "I couldn't read
    # this" and "there's nothing here" are different answers.
    unreadable: bool = False
    # Disc number (Picard: disk / TPOS / DISCNUMBER). None when the tag is
    # absent, which is the norm for a single-disc release. Read here — in the
    # scan's one open per file — rather than via `read_tags`, because it is what
    # separates the two folders of a split release (disc 1, disc 2) from two
    # duplicate copies of the same one (both disc 1), and that question is asked
    # of every album in the library, not of one the user opened (#16).
    disc_num: int | None = None
    # The release's own counts, as the tagging wrote them: how many tracks this
    # file's medium has, and how many media the release has (Picard: trkn/disk
    # totals, TRCK/TPOS "n/total", TOTALTRACKS/TOTALDISCS).
    #
    # These are what COMPLETE vs INCOMPLETE is derived from (#195). MusicBrainz
    # told us both at tagging time and they were written into every file, so
    # re-fetching them would be asking a question already answered on disk — and
    # asking it once per album is a rate-limited request per album.
    track_total: int | None = None
    disc_total: int | None = None
    # This track's `MusicBrainz Release Track Id` — unique to its position in the
    # release, unlike the recording id, which a release can repeat.
    #
    # What tells two DIFFERENT parts of one album from two COPIES of it (#197):
    # different discs have disjoint sets of these, duplicates have identical
    # ones. Read here, in the scan's single open per file, because the question
    # is asked of any directory that shares a release with another — which the
    # scan cannot know in advance.
    release_track_id: str | None = None
    # This track's recording MBID (`MusicBrainz Track Id`), read here for one
    # question: whether a file on a confirmed album was ever assigned to a track
    # at all (#538). Rippers that aren't Picard — XLD among them — write this and
    # no release-track id, and the scan has no MusicBrainz release to compare
    # against, so the file's own tags are the only thing that can answer it. A
    # file carrying neither id is the genuinely unassigned one; see
    # `compare.is_unassigned`.
    recording_id: str | None = None
    # What the audio stream itself is — sample rate, bit depth, bitrate (#130).
    # Read from the same handle as everything above, so it costs no extra open.
    #
    # The scan supplies the header before the comparison loads; read_tags also
    # supplies it for the individual track rows. Empty for an unreadable file.
    quality: AudioQuality = AudioQuality()
    # Preserve every alias/value until album-wide consistency is checked.
    barcodes: tuple[str, ...] = ()
    # The CD table of contents `iTunes_CDDB_1` holds, for finding a release by
    # disc ID (#984). Not provenance: XLD also synthesizes it on a transcode, so
    # it can list search results but proves nothing about where a file came from.
    cd_toc: str | None = None
    # Where the file came from, kept apart from everything above (#632).
    provenance: ProvenanceTags = ProvenanceTags()

    # Group membership for conditional album-title disambiguation (#722).
    release_group_id: str | None = None

    # Compact facts, measured from the image already parsed in this file open.
    art: EmbeddedArt | None = None

    # Read from the same audio handle; scopes a combined-pregap decision to this rip.
    duration_ms: int | None = None

    # Separate album credits, kept aligned with their IDs in the same file open.
    # Joined display strings cannot identify collaborators individually.
    album_artist_names: tuple[str, ...] = ()
    album_artist_ids: tuple[str, ...] = ()
    album_artist_sort: str | None = None
    # Disambiguates repeated recordings when the release-track ID is absent.
    track_num: int | None = None
    # Compact facts from the same open. The chooser also needs an artist and
    # a unique release track, checked against the whole album after merging.
    lyrics: LocalLyrics = LocalLyrics.EMPTY
    lyric_target: bool = False
    # Startup saw the picture header and deliberately skipped the image (#1046).
    # Other readers can also return has_cover without art on a corrupt picture.
    art_pending: bool = False
    lyric_cleanup: LyricCleanup | None = None
    # Only proposed changes need a title in the Inbox. Never retain the words.
    lyric_title: str | None = None


@dataclass
class TagSet:
    """Picard-compatible tag values for a single track.

    Album-level fields (mb_album_id, album, album_artist, label, etc.)
    are the same across every track of an album. Per-track fields
    (title, mb_track_id, artist, track_num) vary.
    """

    # Album-level identity
    mb_album_id: str
    album: str
    album_artist: str

    # Per-track
    title: str
    artist: str
    track_num: int
    track_total: int

    # Sort names + multi-value artists (Picard: albumartistsort, artistsort,
    # albumartists, artists). Sort names drive correct alphabetisation in
    # Plex/Navidrome ("The Beatles" under B); the two list fields are the
    # unjoined per-artist names.
    #
    # `album_artists` is `artists` one level up, and it exists for the same
    # reason: `album_artist` is a single joined phrase — "zakè & rhubiqs" — so
    # a player wanting to file a collaboration under BOTH artists has to guess
    # where one name ends and the next begins. Navidrome and Plex read the
    # album-level list to avoid that guess (#322).
    album_artist_sort: str | None = None
    artist_sort: str | None = None
    album_artists: list[str] = field(default_factory=list)
    artists: list[str] = field(default_factory=list)

    # Original release date of the *work* (release-group first-release-date),
    # distinct from this edition's `date`. The MB script of the title text
    # (e.g. "Latn").
    original_date: str | None = None
    script: str | None = None

    mb_album_artist_ids: list[str] = field(default_factory=list)
    mb_release_group_id: str | None = None
    #: Primary type first, then MusicBrainz's secondary types, all lower-cased
    #: (#331). ONE multi-value tag, exactly as Picard builds it in
    #: `mbjson.py`: `releasetype = primary + secondary`.
    #:
    #: A list rather than a scalar because the secondary types are what say an
    #: album is live, a remix or a soundtrack — and Navidrome reads this tag and
    #: has no other source for that. Written as a scalar it was worse than
    #: incomplete: the readers took the first value, so a Picard-tagged live
    #: album compared equal to Harmonist's "album" and then lost "live" on the
    #: next re-tag, with the page reporting agreement throughout.
    #:
    #: SINGULAR still, though it holds several. The name is `Owned.MB_ALBUM_TYPE`'s
    #: value, and that string is persisted: `activity_store` keeps each tagging's
    #: changes as JSON `{field: [before, after]}`, and `tag_history` renders a row
    #: through `_LABELS.get(field, field)`. Rename it and every release-type
    #: change already in someone's history stops resolving to a label and renders
    #: as raw `mb_album_type` — the #309 bug, on a field that has no reason to
    #: pay for a plural.
    mb_album_type: list[str] = field(default_factory=list)
    mb_album_status: str | None = None
    mb_album_country: str | None = None

    # Picard's `compilation` — the Various Artists flag (#323). Plex and every
    # iTunes-lineage player read it to decide whether the album is a VA
    # compilation; without it a 20-track compilation is shattered into twenty
    # one-track albums, one per track artist.
    #
    # `True` or absent, never `False`: Harmonist writes it only when set, so
    # "not a compilation" is the tag's absence — see `owned.as_flag`. NOT the
    # release group's `compilation` secondary type, which a greatest-hits album
    # by one artist also carries, and flagging one of those is precisely what
    # makes a player split it apart.
    compilation: bool | None = None

    mb_track_id: str | None = None
    mb_release_track_id: str | None = None
    mb_artist_ids: list[str] = field(default_factory=list)

    # ISRC(s) of the track's recording (a recording can carry several).
    isrcs: list[str] = field(default_factory=list)

    date: str | None = None
    disc_num: int = 1
    disc_total: int = 1
    # The medium's own name, where MusicBrainz has one — Hybrid's two discs are
    # "Wide Angle" and "Live Angle". Picard writes this as `discsubtitle`, so a
    # Picard-tagged library already carries it and Harmonist was STRIPPING it on
    # re-tag: a field the user's tagger wrote, silently removed by an operation
    # sold as bringing their tags up to date (#218). Most releases have none.
    disc_subtitle: str | None = None

    #: Every label and catalogue number the release names, deduped, the two
    #: collected INDEPENDENTLY of each other (#334) — Picard's
    #: `label_info_from_node`. A co-release or a licensed reissue names two
    #: labels routinely, and taking both fields off `label-info[0]` also dropped
    #: a catalogue number whenever the first entry had a label and no number.
    #:
    #: Singular names for the reason `mb_album_type` keeps its: the strings are
    #: `Owned` values, and those are persisted in `activity.db` as the keys of
    #: each tagging's change record.
    label: list[str] = field(default_factory=list)
    catalog_number: list[str] = field(default_factory=list)
    barcode: str | None = None
    asin: str | None = None
    media: str | None = None

    #: The works this track performs, and their ids, from MusicBrainz's
    #: relationships (#680) — Picard's `work` and `musicbrainz_workid`, several
    #: on a medley. `None` is NOT absence here: it means the release could not
    #: answer (`owned.RELATIONSHIP_CREDITS`), so the file's values are kept. The
    #: default is `None` so a TagSet built without the relationships in hand
    #: keeps a file's credits rather than clearing them.
    works: list[str] | None = None
    mb_work_ids: list[str] | None = None
    #: Picard's `composer`, `composersort` and `musicbrainz_composerid`: three
    #: lists that pair up by position, one entry per person (`credits`). `None`
    #: as for the works.
    composers: list[str] | None = None
    composer_sort: list[str] | None = None
    mb_composer_ids: list[str] | None = None
    #: Picard's `lyricist` and `writer`, names only: Picard writes neither a
    #: sort name nor an id for them. `None` as for the works.
    lyricists: list[str] | None = None
    writers: list[str] | None = None


@dataclass(frozen=True)
class EmbeddedArt:
    """One file's embedded cover image, described rather than carried (#155).

    **Never the bytes.** A 47-track album whose tracks each carry 5 MB of art is
    235 MB, and the album page holds every track's tags at once — on a NAS that
    is the difference between a page view and an OOM. Everything the Artwork
    section shows is derivable from the header, so the bytes are read (they were
    read anyway — mutagen parses the whole tag block), measured, and dropped.

    `digest` is what makes two tracks' images comparable, and it is the same
    function `tagger` records and `artwork_store` keys its files by, so the
    section's verdict and the tagger's cannot drift apart.

    `size` is None for an image whose header this can't read; the section then
    shows format and bytes without dimensions rather than guessing.
    """

    digest: str
    mime: str
    #: Length of the image in bytes — what the file actually spends on artwork.
    length: int
    size: Size | None = None

    @classmethod
    def of(cls, data: bytes, mime: str) -> EmbeddedArt:
        """Measure one image. The single place art is turned into facts, so all
        three tag systems describe the same JPEG identically.

        `mime` is what the source claims, a tag's label or a file's extension,
        and stands only where the bytes don't say (#905)."""
        return cls(
            digest=digest(data), mime=mime_of(data) or mime, length=len(data), size=dimensions(data)
        )


@dataclass(frozen=True)
class TrackTags:
    """What one file actually carries, for comparison against MusicBrainz (#106).

    The read-side counterpart to `TagSet`. Separate from it on purpose: `TagSet`
    is what Harmonist *writes* and every field is required or defaulted, whereas
    this is what it *finds*, where every field is legitimately absent and the
    difference between "absent" and "unreadable" is the whole point.

    The named fields below are the ones a user recognises on an album page.
    They are NOT the whole story, and used to be: the comparison compared only
    what was named here, which was 9 of the 30 tags Harmonist writes, so a
    release that had grown an ISRC or an original date differed on disk while
    the panel reported every field matching — and its "N of M fields differ"
    count measured the wrong M (#295). `owned` closes that without turning this
    into a second copy of `TagSet`.
    """

    #: The file could not be opened at all. Every other field is then None, and
    #: that is NOT the same as an untagged file — see ScanFields.unreadable.
    unreadable: bool = False

    #: The embedded cover image, described (#155). None when the file carries
    #: none — which is a finding in its own right, not a gap: an album where
    #: some tracks have art and some don't is one this reading exists to catch.
    #:
    #: Free, and that is the point. Mutagen parses the whole tag block on any
    #: open and the image is inside it, so `read_tags` has these bytes in memory
    #: whether or not anyone asks: on a real album the art is ~99% of what the
    #: read already pulled off disk. All this adds is a sha256 over data already
    #: in RAM — 3 ms across a 13-track album — where `formats.read_cover` would
    #: open every file a second time to learn the same thing.
    art: EmbeddedArt | None = None

    #: Every owned field as this file currently carries it — the `read_owned`
    #: snapshot, keyed by `Owned` value, taken from the handle `read_tags`
    #: already has open. Empty when the file could not be read.
    #:
    #: A dict rather than thirty more typed attributes, because the comparison
    #: table is then *derivable* from `Owned` instead of hand-listed beside it.
    #: Two hand-maintained lists are what let twenty-one fields go uncompared
    #: without anyone noticing, and a thirty-first added later would have joined
    #: them silently.
    #:
    #: Costs one dict per track on the album page and during the tagger's
    #: identity check. Deliberately not on the scan path — the scanner reads
    #: `read_scan_fields`, which stays as narrow as it was.
    owned: Mapping[str, Any] = field(default_factory=dict)

    # Album-level: the same on every track, which is what makes disagreement
    # between tracks meaningful rather than expected.
    album: str | None = None
    album_artist: str | None = None
    date: str | None = None
    #: Every label and catalogue number the release names, deduped, the two
    #: collected INDEPENDENTLY of each other (#334) — Picard's
    #: `label_info_from_node`. A co-release or a licensed reissue names two
    #: labels routinely, and taking both fields off `label-info[0]` also dropped
    #: a catalogue number whenever the first entry had a label and no number.
    #:
    #: Singular names for the reason `mb_album_type` keeps its: the strings are
    #: `Owned` values, and those are persisted in `activity.db` as the keys of
    #: each tagging's change record.
    label: list[str] = field(default_factory=list)
    catalog_number: list[str] = field(default_factory=list)
    barcode: str | None = None
    media: str | None = None
    # No genre: Harmonist doesn't write one (#12), and since #224 nothing shows
    # it either, so reading it would be a field with no reader.

    # Per-track: expected to vary.
    title: str | None = None
    artist: str | None = None
    track_num: int | None = None
    #: Which medium the track belongs to. Load-bearing for the tracklist
    #: comparison (#135), not decoration: files are lined up against
    #: MusicBrainz by number, and on a 2-CD release track 4 exists twice.
    #: Without the disc, the two collide and the comparison pairs the wrong
    #: halves of the album against each other.
    disc_num: int | None = None
    duration_ms: int | None = None

    #: Read-only stream facts, from the same handle as the tags. They place
    #: format in the track view without making it an owned/writable tag (#720).
    codec: str | None = None
    quality: AudioQuality = field(default_factory=AudioQuality)

    #: Harmonist-owned. Carries the recovered Bandcamp URL, so MusicBrainz has
    #: no counterpart and it must never be rendered as a difference.
    comment: str | None = None

    #: This track's `MusicBrainz Release Track Id` — the id of one position in
    #: one release, unlike the recording id, which a release can repeat.
    #:
    #: What says WHICH track a file is (#232). Harmonist writes it on every
    #: track it tags and Picard writes the same, so for anything either has
    #: touched, "which MusicBrainz track is this file?" is a lookup and not a
    #: guess — where disc-and-track numbers are a guess the moment MusicBrainz
    #: renumbers a release's media, and a duration is a guess always.
    #:
    #: Already read into `ScanFields` for a different question (#197: two parts
    #: of a release, or two copies of one). This is the same atom, read on the
    #: comparison's pass instead of the scanner's.
    release_track_id: str | None = None

    #: Read from a video file, which Harmonist can read but never write (#66).
    #: Not a tag — a property of the read, like `unreadable`, and here for the
    #: same reason: the tracklist has to say something different about this row
    #: and cannot tell from the values alone. A video track is reported as
    #: PRESENT and nothing more (#226); comparing it field by field would raise
    #: findings against a file no amount of re-tagging can change.
    video: bool = False

    # Embedded only, from the handle already open for comparison. Adjacent
    # files can change independently and never belong in this cache.
    lyrics: tuple[LyricSource, ...] = ()
    lyric_field: LyricField | None = None


class UnsupportedFormatError(Exception):
    """Raised when no audio module handles a given file extension."""


#: Everything a per-file tag read can fail with, as one name a caller can catch.
#:
#: The point of this package is that mutagen stays inside it, and a caller that
#: has to tolerate an unreadable file was otherwise forced to break that: an
#: `except OSError` looks complete and misses the common case, because
#: `MutagenError` is NOT an `OSError` — a truncated or non-audio file raises
#: `MP4StreamInfoError`, which inherits straight from `Exception`. That gap is
#: silent, which is the worst kind: the catch reads as thorough and the failure
#: goes straight past it.
#:
#: Only for callers that genuinely have a truthful answer for "I could not read
#: this" and can carry on. Anything writing on the user's behalf should let it
#: propagate — see the error-handling skill.
READ_ERRORS: tuple[type[Exception], ...] = (OSError, MutagenError, UnsupportedFormatError)

#: What a WRITE to one file can fail with and still be that file's problem
#: rather than the operation's (#494).
#:
#: Narrower than `READ_ERRORS` on purpose: `UnsupportedFormatError` is absent,
#: because it does not mean the write failed — it means Harmonist aimed one at a
#: file it has no module for, which is a bug to surface rather than a condition
#: to tolerate per file.
#:
#: The rule above still holds — writing on the user's behalf propagates — and
#: this is the exception that proves where the line is. Artwork is written AFTER
#: the tags, so a raise there throws away the report of work that really
#: happened: the album's files have changed and the route says the re-tag
#: failed. A caller may use this only when it can still tell the truth
#: afterwards: name the file in its outcome, log the traceback, and carry on
#: with the rest.
WRITE_ERRORS: tuple[type[Exception], ...] = (OSError, MutagenError)
