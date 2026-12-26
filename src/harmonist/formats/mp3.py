"""MP3 / ID3v2 tag reader + writer.

Follows the MusicBrainz Picard ID3v2 mapping
(https://picard.musicbrainz.org/docs/mappings/):

  - MB IDs go in `TXXX:MusicBrainz <Name>` user-text frames, except the
    recording (track) MBID which uses the dedicated `UFID` frame with
    owner `http://musicbrainz.org`.
  - Standard metadata uses the canonical frames (TIT2, TALB, TPE1, …).
  - Cover art is an `APIC` frame (type = front cover).

The comment (`COMM`) frame is left untouched on write so a Bandcamp URL
recovered into it survives a retag — mirrors the M4A behaviour.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mutagen.id3 import (
    APIC,
    ID3,
    TALB,
    TCMP,
    TCOM,
    TDOR,
    TDRC,
    TEXT,
    TIT2,
    TLAN,
    TMED,
    TPE1,
    TPE2,
    TPOS,
    TPUB,
    TRCK,
    TSO2,
    TSOC,
    TSOP,
    TSRC,
    TSST,
    TXXX,
    UFID,
    USLT,
    Encoding,
    PictureType,
)
from mutagen.mp3 import MP3

from . import lyrics, quality
from .owned import FLAG_TRUE, Owned, as_flag
from .types import EmbeddedArt, ProvenanceTags, ScanFields, TagSet, TrackTags

EXTENSIONS = (".mp3",)

UFID_OWNER = "http://musicbrainz.org"

# TXXX description suffixes for the MB-ID user-text frames.
TXXX_ALBUM_ID = "MusicBrainz Album Id"
TXXX_ALBUM_ARTIST_ID = "MusicBrainz Album Artist Id"
TXXX_RELEASE_GROUP_ID = "MusicBrainz Release Group Id"
TXXX_ALBUM_TYPE = "MusicBrainz Album Type"
TXXX_ALBUM_STATUS = "MusicBrainz Album Status"
TXXX_ALBUM_COUNTRY = "MusicBrainz Album Release Country"
TXXX_RELEASE_TRACK_ID = "MusicBrainz Release Track Id"
TXXX_ARTIST_ID = "MusicBrainz Artist Id"
TXXX_CATALOG = "CATALOGNUMBER"
TXXX_BARCODE = "BARCODE"
TXXX_ASIN = "ASIN"
TXXX_ARTISTS = "ARTISTS"
TXXX_ALBUM_ARTISTS = "ALBUMARTISTS"
TXXX_SCRIPT = "SCRIPT"
#: Picard's `work` and `musicbrainz_workid` (#680). The work goes in a TXXX
#: frame, not TIT1: Picard uses TIT1 for the work only under its iTunes
#: compatibility option, and for the grouping otherwise, so TIT1 is left alone.
TXXX_WORK = "WORK"
TXXX_WORK_ID = "MusicBrainz Work Id"
#: Picard's `musicbrainz_composerid`. The names go in the standard TCOM and the
#: sort names in TSOC, iTunes' extension Picard writes them to.
TXXX_COMPOSER_ID = "MusicBrainz Composer Id"
#: Picard's `writer`. Mixed case, as Picard spells the description; the
#: lyricist goes in the standard TEXT frame.
TXXX_WRITER = "Writer"


# The ID3 frames behind each owned field (#149), by mutagen HashKey — which for
# a user-text frame is "TXXX:<description>" and for the recording MBID is
# "UFID:<owner>". COMM is absent so a recovered Bandcamp URL survives a retag,
# TCON because Harmonist doesn't write a genre (#12), and APIC because per-track
# artwork is preserved deliberately — see `owned.py`.
#
# This table is the single definition the read and write paths share. They
# disagreed before it existed: `media` was written to TMED and read back from
# TXXX:MEDIA, so it never round-tripped.
OWNED_FRAMES: dict[Owned, tuple[str, ...]] = {
    Owned.MB_ALBUM_ID: (f"TXXX:{TXXX_ALBUM_ID}",),
    Owned.ALBUM: ("TALB",),
    Owned.ALBUM_ARTIST: ("TPE2",),
    Owned.ALBUM_ARTIST_SORT: ("TSO2",),
    Owned.ALBUM_ARTISTS: (f"TXXX:{TXXX_ALBUM_ARTISTS}",),
    Owned.MB_ALBUM_ARTIST_IDS: (f"TXXX:{TXXX_ALBUM_ARTIST_ID}",),
    Owned.MB_RELEASE_GROUP_ID: (f"TXXX:{TXXX_RELEASE_GROUP_ID}",),
    Owned.MB_ALBUM_TYPE: (f"TXXX:{TXXX_ALBUM_TYPE}",),
    Owned.MB_ALBUM_STATUS: (f"TXXX:{TXXX_ALBUM_STATUS}",),
    Owned.MB_ALBUM_COUNTRY: (f"TXXX:{TXXX_ALBUM_COUNTRY}",),
    # iTunes' non-standard frame, and the one every iTunes-lineage player reads
    # for the Various Artists flag (#323). mutagen has it.
    Owned.COMPILATION: ("TCMP",),
    Owned.DATE: ("TDRC",),
    Owned.ORIGINAL_DATE: ("TDOR",),
    Owned.SCRIPT: (f"TXXX:{TXXX_SCRIPT}",),
    Owned.LABEL: ("TPUB",),
    Owned.CATALOG_NUMBER: (f"TXXX:{TXXX_CATALOG}",),
    Owned.BARCODE: (f"TXXX:{TXXX_BARCODE}",),
    Owned.ASIN: (f"TXXX:{TXXX_ASIN}",),
    # TRCK and TPOS each carry "n/total" in one frame, so two owned fields map
    # to the same frame. Clearing is idempotent, and both are always written
    # together below.
    Owned.DISC_TOTAL: ("TPOS",),
    Owned.TITLE: ("TIT2",),
    Owned.ARTIST: ("TPE1",),
    Owned.ARTIST_SORT: ("TSOP",),
    Owned.ARTISTS: (f"TXXX:{TXXX_ARTISTS}",),
    Owned.TRACK_NUM: ("TRCK",),
    Owned.TRACK_TOTAL: ("TRCK",),
    Owned.DISC_NUM: ("TPOS",),
    Owned.MEDIA: ("TMED",),
    Owned.DISC_SUBTITLE: ("TSST",),
    Owned.MB_TRACK_ID: (f"UFID:{UFID_OWNER}",),
    Owned.MB_RELEASE_TRACK_ID: (f"TXXX:{TXXX_RELEASE_TRACK_ID}",),
    Owned.MB_ARTIST_IDS: (f"TXXX:{TXXX_ARTIST_ID}",),
    Owned.ISRCS: ("TSRC",),
    Owned.WORKS: (f"TXXX:{TXXX_WORK}",),
    Owned.MB_WORK_IDS: (f"TXXX:{TXXX_WORK_ID}",),
    Owned.COMPOSERS: ("TCOM",),
    Owned.COMPOSER_SORT: ("TSOC",),
    Owned.MB_COMPOSER_IDS: (f"TXXX:{TXXX_COMPOSER_ID}",),
    Owned.LYRICISTS: ("TEXT",),
    Owned.WRITERS: (f"TXXX:{TXXX_WRITER}",),
}

#: Frames a write CLEARS and never writes back — see `m4a.SUPERSEDED_ATOMS`.
#: Empty here: ID3 carries no older spelling of an owned field that Harmonist
#: has had to retire. Declared anyway so the three backends answer the same
#: questions, which is the rule that keeps them from drifting (#149).
SUPERSEDED_FRAMES: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Read helpers
# ---------------------------------------------------------------------------


def _open(path: Path) -> MP3 | None:
    try:
        return MP3(path)
    except Exception:
        return None


def _txxx(tags: Any, desc: str) -> str | None:
    if tags is None:
        return None
    frame = tags.get(f"TXXX:{desc}")
    if frame is None or not frame.text:
        return None
    return str(frame.text[0]) or None


def _text(tags: Any, frame_id: str) -> str | None:
    if tags is None:
        return None
    frame = tags.get(frame_id)
    if frame is None or not frame.text:
        return None
    return str(frame.text[0]) or None


def _text_list(tags: Any, frame_id: str) -> list[str]:
    """Every string of a standard text frame. ID3v2.4 carries a multi-value tag
    as several strings in ONE frame, which is how Picard writes `TPUB` (#334)."""
    if tags is None:
        return []
    frame = tags.get(frame_id)
    if frame is None or not frame.text:
        return []
    return [str(v) for v in frame.text if str(v)]


def read_album_id(path: Path) -> str | None:
    audio = _open(path)
    return _txxx(audio.tags, TXXX_ALBUM_ID) if audio else None


def read_album_title(path: Path) -> str | None:
    audio = _open(path)
    return _text(audio.tags, "TALB") if audio else None


def read_artist(path: Path) -> str | None:
    audio = _open(path)
    return _text(audio.tags, "TPE1") if audio else None


def read_track_title(path: Path) -> str | None:
    audio = _open(path)
    return _text(audio.tags, "TIT2") if audio else None


def read_comment(path: Path) -> str | None:
    audio = _open(path)
    if audio is None or audio.tags is None:
        return None
    comms = audio.tags.getall("COMM")
    for c in comms:
        if c.text and c.text[0]:
            return str(c.text[0])
    return None


def read_duration_ms(path: Path) -> int | None:
    audio = _open(path)
    if audio is None or not audio.info.length:
        return None
    ms: int = round(audio.info.length * 1000)
    return ms


def describe(path: Path) -> str:
    return "MP3"


def read_scan_fields(path: Path) -> ScanFields:
    """All scanner-needed fields in one open (album, MB album id, artist, codec)."""
    audio = _open(path)
    if audio is None:
        # Flagged, not silently blank: an unopenable file must not read as an
        # untagged one (#112).
        return ScanFields(None, None, None, "MP3", unreadable=True)
    tags = audio.tags
    ufid = tags.get(f"UFID:{UFID_OWNER}") if tags is not None else None
    target = _lyric_field(tags)
    title = (_text(tags, "TIT2") or "").strip()
    cleanup = target.cleanup if title and target else None
    return ScanFields(
        album_title=_text(tags, "TALB"),
        provenance=_provenance(tags),
        barcodes=tuple(
            str(value)
            for name in (TXXX_BARCODE, "UPC")
            for frame in (tags.getall(f"TXXX:{name}") if tags is not None else [])
            for value in frame.text
        ),
        cd_toc=_cd_toc(tags),
        album_id=_txxx(tags, TXXX_ALBUM_ID),
        release_group_id=_txxx(tags, TXXX_RELEASE_GROUP_ID),
        artist=_text(tags, "TPE1"),
        lyrics=lyrics.Local.of(_lyrics(tags), target),
        lyric_target=bool(title) and target is not None and not target.additional,
        lyric_cleanup=cleanup,
        lyric_title=title if cleanup else None,
        codec="MP3",
        has_cover=bool(tags and tags.getall("APIC")),
        art=EmbeddedArt.of(*cover) if (cover := _cover_of(tags)) else None,
        album_artist=_text(tags, "TPE2"),
        album_artist_names=tuple(_txxx_list(tags, TXXX_ALBUM_ARTISTS)),
        album_artist_ids=tuple(_txxx_list(tags, TXXX_ALBUM_ARTIST_ID)),
        album_artist_sort=_text(tags, "TSO2"),
        # TRCK / TPOS are "n" or "n/total" — both halves are wanted here.
        disc_num=_first_int(_text(tags, "TPOS")),
        track_num=_first_int(_text(tags, "TRCK")),
        track_total=_total_int(_text(tags, "TRCK")),
        disc_total=_total_int(_text(tags, "TPOS")),
        release_track_id=_txxx(tags, TXXX_RELEASE_TRACK_ID),
        recording_id=ufid.data.decode("ascii", "replace") if ufid is not None else None,
        quality=quality.read(audio.info, lossless=False),
        duration_ms=round(audio.info.length * 1000) if audio.info.length else None,
    )


def _lyric_field(tags: ID3 | None) -> lyrics.Field | None:
    frames = tags.getall("USLT") if tags is not None else []
    if tags is not None and any(f.type == 1 for f in tags.getall("SYLT")):
        return None
    tlan = tags.get("TLAN") if tags else None
    language = lyrics.track_language(tlan.text, int(tlan.encoding)) if tlan else ""
    if not frames:
        return lyrics.Field("USLT", language="und", track_language=language)
    # Mutagen can reorder frames on save. Their identity is language and description.
    copies = [
        lyrics.Copy("USLT", frame.text, frame.lang, frame.desc, int(frame.encoding))
        for frame in sorted(frames, key=lambda f: (f.lang.casefold(), f.desc, f.lang))
    ]
    return lyrics.Field.from_copies(copies, language)


def write_lyrics(path: Path, before: lyrics.Field, after: lyrics.Field) -> None:
    audio = MP3(path)
    if (
        _lyric_field(audio.tags) != before
        or after.tag != "USLT"
        or any(copy.tag != "USLT" for copy in after.additional)
    ):
        raise ValueError("Embedded lyrics changed. Reload the album and try again.")
    if audio.tags is None:
        audio.add_tags()
    if before.track_language != after.track_language:
        if after.track_language == "zxx":
            audio.tags.add(TLAN(encoding=3, text=["zxx"]))
        elif not after.track_language:
            audio.tags.delall("TLAN")
        elif isinstance(after.track_language, lyrics.TextLanguage):
            audio.tags.add(
                TLAN(encoding=after.track_language.encoding, text=list(after.track_language.values))
            )
        else:
            raise ValueError("Cannot restore this track language.")
    original, target = set(before.copies), set(after.copies)
    for copy in original - target:
        del audio.tags[f"USLT:{copy.description}:{copy.language}"]
    for copy in target - original:
        audio.tags.add(
            USLT(
                encoding=copy.encoding,
                lang=copy.language,
                desc=copy.description,
                text=copy.text,
            )
        )
    audio.save()


def _lyrics(tags: ID3 | None) -> tuple[lyrics.Source, ...]:
    if tags is None:
        return ()
    sources = []
    for frame in tags.getall("USLT"):
        if source := lyrics.parse("USLT", frame.text, frame.lang, frame.desc):
            sources.append(source)
    for frame in tags.getall("SYLT"):
        # A SYLT can also describe events or a transcription. Type 1 is
        # lyrics, whose timestamps alone don't specify lines versus words.
        if frame.type != 1:
            continue
        # ID3 puts spaces and line breaks in the timed fragments themselves.
        text = "".join(part for part, _ in frame.text).strip()
        if text:
            lines = "\n".join(text.splitlines())
            sources.append(lyrics.Source("SYLT", "Synced", lines, frame.lang, frame.desc))
    return tuple(sources)


def read_tags(path: Path) -> TrackTags:
    """Everything the album comparison needs from one file, in a single open."""
    audio = _open(path)
    if audio is None:
        return TrackTags(unreadable=True)
    tags = audio.tags
    track_num = _text(tags, "TRCK")
    return TrackTags(
        codec="MP3",
        quality=quality.read(audio.info, lossless=False),
        album=_text(tags, "TALB"),
        album_artist=_text(tags, "TPE2"),
        date=_text(tags, "TDRC"),
        # Multi-value since #334. TPUB is a real frame, unlike the two below.
        label=_text_list(tags, "TPUB"),
        catalog_number=_txxx_list(tags, TXXX_CATALOG),
        barcode=_txxx(tags, TXXX_BARCODE),
        # TMED — the frame `write_tags` actually writes. Read as TXXX:MEDIA
        # until #149, so `media` never round-tripped and every MP3 Harmonist
        # had tagged reported it missing on the album page.
        media=_text(tags, "TMED"),
        title=_text(tags, "TIT2"),
        artist=_text(tags, "TPE1"),
        # TRCK is "5" or "5/12" — the total belongs to the album, not the track.
        track_num=_first_int(track_num),
        disc_num=_first_int(_text(tags, "TPOS")),
        duration_ms=round(audio.info.length * 1000) if audio.info.length else None,
        comment=_comment_text(tags),
        lyrics=_lyrics(tags),
        lyric_field=_lyric_field(tags),
        release_track_id=_txxx(tags, TXXX_RELEASE_TRACK_ID),
        # Every owned field too, off the tags already read — see the m4a note
        # and #295. The album comparison covers all thirty tags Harmonist
        # writes; doing it with a second read would double the page's opens.
        owned=_read_owned(tags),
        # And the APIC image, described rather than carried (#155). Already
        # parsed: an ID3 read pulls the picture frame off disk whether or not
        # anything asks for it.
        art=EmbeddedArt.of(*cover) if (cover := _cover_of(tags)) else None,
    )


def _total_int(value: str | None) -> int | None:
    """The total half of an ID3 "n/total" pair, or None when absent or unparseable.
    A bare "5" carries no total, which is the honest answer rather than 5."""
    if not value or "/" not in value:
        return None
    try:
        return int(value.split("/", 1)[1])
    except ValueError:
        return None


def _first_int(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return int(value.split("/")[0])
    except ValueError:
        return None


def _comment_text(tags: Any) -> str | None:
    """The COMM frame Harmonist leaves alone on write, so a recovered Bandcamp
    URL survives a retag. Read back for display only — never compared to MB."""
    if tags is None:
        return None
    for frame in tags.getall("COMM"):
        if frame.text and frame.text[0]:
            return str(frame.text[0])
    return None


def _cd_toc(tags: Any) -> str | None:
    """`iTunes_CDDB_1`, which an MP3 carries as a comment of that description."""
    if tags is None:
        return None
    return next(
        (str(f.text[0]) for f in tags.getall("COMM") if f.desc == "iTunes_CDDB_1" and f.text),
        None,
    )


def _provenance(tags: Any) -> ProvenanceTags:
    """The provenance tags (#632), off already-read tags.

    No Qobuz track id: Qobuz's MP3s have never been observed, so there is no
    frame known to carry it."""
    if tags is None:
        return ProvenanceTags()
    # A TXXX description is case-sensitive to mutagen, not to the tools.
    txxx = {frame.desc.casefold(): frame for frame in tags.getall("TXXX")}

    def named(name: str) -> str | None:
        frame = txxx.get(name.casefold())
        return str(frame.text[0]) if frame is not None and frame.text else None

    return ProvenanceTags(
        upcs=tuple(str(value) for frame in tags.getall("TXXX:UPC") for value in frame.text),
        comments=tuple(str(text) for frame in tags.getall("COMM") for text in frame.text if text),
        accuraterip_result=named("AccurateRipResult"),
        accuraterip_disc_id=named("AccurateRipDiscID"),
    )


def _cover_of(tags: Any) -> tuple[bytes, str] | None:
    """The APIC image on ALREADY-READ tags, as (image_bytes, mime).

    Split out of `read_cover` so `read_tags` can describe the art without a
    second open (#155) — the frame is already in memory either way.
    """
    if tags is None:
        return None
    apics = tags.getall("APIC")
    if not apics:
        return None
    pic = apics[0]
    return bytes(pic.data), (pic.mime or "image/jpeg")


def read_cover(path: Path) -> tuple[bytes, str] | None:
    """Extract the embedded APIC cover art as (image_bytes, mime), or None."""
    audio = _open(path)
    return _cover_of(audio.tags) if audio is not None else None


# ---------------------------------------------------------------------------
# Write
# ---------------------------------------------------------------------------


def _set_txxx(tags: ID3, desc: str, values: list[str]) -> None:
    tags.delall(f"TXXX:{desc}")
    tags.add(TXXX(encoding=Encoding.UTF8, desc=desc, text=values))


def _txxx_list(tags: Any, desc: str) -> list[str]:
    """Every value of a TXXX user-text frame. ARTISTS and the artist-id frames
    are multi-valued, and ID3 carries them as several strings in one frame."""
    if tags is None:
        return []
    frame = tags.get(f"TXXX:{desc}")
    return [str(v) for v in frame.text] if frame is not None and frame.text else []


def _split_pair(value: str | None) -> tuple[int | None, int | None]:
    """ "5/12" -> (5, 12). ID3 packs number and total into one frame, so both
    owned fields are read from it. Anything unparseable reads as absent rather
    than raising — a vinyl rip numbered "A1" must not break a re-tag."""
    if not value:
        return None, None
    head, _, tail = value.partition("/")
    try:
        num = int(head)
    except ValueError:
        return None, None
    try:
        total = int(tail) if tail else None
    except ValueError:
        total = None
    return num, total


def _read_owned(tags: Any) -> dict[str, Any]:
    """The current value of every owned field, shaped exactly like the matching
    `TagSet` attribute (#86). See `m4a._read_owned` on why shape matters."""
    track_num, track_total = _split_pair(_text(tags, "TRCK"))
    disc_num, disc_total = _split_pair(_text(tags, "TPOS"))
    ufid = tags.get(f"UFID:{UFID_OWNER}") if tags is not None else None
    isrc = tags.get("TSRC") if tags is not None else None
    return {
        Owned.MB_ALBUM_ID: _txxx(tags, TXXX_ALBUM_ID),
        Owned.ALBUM: _text(tags, "TALB"),
        Owned.ALBUM_ARTIST: _text(tags, "TPE2"),
        Owned.ALBUM_ARTIST_SORT: _text(tags, "TSO2"),
        Owned.ALBUM_ARTISTS: _txxx_list(tags, TXXX_ALBUM_ARTISTS),
        Owned.MB_ALBUM_ARTIST_IDS: _txxx_list(tags, TXXX_ALBUM_ARTIST_ID),
        Owned.MB_RELEASE_GROUP_ID: _txxx(tags, TXXX_RELEASE_GROUP_ID),
        # Multi-value since #331 — see the m4a backend for what the scalar
        # reader cost. ID3 carries the several values in one TXXX frame.
        Owned.MB_ALBUM_TYPE: _txxx_list(tags, TXXX_ALBUM_TYPE),
        Owned.MB_ALBUM_STATUS: _txxx(tags, TXXX_ALBUM_STATUS),
        Owned.MB_ALBUM_COUNTRY: _txxx(tags, TXXX_ALBUM_COUNTRY),
        Owned.COMPILATION: as_flag(_text(tags, "TCMP")),
        Owned.DATE: _text(tags, "TDRC"),
        Owned.ORIGINAL_DATE: _text(tags, "TDOR"),
        Owned.SCRIPT: _txxx(tags, TXXX_SCRIPT),
        # Multi-value since #334. ID3v2.4 carries several strings in one
        # frame, which is how Picard writes both of these.
        Owned.LABEL: _text_list(tags, "TPUB"),
        Owned.CATALOG_NUMBER: _txxx_list(tags, TXXX_CATALOG),
        Owned.BARCODE: _txxx(tags, TXXX_BARCODE),
        Owned.ASIN: _txxx(tags, TXXX_ASIN),
        Owned.DISC_TOTAL: disc_total,
        Owned.TITLE: _text(tags, "TIT2"),
        Owned.ARTIST: _text(tags, "TPE1"),
        Owned.ARTIST_SORT: _text(tags, "TSOP"),
        Owned.ARTISTS: _txxx_list(tags, TXXX_ARTISTS),
        Owned.TRACK_NUM: track_num,
        Owned.TRACK_TOTAL: track_total,
        Owned.DISC_NUM: disc_num,
        Owned.MEDIA: _text(tags, "TMED"),
        Owned.DISC_SUBTITLE: _text(tags, "TSST"),
        Owned.MB_TRACK_ID: ufid.data.decode("ascii", "replace") if ufid is not None else None,
        Owned.MB_RELEASE_TRACK_ID: _txxx(tags, TXXX_RELEASE_TRACK_ID),
        Owned.MB_ARTIST_IDS: _txxx_list(tags, TXXX_ARTIST_ID),
        Owned.ISRCS: [str(v) for v in isrc.text] if isrc is not None and isrc.text else [],
        Owned.WORKS: _txxx_list(tags, TXXX_WORK),
        Owned.MB_WORK_IDS: _txxx_list(tags, TXXX_WORK_ID),
        Owned.COMPOSERS: _text_list(tags, "TCOM"),
        Owned.COMPOSER_SORT: _text_list(tags, "TSOC"),
        Owned.MB_COMPOSER_IDS: _txxx_list(tags, TXXX_COMPOSER_ID),
        Owned.LYRICISTS: _text_list(tags, "TEXT"),
        Owned.WRITERS: _txxx_list(tags, TXXX_WRITER),
    }


def read_owned(path: Path) -> dict[str, Any]:
    """Every owned field as it currently stands on disk (#157's undo).

    Raises rather than returning blanks when the file can't be opened: a revert
    that read an unreadable file as an untagged one would decide every field had
    already been changed and quietly do nothing (#112's lesson, one layer down).
    """
    return _read_owned(MP3(path).tags)


def has_superseded_tags(path: Path) -> bool:
    """Whether `path` carries a frame a write would remove and not write back.

    Always False while `SUPERSEDED_FRAMES` is empty, and written to read the
    file rather than to return the constant so it keeps working if it isn't.
    """
    if not SUPERSEDED_FRAMES:
        return False
    audio = _open(path)
    tags = audio.tags if audio is not None else None
    return tags is not None and any(tags.getall(frame) for frame in SUPERSEDED_FRAMES)


def write_owned(path: Path, values: Mapping[str, Any]) -> dict[str, Any]:
    """Set every owned field to `values`, removing those absent (#157's undo).

    `values` is a COMPLETE owned snapshot, shaped exactly like `_read_owned`'s
    result — not a patch. It has to be: TRCK and TPOS each pack two owned fields
    into one frame, so writing `track_num` without `track_total` in hand would
    drop the total. The caller reads the file's current state and overlays what
    it wants changed.

    Separate from `write_tags` rather than folded into it because a `TagSet`
    cannot express absence: `title`, `album` and `artist` are required there and
    are written unconditionally, so reverting a first tagging through it would
    write empty frames instead of removing them. Absence is a value here (see
    `owned.is_absent`), and the undo has to be able to restore it.

    Returns the owned fields as they were BEFORE the write, like `write_tags`,
    so an undo can record its own before/after without a second read.
    """
    audio = MP3(path)
    if audio.tags is None:
        audio.add_tags()
    tags = audio.tags
    before = _read_owned(tags)

    for frames in OWNED_FRAMES.values():
        for frame_id in frames:
            tags.delall(frame_id)
    _apply_owned(tags, values)

    # COMM and APIC are untouched, as everywhere else: a revert of tags must not
    # disturb a recovered Bandcamp URL or the embedded artwork, which has its
    # own undo (#131).
    audio.save()
    return before


def _apply_owned(tags: ID3, values: Mapping[str, Any]) -> None:
    """Write an owned snapshot into already-cleared ID3 tags.

    Every field is written only when present, so absence stays absence. The
    frame each field lands in must match `OWNED_FRAMES` and `_read_owned` — a
    test writes the same values through here and through `write_tags` and
    asserts both read back identically, which is what stops the two paths
    drifting the way TMED once did.
    """
    for fld, frame in _TEXT_FRAMES.items():
        if (value := values.get(fld)) not in (None, ""):
            # `text` takes a LIST, so a multi-value field lands as several
            # strings in one frame — ID3v2.4's own shape, and Picard's for
            # `TPUB` (#334). A scalar field still writes its single string.
            text = [str(v) for v in value or []] if fld in _TEXT_LIST_FIELDS else [str(value)]
            tags.setall(frame.__name__, [frame(encoding=Encoding.UTF8, text=text)])
    for fld, desc in _TXXX_FIELDS.items():
        if (value := values.get(fld)) not in (None, ""):
            _set_txxx(tags, desc, [str(value)])
    for fld, desc in _TXXX_LIST_FIELDS.items():
        if value := values.get(fld):
            _set_txxx(tags, desc, [str(v) for v in value])

    # Not in `_TEXT_FRAMES`: those write `str(value)`, which would put the word
    # "True" in the frame where `_read_owned` expects "1".
    if values.get(Owned.COMPILATION):
        tags.setall("TCMP", [TCMP(encoding=Encoding.UTF8, text=[FLAG_TRUE])])

    if track_id := values.get(Owned.MB_TRACK_ID):
        tags.add(UFID(owner=UFID_OWNER, data=str(track_id).encode("ascii")))
    if isrcs := values.get(Owned.ISRCS):
        tags.setall("TSRC", [TSRC(encoding=Encoding.UTF8, text=[str(v) for v in isrcs])])

    _set_pair(tags, "TRCK", TRCK, values.get(Owned.TRACK_NUM), values.get(Owned.TRACK_TOTAL))
    _set_pair(tags, "TPOS", TPOS, values.get(Owned.DISC_NUM), values.get(Owned.DISC_TOTAL))


def _set_pair(tags: ID3, frame_id: str, frame: Any, num: Any, total: Any) -> None:
    """Write ID3's packed "n/total" frames.

    A total with no number writes nothing: `_split_pair` reads the number first
    and returns `(None, None)` for anything it can't parse, so "/12" would not
    round-trip and writing it would lose the total silently.
    """
    if num is None:
        return
    text = f"{num}/{total}" if total is not None else str(num)
    tags.setall(frame_id, [frame(encoding=Encoding.UTF8, text=[text])])


#: Owned fields that are a single standard text frame, by frame class. The class
#: doubles as the frame id (`TALB.__name__ == "TALB"`), which is what mutagen's
#: `setall` keys on.
#: Standard text frames whose owned value is a LIST rather than a scalar (#334).
#: Named separately rather than inferred from the value's type, so the write is
#: driven by the field's declared shape and cannot be changed by what a
#: particular release happens to carry.
_TEXT_LIST_FIELDS: frozenset[Owned] = frozenset(
    {Owned.LABEL, Owned.COMPOSERS, Owned.COMPOSER_SORT, Owned.LYRICISTS}
)

_TEXT_FRAMES: dict[Owned, Any] = {
    Owned.ALBUM: TALB,
    Owned.ALBUM_ARTIST: TPE2,
    Owned.ALBUM_ARTIST_SORT: TSO2,
    Owned.DATE: TDRC,
    Owned.ORIGINAL_DATE: TDOR,
    Owned.LABEL: TPUB,
    Owned.TITLE: TIT2,
    Owned.ARTIST: TPE1,
    Owned.ARTIST_SORT: TSOP,
    Owned.MEDIA: TMED,
    Owned.DISC_SUBTITLE: TSST,
    Owned.COMPOSERS: TCOM,
    Owned.COMPOSER_SORT: TSOC,
    Owned.LYRICISTS: TEXT,
}

#: Owned fields carried in a single-valued TXXX user-text frame.
_TXXX_FIELDS: dict[Owned, str] = {
    Owned.MB_ALBUM_ID: TXXX_ALBUM_ID,
    Owned.MB_RELEASE_GROUP_ID: TXXX_RELEASE_GROUP_ID,
    Owned.MB_ALBUM_STATUS: TXXX_ALBUM_STATUS,
    Owned.MB_ALBUM_COUNTRY: TXXX_ALBUM_COUNTRY,
    Owned.SCRIPT: TXXX_SCRIPT,
    Owned.BARCODE: TXXX_BARCODE,
    Owned.ASIN: TXXX_ASIN,
    Owned.MB_RELEASE_TRACK_ID: TXXX_RELEASE_TRACK_ID,
}

#: Owned fields carried as several strings in one TXXX frame.
_TXXX_LIST_FIELDS: dict[Owned, str] = {
    # Multi-value since #334: every label / catalogue number the release names.
    Owned.CATALOG_NUMBER: TXXX_CATALOG,
    # Multi-value since #331: the primary type plus the secondaries.
    Owned.MB_ALBUM_TYPE: TXXX_ALBUM_TYPE,
    Owned.ALBUM_ARTISTS: TXXX_ALBUM_ARTISTS,
    Owned.MB_ALBUM_ARTIST_IDS: TXXX_ALBUM_ARTIST_ID,
    Owned.ARTISTS: TXXX_ARTISTS,
    Owned.MB_ARTIST_IDS: TXXX_ARTIST_ID,
    Owned.WORKS: TXXX_WORK,
    Owned.MB_WORK_IDS: TXXX_WORK_ID,
    Owned.MB_COMPOSER_IDS: TXXX_COMPOSER_ID,
    Owned.WRITERS: TXXX_WRITER,
}


def _apic(cover: bytes, *, desc: str = "") -> APIC:
    mime = "image/png" if cover[:4] == b"\x89PNG" else "image/jpeg"
    return APIC(
        encoding=Encoding.UTF8, mime=mime, type=PictureType.COVER_FRONT, desc=desc, data=cover
    )


def _set_front_apic(tags: Any, cover: bytes) -> None:
    """Put `cover` in the frame Harmonist reads as the album's image — the first
    APIC — and leave the file's other picture frames alone (#489).

    A file can carry several, and only the first is described, kept and
    replaced; deleting the rest would destroy images no backup holds. They are
    re-added in their original order, because *which* frame is first decides
    which image the album page is talking about. The existing frame's
    description is reused so the replacement lands on that frame rather than
    beside it — ID3 keys a picture by its description.
    """
    existing = tags.getall("APIC")
    tags.delall("APIC")
    tags.add(_apic(cover, desc=existing[0].desc if existing else ""))
    for extra in existing[1:]:
        tags.add(extra)


def write_cover(path: Path, cover: bytes) -> None:
    """Replace the embedded image, touching nothing else (#131's restore)."""
    audio = MP3(path)
    if audio.tags is None:
        audio.add_tags()
    _set_front_apic(audio.tags, cover)
    audio.save()


def remove_cover(path: Path) -> None:
    """Take the embedded image off, touching nothing else (#471's undo of an
    addition) — and only that image, not the pictures behind it (#489)."""
    audio = MP3(path)
    existing = audio.tags.getall("APIC") if audio.tags is not None else []
    if not existing:
        return
    audio.tags.delall("APIC")
    for extra in existing[1:]:
        audio.tags.add(extra)
    audio.save()


def write_tags(path: Path, tagset: TagSet, cover: bytes | None) -> dict[str, Any]:
    """Write `tagset` to `path`, returning the owned fields as they were BEFORE
    the write — read from the handle already open here, so the tagging audit
    (#86) costs no second pass over the file."""
    audio = MP3(path)
    if audio.tags is None:
        audio.add_tags()
    tags = audio.tags
    before = _read_owned(tags)

    # Clear every owned frame before writing, so a field absent from this
    # TagSet is REMOVED rather than left stale from a previous tagging (#149).
    # Anything not owned — COMM, TCON, arbitrary frames, APIC — is untouched.
    for frames in OWNED_FRAMES.values():
        for frame_id in frames:
            tags.delall(frame_id)

    # ---- Album-level MB IDs ----
    _set_txxx(tags, TXXX_ALBUM_ID, [tagset.mb_album_id])
    if tagset.mb_album_artist_ids:
        _set_txxx(tags, TXXX_ALBUM_ARTIST_ID, tagset.mb_album_artist_ids)
    if tagset.mb_release_group_id:
        _set_txxx(tags, TXXX_RELEASE_GROUP_ID, [tagset.mb_release_group_id])
    if tagset.mb_album_type:
        _set_txxx(tags, TXXX_ALBUM_TYPE, list(tagset.mb_album_type))
    if tagset.mb_album_status:
        _set_txxx(tags, TXXX_ALBUM_STATUS, [tagset.mb_album_status])
    if tagset.mb_album_country:
        _set_txxx(tags, TXXX_ALBUM_COUNTRY, [tagset.mb_album_country])
    # Written only when true — absence IS "not a compilation", so an album that
    # stops being one has the frame removed by the clear above (#149).
    if tagset.compilation:
        tags.setall("TCMP", [TCMP(encoding=Encoding.UTF8, text=[FLAG_TRUE])])

    # ---- Per-track MB IDs ----
    if tagset.mb_track_id:
        tags.delall(f"UFID:{UFID_OWNER}")
        tags.add(UFID(owner=UFID_OWNER, data=tagset.mb_track_id.encode("ascii")))
    if tagset.mb_release_track_id:
        _set_txxx(tags, TXXX_RELEASE_TRACK_ID, [tagset.mb_release_track_id])
    if tagset.mb_artist_ids:
        _set_txxx(tags, TXXX_ARTIST_ID, tagset.mb_artist_ids)
    if tagset.isrcs:
        tags.setall("TSRC", [TSRC(encoding=Encoding.UTF8, text=tagset.isrcs)])

    # ---- Standard text frames ----
    tags.setall("TIT2", [TIT2(encoding=Encoding.UTF8, text=[tagset.title])])
    tags.setall("TALB", [TALB(encoding=Encoding.UTF8, text=[tagset.album])])
    tags.setall("TPE1", [TPE1(encoding=Encoding.UTF8, text=[tagset.artist])])
    tags.setall("TPE2", [TPE2(encoding=Encoding.UTF8, text=[tagset.album_artist])])
    if tagset.date:
        tags.setall("TDRC", [TDRC(encoding=Encoding.UTF8, text=[tagset.date])])
    if tagset.artist_sort:
        tags.setall("TSOP", [TSOP(encoding=Encoding.UTF8, text=[tagset.artist_sort])])
    if tagset.album_artist_sort:
        tags.setall("TSO2", [TSO2(encoding=Encoding.UTF8, text=[tagset.album_artist_sort])])
    if tagset.album_artists:
        _set_txxx(tags, TXXX_ALBUM_ARTISTS, tagset.album_artists)
    if tagset.artists:
        _set_txxx(tags, TXXX_ARTISTS, tagset.artists)
    if tagset.original_date:
        tags.setall("TDOR", [TDOR(encoding=Encoding.UTF8, text=[tagset.original_date])])
    if tagset.script:
        _set_txxx(tags, TXXX_SCRIPT, [tagset.script])

    # ---- Numeric position ("n/total") ----
    tags.setall(
        "TRCK", [TRCK(encoding=Encoding.UTF8, text=[f"{tagset.track_num}/{tagset.track_total}"])]
    )
    tags.setall(
        "TPOS", [TPOS(encoding=Encoding.UTF8, text=[f"{tagset.disc_num}/{tagset.disc_total}"])]
    )

    # ---- Optional album-level metadata ----
    if tagset.label:
        tags.setall("TPUB", [TPUB(encoding=Encoding.UTF8, text=list(tagset.label))])
    if tagset.catalog_number:
        _set_txxx(tags, TXXX_CATALOG, list(tagset.catalog_number))
    if tagset.barcode:
        _set_txxx(tags, TXXX_BARCODE, [tagset.barcode])
    if tagset.asin:
        _set_txxx(tags, TXXX_ASIN, [tagset.asin])
    if tagset.media:
        tags.setall("TMED", [TMED(encoding=Encoding.UTF8, text=[tagset.media])])
    if tagset.disc_subtitle:
        tags.setall("TSST", [TSST(encoding=Encoding.UTF8, text=[tagset.disc_subtitle])])
    if tagset.works:
        _set_txxx(tags, TXXX_WORK, list(tagset.works))
    if tagset.mb_work_ids:
        _set_txxx(tags, TXXX_WORK_ID, list(tagset.mb_work_ids))
    if tagset.composers:
        tags.setall("TCOM", [TCOM(encoding=Encoding.UTF8, text=list(tagset.composers))])
    if tagset.composer_sort:
        tags.setall("TSOC", [TSOC(encoding=Encoding.UTF8, text=list(tagset.composer_sort))])
    if tagset.mb_composer_ids:
        _set_txxx(tags, TXXX_COMPOSER_ID, list(tagset.mb_composer_ids))
    if tagset.lyricists:
        tags.setall("TEXT", [TEXT(encoding=Encoding.UTF8, text=list(tagset.lyricists))])
    if tagset.writers:
        _set_txxx(tags, TXXX_WRITER, list(tagset.writers))

    # ---- Cover art ----
    if cover is not None:
        _set_front_apic(tags, cover)

    # COMM intentionally NOT touched — preserves a recovered Bandcamp URL.

    audio.save()
    return before
