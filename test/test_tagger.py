"""Tests for the Picard-compatible tagger."""

from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path

import pytest
from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm

from harmonist import formats as formats_mod
from harmonist import tagger
from harmonist.formats import owned
from harmonist.tag_history import ArtworkRevert
from harmonist.tagger import (
    ATOM_ALBUM,
    ATOM_ALBUM_ARTIST,
    ATOM_ALBUM_ARTIST_SORT,
    ATOM_ARTIST,
    ATOM_ARTIST_SORT,
    ATOM_ARTISTS,
    ATOM_ASIN,
    ATOM_BARCODE,
    ATOM_CATALOG,
    ATOM_COMMENT,
    ATOM_COVER,
    ATOM_DATE,
    ATOM_DISC_NUM,
    ATOM_ISRC,
    ATOM_LABEL,
    ATOM_MB_ALBUM_ARTIST_ID,
    ATOM_MB_ALBUM_COUNTRY,
    ATOM_MB_ALBUM_ID,
    ATOM_MB_ALBUM_STATUS,
    ATOM_MB_ALBUM_TYPE,
    ATOM_MB_ARTIST_ID,
    ATOM_MB_RELEASE_GROUP_ID,
    ATOM_MB_RELEASE_TRACK_ID,
    ATOM_MB_TRACK_ID,
    ATOM_MEDIA,
    ATOM_ORIGINAL_DATE,
    ATOM_ORIGINAL_YEAR,
    ATOM_SCRIPT,
    ATOM_TITLE,
    ATOM_TRACK_NUM,
    LEGACY_RELEASE_ID,
    TagMismatchError,
)
from harmonist.transforms import TaggingChoices
from test.conftest import FIXTURES_DIR
from test.helpers import keep_one, write_picard_video


def _update_artwork(
    album_dir: Path,
    release: dict,
    cover_path: Path | None,
    *,
    files: list[Path] | None = None,
    overwrite_art: bool = False,
) -> int:
    """What the Artwork section's button does, from files rather than a page:
    decide the album's plan, then apply all of it (#418, #469). Returns how many
    files changed — zero once the winner is everywhere."""
    from harmonist import album_files, cover_art

    paths = files if files is not None else album_files.audio_files(album_dir)
    archive = cover_art.cached_front(release["id"])
    plan = tagger.decide_artwork(
        album_dir, paths, cover_path, archive=archive, overwrite_art=overwrite_art
    )
    return tagger.apply_artwork(
        album_dir, plan, files=paths, cover_path=cover_path, archive=archive
    ).changed


def _release_2_tracks() -> dict:
    """Build a synthetic 2-track MB release dict with all the trimmings."""
    return {
        "id": "rel-aaa",
        "title": "Test Album",
        "status": "Official",
        "country": "GB",
        "date": "2021-06-15",
        "barcode": "0123456789012",
        "asin": "B00ASIN1234",
        "text-representation": {"language": "eng", "script": "Latn"},
        "artist-credit": [
            {
                "artist": {
                    "id": "art-aaa",
                    "name": "Test Artist",
                    "sort-name": "Test Artist, The",
                },
                "name": "Test Artist",
            },
        ],
        "release-group": {
            "id": "rg-aaa",
            "primary-type": "Album",
            "first-release-date": "2019-01-01",
        },
        "label-info-list": [
            {"label": {"name": "Test Label"}, "catalog-number": "CAT-001"},
        ],
        "medium-list": [
            {
                "position": "1",
                "format": "Digital Media",
                "track-list": [
                    {
                        "id": "rt-001",
                        "position": "1",
                        "title": "Track 1",
                        "recording": {
                            "id": "rec-001",
                            "title": "Track 1",
                            "isrc-list": ["GBTEST2100001"],
                        },
                    },
                    {
                        "id": "rt-002",
                        "position": "2",
                        "title": "Track 2",
                        "recording": {"id": "rec-002", "title": "Track 2"},
                        "artist-credit": [
                            {
                                "artist": {
                                    "id": "art-bbb",
                                    "name": "Featured Artist",
                                    "sort-name": "Featured Artist",
                                },
                                "name": "Featured Artist",
                            },
                            # musicbrainzngs emits join phrases as bare strings.
                            " feat. ",
                            {
                                "artist": {
                                    "id": "art-ccc",
                                    "name": "Other",
                                    "sort-name": "Other, The",
                                },
                                "name": "Other",
                            },
                        ],
                    },
                ],
            }
        ],
    }


def _atom_str(audio: MP4, atom: str) -> str:
    return audio[atom][0].decode("utf-8")


def _atom_strs(audio: MP4, atom: str) -> list[str]:
    return [v.decode("utf-8") for v in audio[atom]]


def test_tag_album_writes_audit_records(album_with_tracks, tmp_path):
    """Tag writing replaces information in every audio file, so the review gate's
    audit rule covers it — yet it produced no records at all until #86. One album
    line naming what was attempted, then one per track actually written."""
    from harmonist import activity_store
    from harmonist.activity_store import Source

    activity_store.init(tmp_path / "audit.db")
    album_dir = album_with_tracks(2)
    tagger.tag_album(album_dir, _release_2_tracks())

    rows = [e.message for e in activity_store.recent(50, source=Source.AUDIT)]
    album_line = next(m for m in rows if m.startswith("tag.album"))
    assert "release=rel-aaa" in album_line
    assert "tracks=2" in album_line
    assert "mode=full" in album_line

    tracks = [m for m in rows if m.startswith("tag.track")]
    assert len(tracks) == 2
    assert any("01 Track 1.m4a" in m for m in tracks)


def _detail():
    """Every stored tag-change record, in the order it was written.

    Goes to the table directly for the ids because `recent()` deliberately
    doesn't expose row ids — the page gets them from the join, not the feed.
    """
    from harmonist import activity_store

    conn = activity_store._ensure()
    ids = [r[0] for r in conn.execute("SELECT event_id FROM tag_changes ORDER BY event_id")]
    detail = activity_store.tag_changes_for(ids)
    return [detail[i] for i in ids]


def test_tagging_records_every_field_it_set_on_an_untagged_album(album_with_tracks, tmp_path):
    """The first tag of an untagged album records each field as absent-to-value,
    per file. That is what a revert would need to strip it all back off."""
    from harmonist import activity_store

    activity_store.init(tmp_path / "audit.db")
    album_dir = album_with_tracks(2)
    tagger.tag_album(album_dir, _release_2_tracks())

    rows = _detail()
    assert len(rows) == 2  # one per file, not one per album
    first = rows[0]
    assert first.changes["title"][0] is None  # absent before
    assert first.changes["title"][1] == "Track 1"
    assert first.changes["album"] == [None, "Test Album"]
    # Identity travels with the record so a later revert can find the file
    # again after a rename or a renumber.
    assert first.position == "1"
    assert first.track_ref is not None
    assert first.rec_ref is not None


def test_retagging_the_same_release_records_nothing(album_with_tracks, tmp_path):
    """The no-op case, and the reason the gardener (#32) won't flood history:
    a re-tag that finds MusicBrainz unchanged writes no detail at all."""
    from harmonist import activity_store

    activity_store.init(tmp_path / "audit.db")
    album_dir = album_with_tracks(2)
    release = _release_2_tracks()

    tagger.tag_album(album_dir, release)
    after_first = len(_detail())
    tagger.tag_album(album_dir, release)

    assert len(_detail()) == after_first
    # The album line still records that it ran — silence is about the per-field
    # detail, not about hiding that Harmonist touched the files.
    from harmonist.activity_store import Source

    album_lines = [
        e.message
        for e in activity_store.recent(50, source=Source.AUDIT)
        if e.message.startswith("tag.album")
    ]
    assert len(album_lines) == 2


def test_tagging_records_a_field_the_new_release_removed(album_with_tracks, tmp_path):
    """#149 made a re-tag REMOVE tags the new release lacks. This is what makes
    that removal visible: without it the audit says a track was rewritten but
    not that its label was taken away."""
    from harmonist import activity_store

    activity_store.init(tmp_path / "audit.db")
    album_dir = album_with_tracks(2)
    with_label = _release_2_tracks()
    tagger.tag_album(album_dir, with_label)
    before = len(_detail())

    tagger.tag_album(album_dir, {**with_label, "label-info-list": []})

    removals = _detail()[before:]
    assert len(removals) == 2
    assert removals[0].changes["label"][1] in (None, [])
    assert removals[0].changes["label"][0]  # there WAS a label, and we know it
    # Only what changed — the untouched fields stay out of the record.
    assert "title" not in removals[0].changes


def test_tagging_records_artwork_replacement_by_digest(album_with_tracks, tmp_path):
    """Artwork isn't an owned tag, but replacing it is destructive and belongs
    in the record. The digests are what #131 will store the images under."""
    from harmonist import activity_store, artwork_store
    from harmonist.formats import owned

    activity_store.init(tmp_path / "audit.db")
    # Somewhere to keep what the replacement below destroys — without one it
    # is refused outright (#470).
    artwork_store.configure(tmp_path / "artwork")
    album_dir = album_with_tracks(2)
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(b"\xff\xd8\xff" + b"first" * 40)

    tagger.tag_and_artwork(album_dir, _release_2_tracks(), cover)
    # Tags and artwork are separate writes since #481, and separately recorded:
    # the artwork rides on `apply_artwork`'s own record rather than the tag.track
    # line, which now carries only fields. Same shape as before, which is what
    # keeps a single Undo over the pair — so this asks for the artwork record by
    # what it holds rather than by where it lands among the tagging's.
    first = next(d.changes[owned.ARTWORK] for d in _detail() if owned.ARTWORK in d.changes)
    assert first[0] is None  # no embedded art before
    assert len(first[1]) == 64  # sha256 hex

    # Replacing it is the ARTWORK ACTION's job now, not a re-tag's (#418) — but
    # the record it leaves is the same shape, which is what keeps one Undo.
    newer = tmp_path / "cover2.jpg"
    newer.write_bytes(b"\xff\xd8\xff" + b"second" * 40)
    before = len(_detail())
    # Asked for explicitly: a better folder cover is a layout rather than an
    # upgrade since #479, so replacing embedded art is something you request.
    _update_artwork(album_dir, _release_2_tracks(), newer, overwrite_art=True)

    replaced = _detail()[before:][0].changes[owned.ARTWORK]
    assert replaced[0] == first[1]  # what was there is what we recorded before
    assert replaced[1] != replaced[0]


def test_planning_tags_alone_does_not_read_the_files_artwork(
    album_with_tracks, tmp_path, monkeypatch
):
    """With artwork out of scope nothing about it can change, and reading it
    would be a wasted pass over every file — on the gardener's path, which
    plans every album in the library (#44, #74, #448).

    A TAGGING does read it now, even with no folder cover: the album's own
    image is what a missing cover is created from (#469). This is the path
    where that read would be pure waste."""
    from harmonist import formats

    reads: list[str] = []
    real = formats.read_cover

    def counting_read_cover(path):
        reads.append(path.name)
        return real(path)

    monkeypatch.setattr(formats, "read_cover", counting_read_cover)

    album_dir = album_with_tracks(2)
    tagger.plan_album(album_dir, _release_2_tracks(), artwork=False)

    assert reads == []


def _cover(tmp_path, name: str, body: bytes):
    p = tmp_path / name
    p.write_bytes(b"\xff\xd8\xff" + body)
    return p


def test_replacing_embedded_art_keeps_a_copy_of_what_it_destroyed(album_with_tracks, tmp_path):
    """#131: embedding a cover overwrites whatever the track carried, and until
    now that image was simply gone. The copy is what makes it undoable.

    Replacing is the artwork action's since #418 — a tagging fills gaps — so
    that is what does the overwriting here."""
    from harmonist import activity_store, artwork_store, formats

    activity_store.init(tmp_path / "audit.db")
    artwork_store.configure(tmp_path / "artwork")
    album_dir = album_with_tracks(2)

    tagger.tag_and_artwork(album_dir, _release_2_tracks(), _cover(tmp_path, "a.jpg", b"first" * 40))
    original = formats.read_cover(min(album_dir.iterdir()))
    assert original is not None
    was = artwork_store.digest(original[0])

    _update_artwork(
        album_dir,
        _release_2_tracks(),
        _cover(tmp_path, "b.jpg", b"second" * 40),
        overwrite_art=True,
    )

    kept = artwork_store.path_for(was)
    assert kept is not None, "the overwritten image was not kept"
    assert kept.read_bytes() == original[0]


def test_the_shared_cover_of_an_album_is_kept_once_not_once_per_track(album_with_tracks, tmp_path):
    from harmonist import activity_store, artwork_store

    activity_store.init(tmp_path / "audit.db")
    artwork_store.configure(tmp_path / "artwork")
    album_dir = album_with_tracks(2)

    tagger.tag_and_artwork(album_dir, _release_2_tracks(), _cover(tmp_path, "a.jpg", b"first" * 40))
    _update_artwork(
        album_dir,
        _release_2_tracks(),
        _cover(tmp_path, "b.jpg", b"second" * 40),
        overwrite_art=True,
    )

    assert len(list((tmp_path / "artwork").iterdir())) == 1


def test_a_tagging_keeps_nothing_it_does_not_overwrite(album_with_tracks, tmp_path):
    """The other side of the same rule. A tagging fills gaps and replaces
    nothing (#418), so an image it leaves in place is not being destroyed and
    has no business in the store — whose size cap it would spend, evicting the
    backups of changes that really did happen."""
    from harmonist import activity_store, artwork_store

    activity_store.init(tmp_path / "audit.db")
    artwork_store.configure(tmp_path / "artwork")
    album_dir = album_with_tracks(2)

    tagger.tag_and_artwork(album_dir, _release_2_tracks(), _cover(tmp_path, "a.jpg", b"first" * 40))
    tagger.tag_and_artwork(
        album_dir, _release_2_tracks(), _cover(tmp_path, "b.jpg", b"second" * 40)
    )

    assert not (tmp_path / "artwork").exists() or not list((tmp_path / "artwork").iterdir())


def test_re_tagging_with_the_same_cover_keeps_nothing(album_with_tracks, tmp_path):
    """Nothing is being destroyed, so nothing is backed up — and the doomed-art
    pass does no reads at all."""
    from harmonist import activity_store, artwork_store

    activity_store.init(tmp_path / "audit.db")
    artwork_store.configure(tmp_path / "artwork")
    album_dir = album_with_tracks(2)
    cover = _cover(tmp_path, "a.jpg", b"first" * 40)

    tagger.tag_and_artwork(album_dir, _release_2_tracks(), cover)
    tagger.tag_and_artwork(album_dir, _release_2_tracks(), cover)

    assert not (tmp_path / "artwork").exists() or not list((tmp_path / "artwork").iterdir())


def test_art_that_is_preserved_rather_than_replaced_is_not_backed_up(album_with_tracks, tmp_path):
    """Per-track art cancels the embed, so nothing is destroyed. Backing it up
    anyway would fill the store with images that were never at risk — which is
    why the copy happens AFTER that decision, not during the digest pass."""
    from harmonist import activity_store, artwork_store, formats
    from harmonist.formats.types import TagSet

    activity_store.init(tmp_path / "audit.db")
    artwork_store.configure(tmp_path / "artwork")
    album_dir = album_with_tracks(2)

    # Give the two tracks DIFFERENT embedded images.
    for i, path in enumerate(sorted(album_dir.iterdir())):
        formats.write_tags(
            path,
            TagSet(
                mb_album_id="m",
                album="A",
                album_artist="AA",
                title="T",
                artist="Ar",
                track_num=i + 1,
                track_total=2,
            ),
            b"\xff\xd8\xff" + f"per-track-{i}".encode() * 20,
        )

    tagger.tag_and_artwork(
        album_dir, _release_2_tracks(), _cover(tmp_path, "album.jpg", b"x" * 100)
    )

    assert not (tmp_path / "artwork").exists() or not list((tmp_path / "artwork").iterdir())


def test_tag_album_audits_the_album_line_before_writing(album_with_tracks, tmp_path, monkeypatch):
    """Recorded BEFORE the loop, per the gate's "before/as it acts": a crash
    part-way must leave evidence of what was attempted, not silence."""
    from harmonist import activity_store, formats
    from harmonist.activity_store import Source

    activity_store.init(tmp_path / "audit.db")
    album_dir = album_with_tracks(2)

    def boom(*a, **kw):
        raise OSError("disk died mid-write")

    monkeypatch.setattr(formats, "write_tags", boom)
    with pytest.raises(OSError):
        tagger.tag_album(album_dir, _release_2_tracks())

    rows = [e.message for e in activity_store.recent(50, source=Source.AUDIT)]
    assert any(m.startswith("tag.album") for m in rows), "no evidence of the attempt"
    assert not [m for m in rows if m.startswith("tag.track")]  # nothing was written


def test_tag_album_writes_all_album_atoms(album_with_tracks):
    album_dir = album_with_tracks(2)
    tagger.tag_album(album_dir, _release_2_tracks())

    track1 = MP4(album_dir / "01 Track 1.m4a")
    assert _atom_str(track1, ATOM_MB_ALBUM_ID) == "rel-aaa"
    assert _atom_strs(track1, ATOM_MB_ALBUM_ARTIST_ID) == ["art-aaa"]
    assert _atom_str(track1, ATOM_MB_RELEASE_GROUP_ID) == "rg-aaa"
    # Both lower-cased, matching Picard — see #290.
    assert _atom_str(track1, ATOM_MB_ALBUM_TYPE) == "album"
    assert _atom_str(track1, ATOM_MB_ALBUM_STATUS) == "official"
    assert _atom_str(track1, ATOM_MB_ALBUM_COUNTRY) == "GB"
    assert _atom_str(track1, ATOM_LABEL) == "Test Label"
    assert _atom_str(track1, ATOM_CATALOG) == "CAT-001"
    assert _atom_str(track1, ATOM_BARCODE) == "0123456789012"
    assert _atom_str(track1, ATOM_ASIN) == "B00ASIN1234"
    assert _atom_str(track1, ATOM_MEDIA) == "Digital Media"


def test_tag_album_writes_per_track_atoms(album_with_tracks):
    album_dir = album_with_tracks(2)
    tagger.tag_album(album_dir, _release_2_tracks())

    track1 = MP4(album_dir / "01 Track 1.m4a")
    track2 = MP4(album_dir / "02 Track 2.m4a")

    assert _atom_str(track1, ATOM_MB_TRACK_ID) == "rec-001"
    assert _atom_str(track1, ATOM_MB_RELEASE_TRACK_ID) == "rt-001"
    assert _atom_strs(track1, ATOM_ISRC) == ["GBTEST2100001"]
    assert _atom_str(track2, ATOM_MB_TRACK_ID) == "rec-002"
    assert _atom_str(track2, ATOM_MB_RELEASE_TRACK_ID) == "rt-002"
    # Track 2's recording has no ISRC → the atom is omitted.
    assert ATOM_ISRC not in track2


def test_tag_album_writes_standard_text_tags(album_with_tracks):
    album_dir = album_with_tracks(2)
    tagger.tag_album(album_dir, _release_2_tracks())

    track1 = MP4(album_dir / "01 Track 1.m4a")
    assert track1[ATOM_TITLE] == ["Track 1"]
    assert track1[ATOM_ALBUM] == ["Test Album"]
    assert track1[ATOM_ARTIST] == ["Test Artist"]
    assert track1[ATOM_ALBUM_ARTIST] == ["Test Artist"]
    assert track1[ATOM_DATE] == ["2021-06-15"]
    assert track1[ATOM_TRACK_NUM] == [(1, 2)]
    assert track1[ATOM_DISC_NUM] == [(1, 1)]


def test_tag_album_writes_sort_artists_original_date_script(album_with_tracks):
    album_dir = album_with_tracks(2)
    tagger.tag_album(album_dir, _release_2_tracks())

    track1 = MP4(album_dir / "01 Track 1.m4a")
    # Native sort atoms (Picard: soaa / soar)
    assert track1[ATOM_ALBUM_ARTIST_SORT] == ["Test Artist, The"]
    assert track1[ATOM_ARTIST_SORT] == ["Test Artist, The"]
    # Multi-value artists (freeform, no join phrases)
    assert _atom_strs(track1, ATOM_ARTISTS) == ["Test Artist"]
    # Original (release-group) date + derived year
    assert _atom_str(track1, ATOM_ORIGINAL_DATE) == "2019-01-01"
    assert _atom_str(track1, ATOM_ORIGINAL_YEAR) == "2019"
    # Script from text-representation
    assert _atom_str(track1, ATOM_SCRIPT) == "Latn"

    # Track 2's own artist-credit drives its sort + artists tags.
    track2 = MP4(album_dir / "02 Track 2.m4a")
    assert track2[ATOM_ARTIST_SORT] == ["Featured Artist feat. Other, The"]
    assert _atom_strs(track2, ATOM_ARTISTS) == ["Featured Artist", "Other"]


@pytest.mark.parametrize(
    "credit",
    [
        # The shape musicbrainzngs actually returns: join phrases are bare strings.
        pytest.param(
            [
                {"artist": {"name": "zakè", "sort-name": "zakè"}, "name": "zakè"},
                " & ",
                {"artist": {"name": "rhubiqs", "sort-name": "rhubiqs"}, "name": "rhubiqs"},
            ],
            id="sibling-string",
        ),
        # The JSON web service's shape, tolerated in case the client is swapped (#26).
        pytest.param(
            [
                {
                    "artist": {"name": "zakè", "sort-name": "zakè"},
                    "name": "zakè",
                    "joinphrase": " & ",
                },
                {"artist": {"name": "rhubiqs", "sort-name": "rhubiqs"}, "name": "rhubiqs"},
            ],
            id="joinphrase-key",
        ),
    ],
)
def test_artist_phrases_keep_the_join_phrase(credit):
    """#183: the sort phrase dropped the join phrase entirely, because it only read
    `joinphrase` off the dict — the shape musicbrainzngs never produces. Both walkers
    must agree, whichever shape the credit arrives in."""
    assert tagger._artist_phrase(credit) == "zakè & rhubiqs"
    assert tagger._artist_sort_phrase(credit) == "zakè & rhubiqs"
    assert tagger._artist_names(credit) == ["zakè", "rhubiqs"]


def test_a_collaboration_names_both_album_artists_on_every_track():
    """#322. `album_artist` is one joined phrase, so a player filing the album
    under BOTH artists has to guess where "zakè" ends and "rhubiqs" begins —
    the guess `artists` already removes at track level.

    Asserted through `tagsets_for` rather than on a helper, because the claim is
    that EVERY track carries the album-level list: it is derived from the release
    credit, so it cannot vary between tracks, and a per-track derivation would
    still pass a one-track assertion.
    """
    release = _release_2_tracks()
    release["artist-credit"] = [
        {"artist": {"id": "art-z", "name": "zakè", "sort-name": "zakè"}, "name": "zakè"},
        " & ",
        {"artist": {"id": "art-r", "name": "rhubiqs", "sort-name": "rhubiqs"}, "name": "rhubiqs"},
    ]

    tagsets = tagger.tagsets_for(release, TaggingChoices())

    assert [t.album_artists for t in tagsets] == [["zakè", "rhubiqs"], ["zakè", "rhubiqs"]]
    # The joined phrase is unchanged — the list is an addition, not a substitute.
    assert {t.album_artist for t in tagsets} == {"zakè & rhubiqs"}
    # Track 2 keeps its own credit in `artists`, which is what makes the two
    # fields different questions rather than one written twice.
    assert tagsets[1].artists == ["Featured Artist", "Other"]


def _various_artists_release() -> dict:
    """`_release_2_tracks` credited to MusicBrainz's Various Artists, with each
    track credited to its own artist — the shape of a real compilation."""
    release = _release_2_tracks()
    release["artist-credit"] = [
        {
            "artist": {
                "id": tagger.VARIOUS_ARTISTS_ID,
                "name": "Various Artists",
                "sort-name": "Various Artists",
            },
            "name": "Various Artists",
        },
    ]
    tracks = release["medium-list"][0]["track-list"]
    tracks[0]["artist-credit"] = [
        {"artist": {"id": "art-ccc", "name": "Kangding Ray", "sort-name": "Kangding Ray"}},
    ]
    return release


def test_a_various_artists_release_carries_the_compilation_flag():
    """#323. Without it Plex and every iTunes-lineage player shatter a VA
    compilation into one album per track artist.

    Album-scoped, so the flag is on EVERY track however the tracks are credited
    — which is the whole point: a player groups by what the files agree on.
    """
    tagsets = tagger.tagsets_for(_various_artists_release(), TaggingChoices())

    assert [t.compilation for t in tagsets] == [True, True]


def test_an_ordinary_release_carries_no_compilation_flag():
    """Absent, not False. Harmonist writes the tag only when set, so an album
    that stops being a compilation has it removed by the owned-set clear (#149)
    with no extra code — and `owned.as_flag` never produces a False that would
    read as a value and differ from MusicBrainz forever."""
    assert [t.compilation for t in tagger.tagsets_for(_release_2_tracks(), TaggingChoices())] == [
        None,
        None,
    ]


def test_every_label_and_catalogue_number_is_written(tmp_path):
    """#334. Picard collects EVERY `label-info` entry into two lists, and the
    two independently of each other (`picard/mbjson.py:756`,
    `label_info_from_node`). Co-releases and licensed reissues carry two labels
    routinely, and Harmonist kept only the first.
    """
    release = _release_2_tracks()
    release["label-info-list"] = [
        {"label": {"name": "Kompakt"}, "catalog-number": "KOM 001"},
        {"label": {"name": "Studio !K7"}, "catalog-number": "K7 999"},
    ]

    tags = tagger.tagsets_for(release, TaggingChoices())[0]

    assert tags.label == ["Kompakt", "Studio !K7"]
    assert tags.catalog_number == ["KOM 001", "K7 999"]


def test_a_catalogue_number_on_a_later_label_is_not_lost(tmp_path):
    """The half of #334 that fires on Harmonist's OWN output, not just adopted
    files.

    Both fields came off `label-info[0]`, so a release whose first entry names a
    label but carries no catalogue number — while a later entry has one — got no
    catalogue number written at all. Picard writes it, because it walks the two
    fields independently.
    """
    release = _release_2_tracks()
    release["label-info-list"] = [
        {"label": {"name": "Kompakt"}},
        {"label": {"name": "Kompakt"}, "catalog-number": "KOM 001"},
    ]

    tags = tagger.tagsets_for(release, TaggingChoices())[0]

    assert tags.catalog_number == ["KOM 001"]
    # Deduped, like Picard's — the same label named twice is one label.
    assert tags.label == ["Kompakt"]


def test_a_greatest_hits_release_by_one_artist_is_not_a_compilation():
    """The wrong turn this rule is most likely to take.

    MusicBrainz's release-group `compilation` SECONDARY TYPE describes the
    release group's nature, so a one-artist greatest-hits album carries it — and
    flagging one of those is precisely what makes a player split the album apart.
    The flag is about the release ARTIST, and nothing else.
    """
    release = _release_2_tracks()
    release["release-group"]["secondary-type-list"] = ["Compilation"]

    assert tagger.tagsets_for(release, TaggingChoices())[0].compilation is None


def test_a_band_merely_named_various_artists_is_not_flagged():
    """The identity is an id comparison, never a name match (review-gate item 2).

    Matching the string would guess at an identity MusicBrainz gives exactly —
    and would be wrong in both directions: it flags a real act with that name,
    and it misses a release credited to Various Artists in another language.
    """
    release = _release_2_tracks()
    release["artist-credit"] = [
        {
            "artist": {"id": "art-imposter", "name": "Various Artists", "sort-name": "V"},
            "name": "Various Artists",
        },
    ]

    assert tagger.tagsets_for(release, TaggingChoices())[0].compilation is None


def test_tag_album_track_artist_credit_overrides_release(album_with_tracks):
    """Track 2 has its own artist-credit; should be used for ©ART and Artist Id atom."""
    album_dir = album_with_tracks(2)
    tagger.tag_album(album_dir, _release_2_tracks())

    track2 = MP4(album_dir / "02 Track 2.m4a")
    assert track2[ATOM_ARTIST] == ["Featured Artist feat. Other"]
    assert _atom_strs(track2, ATOM_MB_ARTIST_ID) == ["art-bbb", "art-ccc"]
    # Album-artist remains the release's primary
    assert track2[ATOM_ALBUM_ARTIST] == ["Test Artist"]


def test_tag_album_prefers_track_title_over_recording_title(album_with_tracks):
    """Regression for #27: the per-release track title wins over the recording
    title. After an editor applies MB featured-artist style, the guest moves out
    of the *track* title into the artist credit while the *recording* title keeps
    its original form — re-tagging must write the track title, not the stale
    recording title."""
    album_dir = album_with_tracks(2)
    release = _release_2_tracks()
    # Track 1: release track title differs from its recording title.
    release["medium-list"][0]["track-list"][0]["title"] = "Ground Glass"
    release["medium-list"][0]["track-list"][0]["recording"]["title"] = (
        "Ground Glass /w Foxes in Fiction"
    )
    tagger.tag_album(album_dir, release)

    track1 = MP4(album_dir / "01 Track 1.m4a")
    assert track1[ATOM_TITLE] == ["Ground Glass"]


def test_tag_album_falls_back_to_recording_title(album_with_tracks):
    """When a track carries no per-release title of its own, fall back to the
    recording title rather than writing an empty title."""
    album_dir = album_with_tracks(2)
    release = _release_2_tracks()
    del release["medium-list"][0]["track-list"][0]["title"]
    release["medium-list"][0]["track-list"][0]["recording"]["title"] = "Recording Only"
    tagger.tag_album(album_dir, release)

    track1 = MP4(album_dir / "01 Track 1.m4a")
    assert track1[ATOM_TITLE] == ["Recording Only"]


def test_tag_album_removes_legacy_release_id(album_with_tracks):
    album_dir = album_with_tracks(1)
    f = album_dir / "01 Track 1.m4a"
    audio = MP4(f)
    audio[LEGACY_RELEASE_ID] = [b"old-broken-mbid"]
    audio.save()

    tagger.tag_album(album_dir, _single_track_release())
    audio2 = MP4(f)
    assert LEGACY_RELEASE_ID not in audio2


def test_tag_album_preserves_comment_atom(album_with_tracks):
    album_dir = album_with_tracks(1)
    f = album_dir / "01 Track 1.m4a"
    audio = MP4(f)
    audio[ATOM_COMMENT] = ["https://myartist.bandcamp.com/album/y"]
    audio.save()

    tagger.tag_album(album_dir, _single_track_release())
    audio2 = MP4(f)
    assert audio2[ATOM_COMMENT] == ["https://myartist.bandcamp.com/album/y"]


def test_tag_album_idempotent(album_with_tracks):
    """Running twice produces the same atom values — no duplication, no error."""
    album_dir = album_with_tracks(1)
    rel = _single_track_release()

    tagger.tag_album(album_dir, rel)
    audio_first = dict(MP4(album_dir / "01 Track 1.m4a"))
    tagger.tag_album(album_dir, rel)
    audio_second = dict(MP4(album_dir / "01 Track 1.m4a"))

    assert audio_first == audio_second


def test_tag_album_count_mismatch_raises(album_with_tracks):
    album_dir = album_with_tracks(3)  # 3 files
    with pytest.raises(TagMismatchError):
        tagger.tag_album(album_dir, _single_track_release())


def test_tag_album_embeds_cover_art(album_with_tracks, tmp_path):
    album_dir = album_with_tracks(1)
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(_minimal_jpeg())

    tagger.tag_and_artwork(album_dir, _single_track_release(), cover_path=cover)
    audio = MP4(album_dir / "01 Track 1.m4a")
    assert ATOM_COVER in audio
    assert len(audio[ATOM_COVER]) == 1
    assert bytes(audio[ATOM_COVER][0]) == _minimal_jpeg()


def test_tag_album_no_cover_when_path_none(album_with_tracks):
    album_dir = album_with_tracks(1)
    tagger.tag_album(album_dir, _single_track_release())
    audio = MP4(album_dir / "01 Track 1.m4a")
    assert ATOM_COVER not in audio


def _embed_cover(path, data: bytes) -> None:
    audio = MP4(path)
    audio[ATOM_COVER] = [MP4Cover(data, imageformat=MP4Cover.FORMAT_JPEG)]
    audio.save()


def _append_cover(path, data: bytes) -> None:
    """Add a SECOND embedded picture behind the cover, as another tag editor
    would (#489). The cover stays first, which is the one Harmonist reads."""
    audio = MP4(path)
    audio[ATOM_COVER] = [*audio[ATOM_COVER], MP4Cover(data, imageformat=MP4Cover.FORMAT_JPEG)]
    audio.save()


def test_tag_album_preserves_per_track_artwork(album_with_tracks, tmp_path):
    """DATA SAFETY: tracks with DIFFERENT embedded covers (per-track art, e.g. a
    compilation) are preserved — the album cover is NOT embedded over them."""
    album_dir = album_with_tracks(2)
    art_a = _minimal_jpeg()
    art_b = _minimal_jpeg() + b"_different"
    _embed_cover(album_dir / "01 Track 1.m4a", art_a)
    _embed_cover(album_dir / "02 Track 2.m4a", art_b)
    new_cover = tmp_path / "cover.jpg"
    new_cover.write_bytes(b"\xff\xd8\xff\xe0NEW_ALBUM_COVER\xff\xd9")

    tagger.tag_and_artwork(album_dir, _release_2_tracks(), cover_path=new_cover)

    assert bytes(MP4(album_dir / "01 Track 1.m4a")[ATOM_COVER][0]) == art_a  # preserved
    assert bytes(MP4(album_dir / "02 Track 2.m4a")[ATOM_COVER][0]) == art_b  # preserved


def test_keeping_per_track_artwork_is_not_a_warning(album_with_tracks, tmp_path):
    """#670: per-track artwork is user data and nothing overwrites it, so a
    tagging that keeps it has done what it promises — not found something wrong.

    It used to warn on every tagging that wrote tags (#260, #272), naming a
    "replace artwork" remedy no page offers and claiming a folder cover was
    written when the album already had one. A tags-only re-tag of a compilation
    put that in the album's History each time. The album's Artwork section, and
    a confirmation's artwork review, are where the kept sleeves are shown.
    """
    from datetime import UTC, datetime

    from harmonist import activity, activity_store
    from harmonist import sidecar as sidecar_mod
    from harmonist.models import Sidecar

    activity_store.init(tmp_path / "activity.db")
    activity.install_log_handler()
    album_dir = album_with_tracks(2)
    sidecar_mod.write(
        album_dir, Sidecar(mb_release_id="rel-aaa", tagged_at=datetime(2026, 1, 1, tzinfo=UTC))
    )
    _embed_cover(album_dir / "01 Track 1.m4a", _minimal_jpeg())
    _embed_cover(album_dir / "02 Track 2.m4a", _minimal_jpeg() + b"_different")
    (album_dir / "cover.jpg").write_bytes(_minimal_jpeg())

    outcome = tagger.tag_and_artwork(album_dir, _release_2_tracks())

    assert outcome.tags_changed  # the tagging that used to announce it
    assert [e.message for e in activity_store.album_history("rel-aaa") if e.level != "info"] == []


def test_tag_album_overwrite_art_forces_replacement(album_with_tracks, tmp_path):
    """overwrite_art=True is the explicit override: embed the album cover even over
    differing per-track art — provided what it overwrites can be kept (#470)."""
    from harmonist import artwork_store

    artwork_store.configure(tmp_path / "artwork")
    album_dir = album_with_tracks(2)
    _embed_cover(album_dir / "01 Track 1.m4a", _minimal_jpeg())
    _embed_cover(album_dir / "02 Track 2.m4a", _minimal_jpeg() + b"_different")
    new = b"\xff\xd8\xff\xe0FORCED\xff\xd9"
    new_cover = tmp_path / "cover.jpg"
    new_cover.write_bytes(new)

    tagger.tag_and_artwork(album_dir, _release_2_tracks(), cover_path=new_cover, overwrite_art=True)

    assert bytes(MP4(album_dir / "01 Track 1.m4a")[ATOM_COVER][0]) == new
    assert bytes(MP4(album_dir / "02 Track 2.m4a")[ATOM_COVER][0]) == new


def test_tagging_fills_the_gap_and_leaves_the_rest(album_with_tracks, tmp_path):
    """A tagging fills tracks carrying nothing and replaces nothing (#418).

    'Missing on some tracks' is not per-track art, so there IS a cover to write —
    but only where there is a hole. The track that already had an image keeps
    it; improving that one is the artwork action's job."""
    album_dir = album_with_tracks(2)
    had = _minimal_jpeg()
    _embed_cover(album_dir / "01 Track 1.m4a", had)  # track 2 has none
    new = b"\xff\xd8\xff\xe0UNIFORM\xff\xd9"
    new_cover = tmp_path / "cover.jpg"
    new_cover.write_bytes(new)

    tagger.tag_and_artwork(album_dir, _release_2_tracks(), cover_path=new_cover)

    assert bytes(MP4(album_dir / "01 Track 1.m4a")[ATOM_COVER][0]) == had  # untouched
    # Filled from the album's OWN image, not from the folder cover (#479): the
    # filled track then matches its siblings instead of standing out from them.
    assert bytes(MP4(album_dir / "02 Track 2.m4a")[ATOM_COVER][0]) == had


def test_the_artwork_action_replaces_what_a_tagging_would_not(album_with_tracks, tmp_path):
    """The other half of the same album: the action does replace — when asked.
    Since #479 a better folder cover no longer proposes it by itself, so this
    is the explicit request that does."""
    from harmonist import artwork_store

    artwork_store.configure(tmp_path / "artwork")
    album_dir = album_with_tracks(2)
    _embed_cover(album_dir / "01 Track 1.m4a", _minimal_jpeg())
    new = b"\xff\xd8\xff\xe0UNIFORM\xff\xd9"
    new_cover = tmp_path / "cover.jpg"
    new_cover.write_bytes(new)

    changed = _update_artwork(album_dir, _release_2_tracks(), new_cover, overwrite_art=True)

    assert changed == 2
    assert bytes(MP4(album_dir / "01 Track 1.m4a")[ATOM_COVER][0]) == new
    assert bytes(MP4(album_dir / "02 Track 2.m4a")[ATOM_COVER][0]) == new


def test_the_artwork_action_touches_no_tags(album_with_tracks, tmp_path):
    """Pressing a button about images must not quietly re-tag an album — which
    is the whole point of separating them (#418)."""
    from harmonist import artwork_store

    artwork_store.configure(tmp_path / "artwork")
    album_dir = album_with_tracks(1)
    track = album_dir / "01 Track 1.m4a"
    audio = MP4(track)
    audio[ATOM_TITLE] = ["A title MusicBrainz disagrees with"]
    audio.save()
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(b"\xff\xd8\xff\xe0NEW\xff\xd9")

    _update_artwork(album_dir, _single_track_release(), cover)

    assert MP4(track)[ATOM_TITLE] == ["A title MusicBrainz disagrees with"]


def test_the_artwork_action_is_idempotent(album_with_tracks, tmp_path):
    """A second press finds the winner already everywhere and writes nothing."""
    from harmonist import artwork_store

    artwork_store.configure(tmp_path / "artwork")
    album_dir = album_with_tracks(2)
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(b"\xff\xd8\xff\xe0ONLY\xff\xd9")

    first = _update_artwork(album_dir, _release_2_tracks(), cover)
    second = _update_artwork(album_dir, _release_2_tracks(), cover)

    assert first == 2
    assert second == 0


def test_tag_album_returns_count(album_with_tracks):
    album_dir = album_with_tracks(2)
    n = tagger.tag_album(album_dir, _release_2_tracks())
    assert n == 2


# ---------- incomplete-mode tagging ----------


def test_tag_album_incomplete_allows_fewer_files_than_tracks(album_with_tracks):
    """incomplete=True bypasses the count-mismatch raise."""
    album_dir = album_with_tracks(1)  # 1 file
    n = tagger.tag_album(album_dir, _release_2_tracks(), incomplete=True)
    assert n == 1
    audio = MP4(album_dir / "01 Track 1.m4a")
    # The single on-disk file should be tagged with the album MBID
    assert _atom_str(audio, ATOM_MB_ALBUM_ID) == "rel-aaa"


def test_tag_album_incomplete_still_raises_when_too_many_files(album_with_tracks):
    """file_count > track_count needs an assignment review — still raises
    even in incomplete mode.
    """
    album_dir = album_with_tracks(3)  # 3 files, release has 1 track
    with pytest.raises(TagMismatchError, match="exceeds"):
        tagger.tag_album(album_dir, _single_track_release(), incomplete=True)


def test_tag_album_incomplete_uses_positional_fallback_without_lengths(
    album_with_tracks,
):
    """With no track lengths in the MB release, incomplete-mode assigns
    files positionally — file 0 → MB track 0.
    """
    album_dir = album_with_tracks(1)  # one file
    tagger.tag_album(album_dir, _release_2_tracks(), incomplete=True)
    audio = MP4(album_dir / "01 Track 1.m4a")
    # MB track 0 ("Track 1") should be the assignment
    assert _atom_str(audio, ATOM_MB_TRACK_ID) == "rec-001"


def test_tag_album_incomplete_ignores_length_similarity(album_with_tracks):
    """Length is not an identity (#232).

    The sine.m4a fixture is ~1000ms. Track 1 is 10s and track 2 is 1s, so the
    old rule assigned this file to track 2 on the strength of its duration —
    against a file that says nothing about which track it is, where file order
    is the only thing on offer that isn't invention. Two tracks of one length
    are ordinary on a real release, and being wrong here writes another track's
    title and ids into the file.
    """
    album_dir = album_with_tracks(1)
    release = _release_2_tracks()
    release["medium-list"][0]["track-list"][0]["recording"]["length"] = "10000"
    release["medium-list"][0]["track-list"][1]["recording"]["length"] = "1000"

    tagger.tag_album(album_dir, release, incomplete=True)

    audio = MP4(album_dir / "01 Track 1.m4a")
    assert _atom_str(audio, ATOM_MB_TRACK_ID) == "rec-001"


def test_tag_album_incomplete_is_idempotent(album_with_tracks):
    """Twice is the same as once, across the rung change that the first run
    causes: the file starts with no id and is placed by file order, the tagging
    writes that slot's id into it, and the second run then reads the id and
    reaches the same slot by a different rung.

    (Which also means a placement the user disagrees with is now written down
    rather than re-derived. #136 is where overruling it belongs — it does not
    become harder to correct, but it does become explicit.)
    """
    album_dir = album_with_tracks(1)
    release = _release_2_tracks()

    tagger.tag_album(album_dir, release, incomplete=True)
    first = dict(MP4(album_dir / "01 Track 1.m4a"))
    tagger.tag_album(album_dir, release, incomplete=True)

    assert dict(MP4(album_dir / "01 Track 1.m4a")) == first


def test_tag_album_incomplete_assigns_by_release_track_id(album_with_tracks):
    """A file that already names its slot is tagged as that slot, wherever it
    sits in the folder — the rung that isn't a guess.

    Positional would call this file track 1; it says it is track 2, in the only
    terms that can't be argued with, and it is the only file present.
    """
    album_dir = album_with_tracks(1)
    f = album_dir / "01 Track 1.m4a"
    audio = MP4(f)
    audio[ATOM_MB_RELEASE_TRACK_ID] = [b"rt-002"]
    audio.save()

    tagger.tag_album(album_dir, _release_2_tracks(), incomplete=True)

    tagged = MP4(f)
    assert _atom_str(tagged, ATOM_MB_TRACK_ID) == "rec-002"
    assert tagged[ATOM_TITLE][0] == "Track 2"


def test_tag_album_incomplete_prefers_the_id_over_the_number(album_with_tracks):
    """The TISM case, in miniature: the file's disc/track numbers are stale
    because MusicBrainz renumbered the release, and its id is not. The id wins,
    so the numbers get corrected instead of deciding where the file goes."""
    album_dir = album_with_tracks(1)
    f = album_dir / "01 Track 1.m4a"
    audio = MP4(f)
    audio[ATOM_MB_RELEASE_TRACK_ID] = [b"rt-002"]
    audio["trkn"] = [(1, 2)]  # stale: it says track 1
    audio.save()

    tagger.tag_album(album_dir, _release_2_tracks(), incomplete=True)

    tagged = MP4(f)
    assert _atom_str(tagged, ATOM_MB_TRACK_ID) == "rec-002"
    assert tagged["trkn"][0][0] == 2, "and the stale number is rewritten"


# -- helpers used in multiple tests --


def _single_track_release() -> dict:
    return {
        "id": "rel-aaa",
        "title": "Test Album",
        "status": "Official",
        "artist-credit": [
            {"artist": {"id": "art-aaa", "name": "Test Artist"}, "name": "Test Artist"},
        ],
        "release-group": {"id": "rg-aaa", "primary-type": "Album"},
        "medium-list": [
            {
                "position": "1",
                "track-list": [
                    {
                        "id": "rt-001",
                        "position": "1",
                        "title": "Track 1",
                        "recording": {"id": "rec-001", "title": "Track 1"},
                    },
                ],
            }
        ],
    }


def _minimal_jpeg() -> bytes:
    """Arbitrary bytes with a JPEG magic header — mutagen doesn't validate."""
    return b"\xff\xd8\xff\xe0" + b"FAKE_JPEG_BODY" * 8 + b"\xff\xd9"


# ---------- undoing a tagging (#157) ----------


def _plan(last: int | None = None):
    """The revert plan for the tagging that just ran, built the way the route
    builds it — from the stored records, through the shared grouping.

    `last` takes only the final N records, which is how a test with more than one
    tagging names the most recent one. `_detail()` returns every stored record,
    and `activity_store.clear()` does not remove them (#165), so slicing is the
    honest way to say "the tagging that just ran" here. The route doesn't need
    this — it groups by action id.
    """
    from harmonist import tag_history

    records = _detail()
    return tag_history.revert_plan(records[-last:] if last else records)


SINE_M4A = Path(__file__).parent / "fixtures" / "sine.m4a"


def _release_2_tracks_same_title() -> dict:
    """Both tracks called "Intro" — the case where a mis-addressed Undo doesn't
    merely skip a file but writes the other disc's old title onto it: the value
    the record says the tagging wrote is on both files, so neither looks stale."""
    release = _release_2_tracks()
    for track in release["medium-list"][0]["track-list"]:
        track["title"] = "Intro"
        track["recording"]["title"] = "Intro"
    return release


def _split_album(tmp_path, *, names=("01.m4a", "01.m4a")):
    """A two-disc album whose discs sit in sibling directories — the layout #197
    made an album — with a title on each file to put back."""
    root = tmp_path / "Artist" / "Split Album"
    files = []
    for i, (disc, name) in enumerate(zip(("CD1", "CD2"), names, strict=True), start=1):
        d = root / disc
        d.mkdir(parents=True)
        f = d / name
        shutil.copy(SINE_M4A, f)
        formats_mod.write_owned(f, {**formats_mod.read_owned(f), "title": f"Intro {i}"})
        files.append(f)
    return root / "CD1", files


def test_undo_restores_each_disc_from_a_record_that_names_it(tmp_path):
    """#423. Two discs in sibling directories, and both their files called
    `01.m4a`: every record said `01.m4a`, so an Undo resolved both against the
    primary directory. It reported one file restored, no stale fields, and had
    put disc 2's title on disc 1 — a confident lie about the user's tags, with
    the other file left as the tagging wrote it."""
    from harmonist import activity_store

    activity_store.init(tmp_path / "audit.db")
    cd1, files = _split_album(tmp_path)

    tagger.tag_album(cd1, _release_2_tracks_same_title(), files=files)
    assert [formats_mod.read_owned(f)["title"] for f in files] == ["Intro", "Intro"]

    outcome = tagger.revert_tags(cd1, _plan(), paths=[f.parent for f in files])

    assert [formats_mod.read_owned(f)["title"] for f in files] == ["Intro 1", "Intro 2"]
    assert outcome.files == 2
    # And the album's identity came off BOTH discs. `_identity_revert` enumerated
    # the primary directory alone, so disc 2 read as a file the plan didn't cover
    # — the all-or-nothing rule declining on an album that was in fact complete.
    assert outcome.release_id_reverted is True
    assert [formats_mod.read_owned(f)["mb_album_id"] for f in files] == [None, None]


def test_undo_reaches_a_second_disc_whose_filenames_differ(tmp_path):
    """The same bug's other face: with distinct names there was nothing to
    collide, and the record still resolved against the primary directory — so
    the undo failed outright rather than reaching disc 2 where it lives."""
    from harmonist import activity_store

    activity_store.init(tmp_path / "audit.db")
    cd1, files = _split_album(tmp_path, names=("01.m4a", "02.m4a"))

    tagger.tag_album(cd1, _release_2_tracks_same_title(), files=files)
    outcome = tagger.revert_tags(cd1, _plan(), paths=[f.parent for f in files])

    assert [formats_mod.read_owned(f)["title"] for f in files] == ["Intro 1", "Intro 2"]
    assert outcome.files == 2


def test_undo_refuses_a_record_that_could_mean_either_disc(tmp_path):
    """A record written before this fix names `01.m4a` and two files answer to
    it. There is no way to tell which, and writing to the wrong one is worse
    than declining — so it declines, before anything is written."""
    from harmonist import activity_store
    from harmonist.tag_history import FileRevert

    activity_store.init(tmp_path / "audit.db")
    cd1, files = _split_album(tmp_path)
    tagger.tag_album(cd1, _release_2_tracks_same_title(), files=files)
    legacy = (FileRevert(file="01.m4a", fields={"title": ("Intro 1", "Intro")}),)

    with pytest.raises(tagger.RevertUnavailableError, match="01.m4a"):
        tagger.revert_tags(cd1, legacy, paths=[f.parent for f in files])

    # Nothing written: the tagging's titles are all still there.
    assert [formats_mod.read_owned(f)["title"] for f in files] == ["Intro", "Intro"]


def test_restoring_artwork_puts_each_discs_image_back_on_its_own_file(tmp_path):
    """Artwork restoration addresses files the same way an Undo does, so it had
    the same fault: two discs' records both named `01.m4a` and both resolved to
    disc 1 (#423)."""
    from harmonist import activity_store, artwork_store, tag_history

    activity_store.init(tmp_path / "audit.db")
    artwork_store.configure(tmp_path / "artwork")
    cd1, files = _split_album(tmp_path)
    originals = [_sized_jpeg(300, 300), _sized_jpeg(400, 400)]
    for f, art in zip(files, originals, strict=True):
        _embed_cover(f, art)
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(_sized_jpeg(1000, 1000))

    _update_artwork(cd1, _release_2_tracks_same_title(), cover, files=files, overwrite_art=True)
    plan = tag_history.artwork_revert_plan(_detail())

    assert tagger.restore_artwork(cd1, plan, paths=[f.parent for f in files]).restored == 2
    assert [bytes(MP4(f)[ATOM_COVER][0]) for f in files] == originals


def test_reverting_a_first_tagging_strips_the_tags_back_off(album_with_tracks, tmp_path):
    """The commonest undo: an album tagged for the first time, put back to how
    it arrived. Every field was absent before, so reverting means REMOVING the
    tags — which is exactly what a TagSet can't express and `write_owned` can."""
    from harmonist import activity_store, formats

    activity_store.init(tmp_path / "audit.db")
    album_dir = album_with_tracks(2)
    tagger.tag_album(album_dir, _release_2_tracks())
    tagged = formats.read_owned(next(album_dir.glob("*.m4a")))
    assert tagged["album"] == "Test Album"

    outcome = tagger.revert_tags(album_dir, _plan())

    assert outcome.files == 2
    assert "album" in outcome.restored
    after = formats.read_owned(next(album_dir.glob("*.m4a")))
    assert after["album"] is None
    assert after["title"] is None
    assert after["mb_album_id"] is None
    assert after["isrcs"] == []


def test_reverting_leaves_a_field_that_changed_since_alone(album_with_tracks, tmp_path):
    """The staleness guard. An undo names one tagging; reaching past it into a
    later change — or into an edit the user made in Picard — would undo
    something the button never claimed to."""
    from harmonist import activity_store, formats

    activity_store.init(tmp_path / "audit.db")
    album_dir = album_with_tracks(2)
    tagger.tag_album(album_dir, _release_2_tracks())
    plan = _plan()

    # Someone edits the album title afterwards — Picard, or another tool. Both
    # files, so the field is uniformly stale and the outcome has one answer.
    for f in album_dir.glob("*.m4a"):
        formats.write_owned(f, {**formats.read_owned(f), "album": "Edited By Hand"})
    f = next(album_dir.glob("*.m4a"))

    outcome = tagger.revert_tags(album_dir, plan)

    assert "album" in outcome.stale
    assert "album" not in outcome.restored
    after = formats.read_owned(f)
    assert after["album"] == "Edited By Hand", "the later edit survived"
    assert after["title"] is None, "everything else still went back"


def test_reverting_reports_the_release_id_it_removed(album_with_tracks, tmp_path):
    """The caller has to keep the sidecar in step (#158), so the outcome says
    both that identity moved and what the files carry now. None is a real
    answer — the id was removed — so the flag can't be folded into the value."""
    from harmonist import activity_store, formats

    activity_store.init(tmp_path / "audit.db")
    album_dir = album_with_tracks(2)
    tagger.tag_album(album_dir, _release_2_tracks())

    outcome = tagger.revert_tags(album_dir, _plan())

    assert outcome.release_id_reverted is True
    assert outcome.release_id_now is None, "a first tagging had no id before it"
    assert formats.read_owned(next(album_dir.glob("*.m4a")))["mb_album_id"] is None


def test_reverting_a_rematch_puts_back_the_older_release_id(album_with_tracks, tmp_path):
    """Undoing a re-match reverts identity to the release the album had BEFORE
    it — not to nothing. That older release is what the sidecar must follow, and
    what the user asked to go back to."""
    from harmonist import activity_store, formats

    activity_store.init(tmp_path / "audit.db")
    album_dir = album_with_tracks(2)
    tagger.tag_album(album_dir, _release_2_tracks())

    other = _release_2_tracks()
    other["id"] = "rel-bbb"
    tagger.tag_album(album_dir, other)
    assert formats.read_owned(next(album_dir.glob("*.m4a")))["mb_album_id"] == "rel-bbb"

    # The last two records are the re-match's — one per file. Undoing the FIRST
    # tagging is a different question, and this test asks about the re-match.
    outcome = tagger.revert_tags(album_dir, _plan(last=2))

    assert outcome.release_id_reverted is True
    assert outcome.release_id_now == "rel-aaa"
    assert formats.read_owned(next(album_dir.glob("*.m4a")))["mb_album_id"] == "rel-aaa"


def test_reverting_leaves_identity_alone_when_the_files_disagree(album_with_tracks, tmp_path):
    """Identity is all-or-nothing. If one file has been re-tagged since, moving
    the others would split the album between two releases — INCONSISTENT, which
    the user then has to repair by hand — and would leave the caller no single
    id to write to the sidecar."""
    from harmonist import activity_store, formats

    activity_store.init(tmp_path / "audit.db")
    album_dir = album_with_tracks(2)
    tagger.tag_album(album_dir, _release_2_tracks())
    plan = _plan()

    odd = min(album_dir.glob("*.m4a"))
    formats.write_owned(odd, {**formats.read_owned(odd), "mb_album_id": "rel-elsewhere"})

    outcome = tagger.revert_tags(album_dir, plan)

    assert outcome.release_id_reverted is False
    assert "mb_album_id" in outcome.stale
    assert formats.read_owned(odd)["mb_album_id"] == "rel-elsewhere"
    other = sorted(album_dir.glob("*.m4a"))[1]
    assert formats.read_owned(other)["mb_album_id"] == "rel-aaa", "not split in two"
    assert formats.read_owned(other)["album"] is None, "the rest still went back"


def test_reverting_twice_is_a_no_op(album_with_tracks, tmp_path):
    """Idempotent, like every other transition here — and it must be, because
    the second click of a double-click would otherwise report a second undo."""
    from harmonist import activity_store, formats

    activity_store.init(tmp_path / "audit.db")
    album_dir = album_with_tracks(2)
    tagger.tag_album(album_dir, _release_2_tracks())
    plan = _plan()

    first = tagger.revert_tags(album_dir, plan)
    snapshot = formats.read_owned(next(album_dir.glob("*.m4a")))
    second = tagger.revert_tags(album_dir, plan)

    assert first.files == 2
    assert second.files == 0, "nothing left to put back"
    assert formats.read_owned(next(album_dir.glob("*.m4a"))) == snapshot


def test_reverting_refuses_before_writing_when_a_file_is_gone(album_with_tracks, tmp_path):
    """Resolve everything before writing anything, like the artwork restore: a
    half-reverted album is a state that was never real, with neither half
    undoable."""
    from harmonist import activity_store, formats

    activity_store.init(tmp_path / "audit.db")
    album_dir = album_with_tracks(2)
    tagger.tag_album(album_dir, _release_2_tracks())
    plan = _plan()

    survivor = album_dir / "01 Track 1.m4a"
    (album_dir / "02 Track 2.m4a").unlink()
    before = formats.read_owned(survivor)

    with pytest.raises(tagger.RevertUnavailableError):
        tagger.revert_tags(album_dir, plan)

    assert formats.read_owned(survivor) == before, "the surviving file was not touched"


def test_reverting_records_what_it_undid(album_with_tracks, tmp_path):
    """An undo is a destructive write like any other, so it lands in the audit
    log with its own per-field detail — which is also what makes it undoable in
    turn, the same guarantee `restore_artwork` gives."""
    from harmonist import activity_store
    from harmonist.activity_store import Source

    activity_store.init(tmp_path / "audit.db")
    album_dir = album_with_tracks(2)
    tagger.tag_album(album_dir, _release_2_tracks())
    before_rows = len(_detail())

    tagger.revert_tags(album_dir, _plan())

    lines = [e.message for e in activity_store.recent(50, source=Source.AUDIT)]
    per_file = [m for m in lines if m.startswith("tag.revert.track")]
    assert len(per_file) == 2, "one per file, like the tagging it undoes"
    assert any("01 Track 1.m4a" in m for m in per_file)

    # And one album-level line, written BEFORE the writes, so a crash part-way
    # leaves evidence of what was attempted — the same shape as `tag.album`.
    album_line = next(m for m in lines if m.startswith("tag.revert "))
    assert "files=2" in album_line

    rows = _detail()
    assert len(rows) == before_rows + 2
    # The undo's own record is the mirror image of the tagging's.
    assert rows[-1].changes["album"] == ["Test Album", None]


def test_reverting_does_not_touch_the_artwork(album_with_tracks, tmp_path):
    """Artwork has its own undo and its own store (#131). One button per store,
    each honest about what it can do — and a tag revert that silently changed
    the cover would do more than it says."""
    from harmonist import activity_store, formats

    activity_store.init(tmp_path / "audit.db")
    album_dir = album_with_tracks(2)
    cover = _cover(tmp_path, "cover.jpg", _minimal_jpeg())
    tagger.tag_and_artwork(album_dir, _release_2_tracks(), cover)
    f = next(album_dir.glob("*.m4a"))
    embedded = formats.read_cover(f)
    assert embedded is not None

    tagger.revert_tags(album_dir, _plan())

    assert formats.read_cover(f) == embedded


# ---------- a bonus DVD is not missing audio (#235) ----------


def _release_cd_plus_dvd() -> dict:
    """A 2-track CD and a 3-track DVD — *TISM — The White Albun* in miniature."""
    release = _release_2_tracks()
    release["medium-list"].append(
        {
            "position": "2",
            "format": "DVD-Video",
            "track-list": [
                {
                    "id": f"rt-v{i}",
                    "position": str(i),
                    "title": f"Video {i}",
                    "recording": {
                        "id": f"rec-v{i}",
                        "title": f"Video {i}",
                        "length": "300000",
                        # What MusicBrainz actually returns, and the only honest
                        # test of a video medium — the medium's `format` is not
                        # one, since a Blu-ray can carry 45 audio tracks and 4
                        # videos (#206).
                        "video": "true",
                    },
                }
                for i in range(1, 4)
            ],
        }
    )
    return release


def _with_video_media(album_dir, media):
    from datetime import UTC, datetime

    from harmonist import sidecar as sidecar_mod
    from harmonist.models import Sidecar

    sidecar_mod.write(
        album_dir,
        Sidecar(
            mb_release_id="rel-aaa",
            tagged_at=datetime(2026, 1, 1, tzinfo=UTC),
            video_media=media,
        ),
    )


def test_tag_album_does_not_count_video_tracks_against_the_files(album_with_tracks):
    """The whole CD is on disk and the bonus DVD never will be, which is what
    COMPLETE means for this album (#206) — so Re-tag has to work. It used to
    refuse: "2 audio files but MB release has 5 tracks"."""
    album_dir = album_with_tracks(2)
    _with_video_media(album_dir, (2,))

    n = tagger.tag_album(album_dir, _release_cd_plus_dvd())

    assert n == 2
    assert _atom_str(MP4(album_dir / "01 Track 1.m4a"), ATOM_MB_RELEASE_TRACK_ID) == "rt-001"
    assert _atom_str(MP4(album_dir / "02 Track 2.m4a"), ATOM_MB_RELEASE_TRACK_ID) == "rt-002"


def test_tag_album_puts_the_files_on_the_audio_medium(album_with_tracks):
    """Not merely "doesn't raise": the two files must land on the CD's tracks.
    Pairing positionally across the flattened release would have been just as
    quiet and just as wrong."""
    album_dir = album_with_tracks(2)
    _with_video_media(album_dir, (2,))

    tagger.tag_album(album_dir, _release_cd_plus_dvd())

    for name in ("01 Track 1.m4a", "02 Track 2.m4a"):
        assert MP4(album_dir / name)["disk"][0][0] == 1


def test_tag_album_still_refuses_when_audio_is_genuinely_missing(album_with_tracks):
    """The control. Forgiving the DVD must not forgive a CD track that isn't
    there — that is the mismatch the guard exists for."""
    album_dir = album_with_tracks(1)  # the CD has two tracks
    _with_video_media(album_dir, (2,))

    with pytest.raises(TagMismatchError, match="1 audio files but MB release has 2 tracks"):
        tagger.tag_album(album_dir, _release_cd_plus_dvd())


@pytest.mark.parametrize("recorded", [None, ()])
def test_tag_album_asks_the_release_not_the_sidecar_about_video(album_with_tracks, recorded):
    """#237: the sidecar's `video_media` doesn't get a vote here.

    It is written only for albums that already LOOK like they are missing a
    medium (`reconcile.needs_video_media`), which an album whose tags predate
    the release gaining discs does not — TISM's *The White Albun* restored from
    backup says "disc 1 of 1, all present", so nothing was absent, nothing was
    asked, and the guard went back to counting videos as missing audio.

    `None` is that album ("not asked"), and `()` is the staler version of the
    same thing ("asked, before the DVDs existed"). The release in hand carries
    the per-track video flag either way, so neither blocks the re-tag.
    """
    album_dir = album_with_tracks(2)
    _with_video_media(album_dir, recorded)

    assert tagger.tag_album(album_dir, _release_cd_plus_dvd()) == 2


# ---------- a video on a mixed disc is a track on disk (#1056) ----------


def _release_cd_plus_bluray(*, flagged: bool) -> dict:
    """The 2-track CD and a Blu-ray of concert footage and a hi-res mix —
    *Fear Of Music (Super Deluxe Edition)* in miniature.

    The video comes FIRST on the disc, so an audio file dealt onto the next
    free track in file order would land on it.

    `flagged` is whether MusicBrainz marks the recording as video. Either way
    the disc is not all video, so it is never left out as a video medium.
    """
    release = _release_2_tracks()
    concert: dict = {"id": "rec-v1", "title": "Concert", "length": "300000"}
    if flagged:
        concert["video"] = "true"
    release["medium-list"].append(
        {
            "position": "2",
            "format": "Blu-ray",
            "track-list": [
                {"id": "rt-v1", "position": "1", "title": "Concert", "recording": concert},
                {
                    "id": "rt-003",
                    "position": "2",
                    "title": "Track 3",
                    "recording": {"id": "rec-003", "title": "Track 3"},
                },
            ],
        }
    )
    return release


def _concert_video(album_dir: Path) -> Path:
    return write_picard_video(
        album_dir / "2-01 Concert.m4v",
        album_id="rel-aaa",
        release_track_id="rt-v1",
        disc=2,
        track=1,
        track_total=2,
        disc_total=2,
    )


@pytest.mark.parametrize("flagged", [False, True])
def test_a_video_on_disk_is_its_track_on_a_mixed_disc(album_with_tracks, flagged):
    """Every track is on disk, two halves of the disc in two formats. The guard
    used to count only the audio against the release — "3 audio files but MB
    release has 4 tracks" — so the album page said Complete while the Library
    flagged a Structural update, and the re-tag was refused."""
    album_dir = album_with_tracks(3)
    video = _concert_video(album_dir)
    untouched = video.read_bytes()

    assert tagger.tag_album(album_dir, _release_cd_plus_bluray(flagged=flagged)) == 3

    third = MP4(album_dir / "03 Track 3.m4a")
    assert _atom_str(third, ATOM_MB_RELEASE_TRACK_ID) == "rt-003", (
        "the next free track in file order is the video's, and an audio file must never take it"
    )
    assert third["disk"][0][0] == 2
    assert video.read_bytes() == untouched, "a video is read, never written (#66)"


@pytest.mark.parametrize("flagged", [False, True])
def test_a_missing_video_on_a_mixed_disc_is_still_missing(album_with_tracks, flagged):
    """The control. Crediting the video that IS on disk must not forgive one
    that isn't: a partly present disc still counts (docs/design/model.md)."""
    album_dir = album_with_tracks(3)

    with pytest.raises(TagMismatchError, match="3 audio files but MB release has 4 tracks"):
        tagger.tag_album(album_dir, _release_cd_plus_bluray(flagged=flagged))


# ---------- the dry run (#266) ----------


def test_plan_reports_every_field_a_first_tagging_would_set(album_with_tracks):
    """An untagged album's plan names each file and, within it, every owned field
    the tagging would fill — the same vocabulary the audit record and the undo
    use, because both come from `owned.diff` over the same values."""
    album_dir = album_with_tracks(2)

    plan = tagger.plan_album(album_dir, _release_2_tracks())

    assert not plan.empty
    assert set(plan.changes) == {album_dir / "01 Track 1.m4a", album_dir / "02 Track 2.m4a"}
    first = plan.changes[album_dir / "01 Track 1.m4a"]
    assert first["album"] == [None, "Test Album"]
    assert first["title"] == [None, "Track 1"]
    assert first["mb_album_id"] == [None, "rel-aaa"]
    # Every key is an owned field's name, not a display label.
    assert set(first) <= {f.value for f in owned.Owned}


def test_plan_of_an_already_tagged_album_is_empty(album_with_tracks):
    """The idempotency invariant #32 rests on: a second look at an unchanged
    MusicBrainz release finds nothing to do."""
    album_dir = album_with_tracks(2)
    rel = _release_2_tracks()
    tagger.tag_album(album_dir, rel)

    assert tagger.plan_album(album_dir, rel).empty


def test_plan_ignores_a_tag_the_files_carry_empty(album_with_tracks):
    """#896. A tag holding one empty value is not a tag. 36's *The Box* arrived
    with a blank composer and lyricist on every track, MusicBrainz has neither,
    and the plan reported deleting them: an update flag, and a History entry
    saying Composer was removed, over atoms that say nothing.

    A re-tag for any other reason still clears them, as it clears every owned
    atom before writing; it just isn't a change worth recording, or making."""
    album_dir = album_with_tracks(2)
    rel = _release_2_tracks()
    tagger.tag_album(album_dir, rel)
    for f in album_dir.glob("*.m4a"):
        audio = MP4(f)
        audio["©wrt"] = [""]
        audio["----:com.apple.iTunes:LYRICIST"] = [MP4FreeForm(b"")]
        audio.save()

    assert tagger.plan_album(album_dir, rel).empty


def test_plan_writes_nothing(album_with_tracks):
    """A dry run is dry: no tags written, and no file touched. The mtime is the
    half that matters — `reconcile.looks_externally_retagged` compares it against
    the sidecar's `tagged_at`, so a plan that bumped it would make every album it
    inspected look re-tagged by someone else (#220)."""
    album_dir = album_with_tracks(2)
    f = album_dir / "01 Track 1.m4a"
    os.utime(f, (1_000_000, 1_000_000))
    before = dict(MP4(f))

    tagger.plan_album(album_dir, _release_2_tracks())

    assert dict(MP4(f)) == before
    assert f.stat().st_mtime == 1_000_000


def test_plan_reports_only_the_field_musicbrainz_moved(album_with_tracks):
    """The detector's real job: after a tagging, one corrected value upstream
    shows up as one field on one file, not as a whole-album rewrite."""
    album_dir = album_with_tracks(2)
    rel = _release_2_tracks()
    tagger.tag_album(album_dir, rel)

    rel["medium-list"][0]["track-list"][0]["title"] = "Track One"
    plan = tagger.plan_album(album_dir, rel)

    assert plan.changes == {album_dir / "01 Track 1.m4a": {"title": ["Track 1", "Track One"]}}


def test_plan_raises_when_the_release_no_longer_fits_the_files(album_with_tracks):
    """A changed track count is refused here exactly as it is at tagging time, so
    the gardener learns the album's structure moved without attempting a write.
    That IS the finding: structure is a question for a human, not something to
    auto-apply (#32)."""
    album_dir = album_with_tracks(3)

    with pytest.raises(TagMismatchError):
        tagger.plan_album(album_dir, _single_track_release())


def test_plan_reports_the_artwork_it_would_embed(album_with_tracks, tmp_path):
    """Artwork rides alongside the owned fields under `owned.ARTWORK`, as it does
    in the audit record. Without it a "dry run" would report no change on an album
    whose cover a tagging is about to replace."""
    album_dir = album_with_tracks(2)
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(_minimal_jpeg())

    plan = tagger.plan_album(album_dir, _release_2_tracks(), cover_path=cover)

    was, now = plan.changes[album_dir / "01 Track 1.m4a"][owned.ARTWORK]
    assert was is None
    assert now == hashlib.sha256(_minimal_jpeg()).hexdigest()


def test_plan_reports_no_artwork_change_over_per_track_artwork(album_with_tracks, tmp_path):
    """The dry run reaches the same DATA SAFETY verdict a tagging does — keep the
    per-track images, don't embed the album cover — so it plans no artwork
    change for any track."""
    album_dir = album_with_tracks(2)
    _embed_cover(album_dir / "01 Track 1.m4a", _minimal_jpeg())
    _embed_cover(album_dir / "02 Track 2.m4a", _minimal_jpeg() + b"_different")
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(_minimal_jpeg())

    plan = tagger.plan_album(album_dir, _release_2_tracks(), cover_path=cover)

    assert plan.changes  # the tags still change; only the artwork stays
    assert not any(owned.ARTWORK in c for c in plan.changes.values())


# ---------- a tagging that would change nothing writes nothing (#266) ----------


def test_retag_leaves_a_file_it_would_not_change_alone(album_with_tracks):
    """The idempotency invariant made mechanical rather than merely recorded. A
    re-tag used to rewrite every file regardless, which bumps the mtime that
    `reconcile.looks_externally_retagged` reads as "somebody else tagged this"
    (#220) — and under #32's nightly pass it would do that to the whole library
    every night."""
    album_dir = album_with_tracks(2)
    rel = _release_2_tracks()
    tagger.tag_album(album_dir, rel)
    f = album_dir / "01 Track 1.m4a"
    os.utime(f, (1_000_000, 1_000_000))

    tagger.tag_album(album_dir, rel)

    assert f.stat().st_mtime == 1_000_000


def test_retag_records_the_album_line_but_no_track_line_when_nothing_changed(
    album_with_tracks, tmp_path
):
    """ "The pass ran and found the files already correct" is a different fact from
    "the pass never ran", so `tag.album` still lands. A `tag.track` line does not:
    it would claim a file was written, and its per-field detail — which is what a
    revert reads — would be empty."""
    from harmonist import activity_store
    from harmonist.activity_store import Source

    activity_store.init(tmp_path / "audit.db")
    album_dir = album_with_tracks(2)
    rel = _release_2_tracks()
    tagger.tag_album(album_dir, rel)
    before = len(_detail())

    tagger.tag_album(album_dir, rel)

    rows = [e.message for e in activity_store.recent(50, source=Source.AUDIT)]
    assert len([m for m in rows if m.startswith("tag.album")]) == 2
    assert len([m for m in rows if m.startswith("tag.track")]) == 2  # both from the first pass
    assert len(_detail()) == before


def test_retag_returns_the_file_count_even_when_it_writes_nothing(album_with_tracks):
    """The count is how many files the album is now correctly tagged as, which is
    what the caller reports to the user — not how many needed touching."""
    album_dir = album_with_tracks(2)
    rel = _release_2_tracks()
    tagger.tag_album(album_dir, rel)

    assert tagger.tag_album(album_dir, rel) == 2


def test_retag_still_clears_a_legacy_atom_on_an_otherwise_unchanged_file(album_with_tracks):
    """The one thing an owned-field diff cannot see. `read_owned` reports the
    canonical `MusicBrainz Album Id`; a write ALSO clears the legacy
    `MUSICBRAINZ_RELEASEID` spelling beside it. So a file can match the release on
    all thirty owned fields and still carry a stale MBID under the old name —
    exactly the shape of an album adopted from an older Picard, which is the case
    #32's whole premise rests on. Skipping the write on the diff alone would leave
    it there forever."""
    album_dir = album_with_tracks(1)
    f = album_dir / "01 Track 1.m4a"
    tagger.tag_album(album_dir, _single_track_release())
    audio = MP4(f)
    audio[LEGACY_RELEASE_ID] = [b"old-broken-mbid"]
    audio.save()

    tagger.tag_album(album_dir, _single_track_release())

    assert LEGACY_RELEASE_ID not in MP4(f)


# ---------- which changes may apply unattended (#267) ----------


def test_a_detail_musicbrainz_filled_in_is_enrichment():
    """Nothing about what the album is, or how it is laid out, moves."""
    assert (
        tagger.significance_of("catalog_number", None, "CAT-001") is owned.Significance.ENRICHMENT
    )
    assert tagger.significance_of("isrcs", [], ["GBTEST2100001"]) is owned.Significance.ENRICHMENT
    assert tagger.significance_of("date", "2021", "2021-06-15") is owned.Significance.ENRICHMENT


def test_what_the_album_is_reads_as_identity():
    for field, was, now in [
        ("album", "Geogaddi", "Geogaddi (Remastered)"),
        ("album_artist", "Boards Of Canada", "Boards of Canada"),
        ("mb_album_id", "rel-aaa", "rel-bbb"),
        ("mb_track_id", "rec-001", "rec-999"),
    ]:
        assert tagger.significance_of(field, was, now) is owned.Significance.IDENTITY, field


def test_how_the_album_is_laid_out_reads_as_structure():
    """The same album, renumbered — distinct from the album becoming a different
    album, which is what separating the two levels is for."""
    for field, was, now in [
        ("track_num", 3, 4),
        ("track_total", 12, 13),
        ("disc_num", 1, 2),
        ("disc_total", 1, 2),
    ]:
        assert tagger.significance_of(field, was, now) is owned.Significance.STRUCTURE, field


def test_a_title_tidy_up_is_cosmetic_but_a_retitle_is_identity():
    """The one classification a field-level map cannot give.

    Whitespace and casing are the line `models.norm_title` already draws, and the
    album page draws it in the same place — a title it reports as unchanged must
    not be one the gardener treats as a retitle.
    """
    assert (
        tagger.significance_of("title", "Dawn  Chorus", "Dawn Chorus")
        is owned.Significance.COSMETIC
    )
    assert (
        tagger.significance_of("title", "DAWN CHORUS", "Dawn Chorus") is owned.Significance.COSMETIC
    )
    assert (
        tagger.significance_of("title", "Dawn Chorus", "Dawn Chorus (Alt. Take)")
        is owned.Significance.IDENTITY
    )


def test_a_mark_respelt_in_another_typeface_is_cosmetic():
    """#379: the same reading the album page makes, since they share `norm_title`.

    Kept beside the whitespace/casing case rather than folded into it: that one
    is about the line existing at all, this is about where it now falls. The
    third assertion is the load-bearing one — a rule that dropped punctuation
    instead of canonicalising it would call a retitle cosmetic, and under #273's
    setting that is a write nobody agreed to.
    """
    assert (
        tagger.significance_of("title", "Humanity's Shadow", "Humanity’s Shadow")
        is owned.Significance.COSMETIC
    )
    assert (
        tagger.significance_of("title", "Blue - Green", "Blue — Green")
        is owned.Significance.COSMETIC
    )
    assert tagger.significance_of("title", "Live?", "Live!") is owned.Significance.IDENTITY


def test_a_title_arriving_or_leaving_is_not_cosmetic():
    """A field appearing or vanishing is a real change however the strings would
    have normalised, so it falls through to the REVIEW the map already gave."""
    assert tagger.significance_of("title", None, "Dawn Chorus") is owned.Significance.IDENTITY
    assert tagger.significance_of("title", "Dawn Chorus", None) is owned.Significance.IDENTITY


def test_a_credit_list_arriving_is_enrichment_but_a_changed_one_is_identity():
    """#389: the second kind of by-value rule, and the reason the field-level
    table cannot answer for these two.

    `albumartists` and `artists` are new in Picard `3.0.0rc1` as well as here, so
    no library predating it carries either — and one IDENTITY entry ranked every
    collaboration in a real library above a genuine retitle. A list *arriving* is
    MusicBrainz filling in a detail; a list whose names have *moved* is what the
    album, or the track, IS.
    """
    for field in ("album_artists", "artists"):
        assert (
            tagger.significance_of(field, None, ["Hauschka", "Hildur Guðnadóttir"])
            is owned.Significance.ENRICHMENT
        ), field
        assert (
            tagger.significance_of(field, [], ["Hauschka", "Hildur Guðnadóttir"])
            is owned.Significance.ENRICHMENT
        ), field
        assert (
            tagger.significance_of(field, ["Hauschka"], ["Hauschka", "Hildur Guðnadóttir"])
            is owned.Significance.IDENTITY
        ), field
        assert (
            tagger.significance_of(field, ["Somebody Else"], ["Hauschka"])
            is owned.Significance.IDENTITY
        ), field


def test_a_credit_list_being_emptied_is_not_an_enrichment():
    """The mirror of the title case: a field vanishing is a real change however
    small the values look, so it falls through to the level the map gave. Losing
    the only record of where one artist ends and the next begins is not
    MusicBrainz filling in a detail."""
    assert (
        tagger.significance_of("album_artists", ["Hauschka", "Hildur Guðnadóttir"], [])
        is owned.Significance.IDENTITY
    )


def test_a_slash_joined_credit_split_into_the_same_list_is_enrichment():
    """#804: a credit list stored as ONE `/`-joined value — Picard's form for
    ID3v2.3, which cannot hold several values in a frame — written back as the
    multi-value tag MusicBrainz gives. Same artists, same ids, in the same order;
    what arrives is the record of where one ends and the next begins, which is
    #389's list-arriving case reached from a file whose format could not say it.

    All four credit fields, ids included: the id lists are the half of the pair
    whose rank decides the album's verdict when the names agree.
    """
    names = ["Astral Projection", "DJ Jörg"]
    ids = ["2ba31cc4-df9e-4c21-9dbc-bb8fa9af424f", "4e6ae86f-6635-4628-81be-1356e12636a3"]
    for field, after in (
        ("artists", names),
        ("album_artists", names),
        ("mb_artist_ids", ids),
        ("mb_album_artist_ids", ids),
    ):
        assert (
            tagger.significance_of(field, ["/".join(after)], after) is owned.Significance.ENRICHMENT
        ), field


def test_a_slash_joined_credit_whose_artists_moved_is_still_identity():
    """The split has to land on exactly the list MusicBrainz gives — nothing
    looser. A reordered credit, a different id, a joined value that only
    contains the new names, or the list collapsing into a joined value (the
    split lost) all say something about who made the track, so they keep the
    field's own level."""
    ids = ["2ba31cc4-df9e-4c21-9dbc-bb8fa9af424f", "4e6ae86f-6635-4628-81be-1356e12636a3"]
    for field, before, after in (
        ("artists", ["DJ Jörg/Astral Projection"], ["Astral Projection", "DJ Jörg"]),
        ("artists", ["Astral Projection / DJ Jörg"], ["Astral Projection", "DJ Jörg"]),
        ("artists", ["Astral Projection/DJ Jörg/Somebody"], ["Astral Projection", "DJ Jörg"]),
        ("artists", ["Astral Projection/DJ Jörg", "Somebody"], ["Astral Projection", "DJ Jörg"]),
        ("artists", ["Astral Projection", "DJ Jörg"], ["Astral Projection/DJ Jörg"]),
        ("mb_artist_ids", [f"{ids[0]}/00000000-0000-0000-0000-000000000000"], ids),
        ("mb_artist_ids", ids, ["/".join(ids)]),
        ("mb_artist_ids", [ids[0]], ids),
        # Unlike the names, an id list arriving is not a fill: it is the file
        # being told which entities it points at for the first time.
        ("mb_artist_ids", None, ids),
    ):
        got = tagger.significance_of(field, before, after)
        assert got is owned.Significance.IDENTITY, (field, before, after)


def test_every_by_value_field_has_a_rule_deciding_when_it_lowers():
    """The two halves of a by-value field live in different modules — `owned`
    declares how far it may drop, this one holds the comparison that decides,
    because only this side can reach `models.norm_title` — so nothing but this
    keeps them in step. A rule keyed to no declaration is dead code, and a
    declaration with no rule raises at classification time, which is a `KeyError`
    out of the gardener's pass rather than a field quietly staying at IDENTITY.

    The direction those two tables must run in is asserted where both of them
    can be read at once: `test_a_value_sensitive_field_is_declared_at_its_higher_significance`.
    """
    assert set(owned.BY_VALUE) == set(tagger.LOWERED_WHEN)


def test_artwork_is_refused_a_tag_significance():
    """Artwork arrives in a plan's changes under a key that is deliberately not
    an owned field, and it has no place on the tag scale (#469): it is an
    Addition or a Replacement, not something that reaches further or less far
    than a retitle. Refused loudly, so it can never be ranked by accident —
    and so no trust setting over tag levels can come to authorise an image.
    """
    with pytest.raises(KeyError):
        tagger.significance_of(owned.ARTWORK, "sha-a", "sha-b")


def test_an_unknown_key_is_refused_rather_than_guessed():
    """No default. A plan cannot produce a key outside the map, and inventing one
    here is how a field would quietly acquire a significance nobody gave it —
    which is the failure the totality test exists to prevent, defeated at the
    reader instead of at the map."""
    with pytest.raises(KeyError):
        tagger.significance_of("genre", None, "Ambient")


def test_every_change_reaching_the_runner_still_goes_to_review():
    """The policy today, asserted through the pair of calls the runner will make.

    `significance_of` says what a change is; `needs_review` says what to do about
    it, and for now the answer is the same for every level. Asserted here as well
    as over the enum because this is the shape #270 will actually use, and the
    two halves being separable is the whole point of the correction that split
    them (#273 attaches a per-level setting to the second one).
    """
    for field, was, now in [
        ("catalog_number", None, "CAT-001"),
        ("title", "Dawn  Chorus", "Dawn Chorus"),
        ("album", "A", "B"),
        ("track_num", 1, 2),
    ]:
        assert owned.needs_review(tagger.significance_of(field, was, now)), field


def test_every_change_a_real_plan_produces_can_be_classified(album_with_tracks, tmp_path):
    """The map and the diff must agree about the vocabulary they share.

    The totality test asserts that over `Owned` as declared; this asserts it over
    what a tagging actually emits, which is the thing the runner will iterate. A
    plan that produced a key the map had never heard of would pass the first test
    and raise in production (#270).
    """
    album_dir = album_with_tracks(2)
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(_minimal_jpeg())

    plan = tagger.plan_album(album_dir, _release_2_tracks(), cover_path=cover)

    seen = {f for changes in plan.changes.values() for f in changes}
    # Artwork is in a real plan — and is the one key the tag scale refuses,
    # which is why the gardener's diff must never carry it (`plan_for`).
    assert owned.ARTWORK in seen
    for field in seen - {owned.ARTWORK}:
        assert isinstance(tagger.significance_of(field, None, "x"), owned.Significance)


# ---------- Picard's disambiguated album title (#283) ----------


def _set_album_tag(album_dir, value: str) -> None:
    """Put `value` in every file's ©alb — what Picard writes with its
    "use release disambiguation in album title" option turned on."""
    for f in sorted(album_dir.glob("*.m4a")):
        audio = MP4(f)
        audio[ATOM_ALBUM] = [value]
        audio.save()


def test_a_disambiguated_album_title_is_a_settings_update_to_take(album_with_tracks):
    """Picard can be told to append the release disambiguation to the album
    title, so a library tagged that way carries `Test Album (expanded edition)`
    where MusicBrainz's release title is `Test Album`.

    That is the same album, spelled by a setting. With Harmonist's transform off
    the library converges on the plain title (#685), so it is an update — of the
    `SETTINGS` level, never #267's IDENTITY, which would hold every such album
    for review as a retitle and, under #273, never let it apply itself.

    The entry is in `plan.changes` either way (#545): a re-tag really does
    rewrite the field and the history has to say so.
    """
    from harmonist import gardener
    from harmonist.formats import owned

    album_dir = album_with_tracks(2)
    rel = _release_2_tracks()
    rel["disambiguation"] = "expanded edition"
    tagger.tag_album(album_dir, rel)
    _set_album_tag(album_dir, "Test Album (expanded edition)")

    plan = tagger.plan_album(album_dir, rel)

    assert gardener.verdict_for(plan) == owned.Significance.SETTINGS
    assert all("album" in c for c in plan.changes.values())


def test_a_real_retitle_is_still_a_change(album_with_tracks):
    """The tolerance is exactly one string, not "anything in brackets".

    A parenthetical that isn't the release's disambiguation is a different album
    title, and guessing otherwise would be inventing an identity the release can
    state for free — which review-gate item 2 forbids.
    """
    album_dir = album_with_tracks(2)
    rel = _release_2_tracks()
    rel["disambiguation"] = "expanded edition"
    tagger.tag_album(album_dir, rel)
    _set_album_tag(album_dir, "Test Album (deluxe edition)")

    from harmonist import gardener
    from harmonist.formats import owned

    plan = tagger.plan_album(album_dir, rel)
    # IDENTITY, not merely "an update": a retitle lowered to SETTINGS (#685)
    # would pass `is not None` while handing #273 a retitle to apply unasked.
    assert gardener.verdict_for(plan) == owned.Significance.IDENTITY
    assert all("album" in c for c in plan.changes.values())


def test_rewriting_a_second_spelling_is_recorded_and_can_be_undone(album_with_tracks, tmp_path):
    """#545. The tolerance used to be applied by DELETING the entry from the
    diff, and that diff is also the audit record and the undo plan — while
    `write_tags` writes the whole `TagSet` and changes the value on disk
    regardless. So a re-tag that happened for some other reason silently
    replaced the user's album title and left no way back.

    The re-tag here happens because the label arrived, which is what makes the
    file get written at all. The title going with it is the part that used to
    vanish.
    """
    from harmonist import activity_store

    activity_store.init(tmp_path / "audit.db")
    album_dir = album_with_tracks(2)
    rel = _release_2_tracks()
    rel["disambiguation"] = "expanded edition"
    tagger.tag_album(album_dir, rel)
    _set_album_tag(album_dir, "Test Album (expanded edition)")
    activity_store.clear()
    with_label = {**rel, "label-info-list": [{"label": {"name": "Dial Records"}}]}

    tagger.tag_album(album_dir, with_label)

    # It really was rewritten — the premise, and false before `write_tags`
    # wrote the whole tagset it would be an odd thing to assert.
    assert {MP4(f)[ATOM_ALBUM][0] for f in sorted(album_dir.glob("*.m4a"))} == {"Test Album"}
    # …and the history says so, per file, both values.
    assert all(
        r.changes["album"] == ["Test Album (expanded edition)", "Test Album"] for r in _detail()
    )
    # …so the undo puts it back, which is the whole point of recording it.
    tagger.revert_tags(album_dir, _plan())
    assert {MP4(f)[ATOM_ALBUM][0] for f in sorted(album_dir.glob("*.m4a"))} == {
        "Test Album (expanded edition)"
    }


def test_a_bracketed_suffix_is_a_change_when_the_release_has_no_disambiguation(album_with_tracks):
    """With nothing to append there is no second spelling to accept, so a
    bracketed suffix is just a different album title.

    A behaviour assertion, not a test of the None-return in
    `title_with_disambiguation` — a broken guard there yields `Test Album ()`,
    which matches nothing either, and this would stay green. That guard is
    covered directly in `test_title_match.py`. What this does cover is the
    tagger reaching for a looser rule: swap the exact comparison for
    `titles_match` and it fails.
    """
    from harmonist import gardener

    album_dir = album_with_tracks(2)
    rel = _release_2_tracks()
    tagger.tag_album(album_dir, rel)
    _set_album_tag(album_dir, "Test Album (expanded edition)")

    assert gardener.verdict_for(tagger.plan_album(album_dir, rel)) is not None


def test_mbid_names_pairs_every_id_the_panel_shows_with_its_name():
    """#298: the album page renders `mb_album_artist_ids` and
    `mb_release_group_id` as names rather than hex, and the name has to come out
    of the same corner of the same payload the id does — read it from anywhere
    else and a row can show one artist's name over another artist's id.

    Walks the bare join-phrase strings musicbrainzngs puts between the artist
    dicts (#183). A walker that doesn't is the recurring bug in this file, and
    here it would raise rather than merely mis-join.
    """
    release = {
        "id": "rel-1",
        "artist-credit": [
            {"artist": {"id": "art-1", "name": "zakè"}},
            " & ",
            {"artist": {"id": "art-2", "name": "rhubiqs"}},
        ],
        "release-group": {"id": "rg-1", "title": "Ausência"},
    }

    assert tagger.mbid_names(release) == {
        "art-1": "zakè",
        "art-2": "rhubiqs",
        "rg-1": "Ausência",
    }
    # The release's own id is deliberately absent: its comparison row is gone,
    # and nothing renders it as a link (#298).
    assert "rel-1" not in tagger.mbid_names(release)


def test_mbid_names_is_empty_rather_than_partial_on_a_thin_release():
    """A release with no artist-credit and no release group yields no names at
    all, and the page falls back to the raw ids — which is the honest answer.
    Returning an entry with an empty name would render a link with no text."""
    assert tagger.mbid_names({"id": "rel-1"}) == {}
    assert tagger.mbid_names({"artist-credit": [{"artist": {"id": "art-1"}}]}) == {}


def _featured_release() -> dict:
    """*A Fragile Geography* in miniature: an album credited to one artist, with
    one track credited to two — which is where a guest actually lives, since
    MusicBrainz's style moves them out of the track title and into the credit."""
    return {
        "id": "rel-1",
        "title": "A Fragile Geography",
        "artist-credit": [{"artist": {"id": "art-1", "name": "Rafael Anton Irisarri"}}],
        "release-group": {"id": "rg-1", "title": "A Fragile Geography"},
        "medium-list": [
            {
                "position": "1",
                "track-list": [
                    {"id": "rt-1", "position": "1", "title": "Hiatus"},
                    {
                        "id": "rt-2",
                        "position": "2",
                        "title": "Empire Systems",
                        "artist-credit": [
                            {"artist": {"id": "art-1", "name": "Rafael Anton Irisarri"}},
                            " feat. ",
                            {"artist": {"id": "art-2", "name": "Julia Kent"}},
                        ],
                    },
                ],
            }
        ],
    }


def test_mbid_names_reaches_the_artists_credited_on_a_track():
    """The gap #309 names: `mbid_names` walked the RELEASE credit and stopped, so
    on this very album the guest's artist id had no name available anywhere on
    the page — and the tracklist now gives that id a column."""
    names = tagger.mbid_names(_featured_release())

    assert names["art-2"] == "Julia Kent", "credited on a track, not on the release"
    assert names["art-1"] == "Rafael Anton Irisarri"


def test_a_credit_is_keyed_by_the_phrase_the_tagger_writes():
    """What makes it safe to draw a credit as its parts (#309): the key IS the
    flat string written to `artist`, so a credit can only ever be applied to a
    value it spells character for character.

    Asserted against `_build_tagset`'s own output rather than a literal, because
    a phrase built one way here and another way there is precisely the failure —
    the page would replace the user's tag with different words and call it the
    same value.
    """
    release = _featured_release()
    credits = tagger.artist_credits(release)
    written = {t.artist for t in tagger.tagsets_for(release, TaggingChoices())}

    assert written <= set(credits), "every artist phrase tagging writes is a key"
    parts = credits["Rafael Anton Irisarri feat. Julia Kent"]
    assert [(p.name, p.mbid, p.join) for p in parts] == [
        ("Rafael Anton Irisarri", "art-1", " feat. "),
        ("Julia Kent", "art-2", ""),
    ]
    assert "".join(p.name + p.join for p in parts) == "Rafael Anton Irisarri feat. Julia Kent"


def test_the_written_phrase_is_exactly_what_the_parts_spell():
    """`_artist_phrase` writes a TAG, and #309 rebuilt it on top of `_credit_parts`
    so the flat string and the linked parts cannot disagree. That rebuild is only
    safe if it reproduces the old walk character for character — a payload shape
    the two handled differently would change what lands in the user's file.

    Both spellings of a join phrase are covered: the bare string element
    musicbrainzngs actually emits, and the `joinphrase` key the JSON service uses
    (#183). So is a credit that opens with a bare string, which is malformed and
    is carried through rather than swallowed.
    """
    from harmonist.tagger import _artist_phrase, _credit_parts

    def before_309(artist_credit):
        """The walk `_artist_phrase` was, verbatim.

        Written out here rather than asserted against `_credit_parts`, which
        would be circular — `_artist_phrase` is now built from it, so comparing
        the two can only ever agree. This is the reference the rewrite has to
        match, and it is the only thing in this file that can say it does.
        """
        if not artist_credit:
            return ""
        parts = []
        for ac in artist_credit:
            if isinstance(ac, str):
                parts.append(ac)
            elif isinstance(ac, dict):
                parts.append(ac.get("name") or ac.get("artist", {}).get("name", ""))
                if jp := ac.get("joinphrase"):
                    parts.append(jp)
        return "".join(parts).strip()

    for credit in (
        [
            {"artist": {"id": "a", "name": "zakè"}},
            " & ",
            {"artist": {"id": "b", "name": "rhubiqs"}},
        ],
        [{"artist": {"id": "a", "name": "zakè"}, "joinphrase": " feat. "}, {"name": "rhubiqs"}],
        # The credited-as name wins over the artist's own, which is what makes the
        # parts spell the phrase rather than a corrected version of it.
        [{"name": "Prince", "artist": {"id": "a", "name": "The Artist"}}],
        ["presenting ", {"artist": {"id": "a", "name": "zakè"}}],
        [{"artist": {}, "name": ""}],
        [],
    ):
        assert _artist_phrase(credit) == before_309(credit), credit
        assert "".join(p.name + p.join for p in _credit_parts(credit)).strip() == before_309(credit)


def test_one_phrase_two_different_credits_is_dropped_rather_than_guessed():
    """The design's exact-scoped-unique rule, one level down. Two artists sharing
    a spelling is ambiguity, and picking the first would link one artist's name
    to the other's page — rendering it flat loses a link, guessing states
    something false."""
    release = {
        "id": "rel-1",
        "artist-credit": [{"artist": {"id": "art-1", "name": "Nova"}}],
        "medium-list": [
            {
                "position": "1",
                "track-list": [
                    {
                        "id": "rt-1",
                        "position": "1",
                        "title": "One",
                        "artist-credit": [{"artist": {"id": "art-2", "name": "Nova"}}],
                    }
                ],
            }
        ],
    }

    assert tagger.artist_credits(release) == {}


def _composing_release(composer_id: str) -> dict:
    """A release by Nova whose one track performs a work Nova is credited with
    composing, under `composer_id` (#863)."""
    nova = {"id": "art-1", "name": "Nova", "sort-name": "Nova, The"}
    return {
        "id": "rel-1",
        "artist-credit": [{"artist": nova}],
        "medium-list": [
            {
                "position": "1",
                "track-list": [
                    {
                        "id": "rt-1",
                        "position": "1",
                        "title": "One",
                        "recording": {
                            "id": "rec-1",
                            "work-relation-list": [
                                {
                                    "type": "performance",
                                    "work": {
                                        "id": "work-1",
                                        "title": "One",
                                        "artist-relation-list": [
                                            {
                                                "type": "composer",
                                                "artist": {**nova, "id": composer_id},
                                            }
                                        ],
                                    },
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }


def test_a_composer_and_a_work_are_keyed_as_links():
    """#863. The Work and Composer columns stand in for the id tags beside them by
    drawing each name as a link to its MusicBrainz page. The release's artist is
    also its composer here, so the phrase "Nova" comes from both an artist credit
    and a composer credit: one person, so one link, and the sort name the composer
    credit knows is kept for the link's tooltip."""
    credits = tagger.artist_credits(_composing_release("art-1"))

    assert credits["Nova"] == (tagger.CreditPart("Nova", "art-1", "", sort="Nova, The"),)
    assert credits["One"] == (tagger.CreditPart("One", "work-1", "", entity="work"),)


def test_a_composer_spelled_like_another_artist_is_not_linked():
    """The exact-scoped-unique rule holds across the two kinds of credit: a
    composer who shares the release artist's name but not their id is ambiguity,
    so neither gets the phrase."""
    assert "Nova" not in tagger.artist_credits(_composing_release("art-2"))


def _set_country_tag(album_dir, value: str) -> None:
    """Put `value` in every file's release-country atom — what Picard writes
    when `preferred_release_countries` names one of the release's own."""
    for f in sorted(album_dir.glob("*.m4a")):
        audio = MP4(f)
        audio[ATOM_MB_ALBUM_COUNTRY] = [value.encode("utf-8")]
        audio.save()


def _multi_country_2_tracks() -> dict:
    """`_release_2_tracks`, issued in three countries instead of one."""
    return _release_2_tracks() | {
        "release-event-list": [
            {
                "date": "2021-06-15",
                "area": {"name": "United Kingdom", "iso-3166-1-code-list": ["GB"]},
            },
            {"date": "2021-06-18", "area": {"name": "Germany", "iso-3166-1-code-list": ["DE"]}},
            {"date": "2021-06-22", "area": {"name": "Japan", "iso-3166-1-code-list": ["JP"]}},
        ],
    }


def test_a_second_release_country_is_not_a_change(album_with_tracks):
    """Picard writes whichever of the release's countries `preferred_release_
    countries` names, so a library tagged that way carries "DE" where
    MusicBrainz's scalar `country` is "GB" (`picard/mbjson.py`,
    `release_to_metadata`).

    Both are countries THIS release was issued in, so the file is not out of
    date. Counted as an update it would be one on every pass forever — the #283
    shape exactly, and `mb_album_country` is ENRICHMENT, so #32's nightly pass
    would put every one of them in the Inbox.

    On the flag rather than the plan, and the entry still present, for the
    reason the album-title pair above gives (#545).
    """
    from harmonist import gardener

    album_dir = album_with_tracks(2)
    rel = _multi_country_2_tracks()
    tagger.tag_album(album_dir, rel)
    _set_country_tag(album_dir, "DE")

    plan = tagger.plan_album(album_dir, rel)

    assert gardener.verdict_for(plan) is None
    assert all("mb_album_country" in c for c in plan.changes.values())


def test_a_country_the_release_never_names_is_still_a_change(album_with_tracks):
    """The tolerance is this release's own release events, not "any country".

    Accepting a code MusicBrainz does not list for the release would be
    inventing a fact it states for free — review-gate item 2. A file carrying
    "US" for a release issued in GB, DE and JP is genuinely stale.
    """
    album_dir = album_with_tracks(2)
    rel = _multi_country_2_tracks()
    tagger.tag_album(album_dir, rel)
    _set_country_tag(album_dir, "US")

    from harmonist import gardener

    plan = tagger.plan_album(album_dir, rel)
    assert gardener.verdict_for(plan) is not None
    assert all("mb_album_country" in c for c in plan.changes.values())


def test_a_single_country_release_accepts_only_that_country(album_with_tracks):
    """With one release event there is no second country to accept, so a
    different code is just a wrong one — and this is the everyday album."""
    from harmonist import gardener

    album_dir = album_with_tracks(2)
    rel = _release_2_tracks()  # country GB, no release events at all
    tagger.tag_album(album_dir, rel)
    _set_country_tag(album_dir, "DE")

    assert gardener.verdict_for(tagger.plan_album(album_dir, rel)) is not None


# ---------- release events (#329) ----------


def _multi_country_release() -> dict:
    """*Amok* in miniature: one release, three release events.

    MusicBrainz's own payload for `3587efcb-…`, trimmed — the release named in
    #329. `country` and `date` carry the German event; the other two are
    reachable only through `release-event-list`.
    """
    return {
        "id": "rel-amok",
        "country": "DE",
        "date": "2013-06-07",
        "release-event-list": [
            {
                "date": "2013-06-07",
                "area": {"name": "Germany", "iso-3166-1-code-list": ["DE"]},
            },
            {
                "date": "2013-06-10",
                "area": {"name": "United Kingdom", "iso-3166-1-code-list": ["GB"]},
            },
            {
                "date": "2013-06-11",
                "area": {"name": "United States", "iso-3166-1-code-list": ["US"]},
            },
        ],
    }


def test_release_events_reports_every_country_not_just_the_tagged_one():
    """#329: the album page showed "DE" for a release MusicBrainz issued in
    three countries, because `country` is the only one the tag carries. The
    other two exist in the payload the page already holds."""
    events = tagger.release_events(_multi_country_release())

    assert [(e.country, e.date) for e in events] == [
        ("DE", "2013-06-07"),
        ("GB", "2013-06-10"),
        ("US", "2013-06-11"),
    ]
    assert [e.area for e in events] == ["Germany", "United Kingdom", "United States"]


def test_release_events_marks_the_one_the_tags_come_from():
    """Which event is written is what makes the list an explanation rather than
    a contradiction of the Country row beside it. Read off `country` rather than
    assumed to be the first: MusicBrainz picks it, and this must follow."""
    release = _multi_country_release()
    assert [e.written for e in tagger.release_events(release)] == [True, False, False]

    release["country"] = "US"
    assert [e.written for e in tagger.release_events(release)] == [False, False, True]

    # Nothing is claimed when the two can't be reconciled — better a list with
    # no mark than a mark on the wrong row.
    release["country"] = "JP"
    assert [e.written for e in tagger.release_events(release)] == [False, False, False]


def test_release_events_keeps_a_worldwide_event_and_names_no_country():
    """MusicBrainz spells "worldwide" as a release event with no area at all.
    Dropping it would lose the DATE it carries, which is the other half of what
    this list explains."""
    events = tagger.release_events(
        {"id": "rel-1", "date": "2020-01-01", "release-event-list": [{"date": "2020-01-01"}]}
    )
    assert len(events) == 1
    assert events[0].country is None
    assert events[0].area is None
    assert events[0].date == "2020-01-01"


def test_release_events_is_empty_when_musicbrainz_records_none():
    """No events is a fact, not a failure: the page shows the Country row alone,
    with nothing extra to explain."""
    assert tagger.release_events({"id": "rel-1", "country": "GB"}) == ()


# ---------- the larger local image wins (#410) ----------


def _sized_jpeg(width: int, height: int, *, padding: int = 0) -> bytes:
    """A JPEG whose frame header states a real size, so `images.dimensions` can
    read it — `_minimal_jpeg` has no SOF and measures as unknown.

    A bare header is a few dozen bytes whatever it states, which embiggens any
    lossy album (#872). `padding` gives it the weight of a real image."""
    from test.test_artwork import jpeg_bytes

    return jpeg_bytes(width, height, padding=padding)


#: Enough bytes that embedding the image grows the AAC fixture album past
#: `artwork.LOSSY_GROWTH`, as a real 1400px front would grow a real album.
_HEAVY = 20_000


def test_a_larger_embedded_image_is_promoted_to_the_folder_cover(album_with_tracks, tmp_path):
    """A re-tag used to shrink these albums: it embedded the folder cover over
    art that was better than it. Five of sixty albums sampled from a real
    library were in this state, one of them 5700px replaced by 2000px (#410)."""
    from harmonist import artwork_store

    artwork_store.configure(tmp_path / "artwork")
    album_dir = album_with_tracks(2)
    big = _sized_jpeg(1000, 1000)
    _embed_cover(album_dir / "01 Track 1.m4a", big)
    _embed_cover(album_dir / "02 Track 2.m4a", big)
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(_sized_jpeg(400, 400))

    _update_artwork(album_dir, _release_2_tracks(), cover)

    # The tracks keep the better image…
    assert bytes(MP4(album_dir / "01 Track 1.m4a")[ATOM_COVER][0]) == big
    assert bytes(MP4(album_dir / "02 Track 2.m4a")[ATOM_COVER][0]) == big
    # …and the folder cover catches up, rather than dragging them down.
    assert cover.read_bytes() == big


def test_the_replaced_folder_cover_can_be_undone(album_with_tracks, tmp_path):
    """The first thing in Harmonist that overwrites a cover.jpg, so it is also
    the first that has to keep one (#408)."""
    from harmonist import artwork_store

    artwork_store.configure(tmp_path / "artwork")
    album_dir = album_with_tracks(1)
    _embed_cover(album_dir / "01 Track 1.m4a", _sized_jpeg(1000, 1000))
    cover = tmp_path / "cover.jpg"
    small = _sized_jpeg(400, 400)
    cover.write_bytes(small)

    _update_artwork(album_dir, _single_track_release(), cover)

    kept = artwork_store.path_for(artwork_store.digest(small))
    assert kept is not None, "the overwritten folder cover was not kept"
    assert kept.read_bytes() == small


def test_a_cover_is_not_replaced_when_its_backup_could_not_be_retained(album_with_tracks, tmp_path):
    """A digest from `keep` is what licenses the overwrite, so a digest for an
    image the store's cap evicted on the way out would make the newest artwork
    change the one irreversible one (#427). A cap too small to hold the cover
    means the promotion does not happen at all."""
    from harmonist import artwork_store

    artwork_store.configure(tmp_path / "artwork", max_bytes=10)
    album_dir = album_with_tracks(1)
    _embed_cover(album_dir / "01 Track 1.m4a", _sized_jpeg(1000, 1000))
    cover = tmp_path / "cover.jpg"
    small = _sized_jpeg(400, 400)
    cover.write_bytes(small)

    _update_artwork(album_dir, _single_track_release(), cover)

    assert cover.read_bytes() == small


def test_a_larger_folder_cover_is_a_layout_not_an_upgrade(album_with_tracks, tmp_path):
    """One high-resolution file beside modest embedded images is a layout
    somebody chose — commonly, a library on lossy codecs — so it proposes
    nothing (#479). Writing it into every track would cost megabytes per album
    to no end, and the album would never read as settled."""
    from harmonist import artwork_store

    artwork_store.configure(tmp_path / "artwork")
    album_dir = album_with_tracks(1)
    small = _sized_jpeg(400, 400)
    _embed_cover(album_dir / "01 Track 1.m4a", small)
    cover = tmp_path / "cover.jpg"
    big = _sized_jpeg(1000, 1000)
    cover.write_bytes(big)

    assert _update_artwork(album_dir, _single_track_release(), cover) == 0

    # A LAYOUT, NOT AN UPGRADE (#479): one big file beside modest embedded art
    # is what a library using lossy codecs sensibly looks like, and rewriting
    # every track would cost it several megabytes per album to no end.
    assert bytes(MP4(album_dir / "01 Track 1.m4a")[ATOM_COVER][0]) == small
    assert cover.read_bytes() == big

    # …and it is still one request away for someone who wants it.
    _update_artwork(album_dir, _single_track_release(), cover, overwrite_art=True)
    assert bytes(MP4(album_dir / "01 Track 1.m4a")[ATOM_COVER][0]) == big


def test_per_track_artwork_never_promotes_one_track_to_the_album_cover(album_with_tracks, tmp_path):
    """A compilation's first track's sleeve is not the album's, however large it
    is — promoting it would invent a cover the album never had."""
    from harmonist import artwork_store

    artwork_store.configure(tmp_path / "artwork")
    album_dir = album_with_tracks(2)
    _embed_cover(album_dir / "01 Track 1.m4a", _sized_jpeg(1000, 1000))
    _embed_cover(album_dir / "02 Track 2.m4a", _sized_jpeg(1200, 1200))
    cover = tmp_path / "cover.jpg"
    small = _sized_jpeg(400, 400)
    cover.write_bytes(small)

    _update_artwork(album_dir, _release_2_tracks(), cover)

    assert cover.read_bytes() == small


def test_a_promoted_cover_can_be_put_back(album_with_tracks, tmp_path):
    """End to end: the promotion is undoable, and Undo targets the folder file
    rather than the tracks — a different write from restoring a track's art."""
    from harmonist import artwork_store

    artwork_store.configure(tmp_path / "artwork")
    album_dir = album_with_tracks(1)
    big = _sized_jpeg(1000, 1000)
    _embed_cover(album_dir / "01 Track 1.m4a", big)
    cover = album_dir / "cover.jpg"
    small = _sized_jpeg(400, 400)
    cover.write_bytes(small)

    _update_artwork(album_dir, _single_track_release(), cover)
    assert cover.read_bytes() == big  # promoted

    plan = [ArtworkRevert("cover.jpg", artwork_store.digest(small), artwork_store.digest(big))]
    restored = tagger.restore_artwork(album_dir, plan)

    assert restored.restored == 1
    assert cover.read_bytes() == small
    # …and the undo is itself undoable: what it overwrote was kept in turn.
    assert artwork_store.path_for(artwork_store.digest(big)) is not None


def test_restoring_a_folder_cover_twice_is_a_no_op(album_with_tracks, tmp_path):
    from harmonist import artwork_store

    artwork_store.configure(tmp_path / "artwork")
    album_dir = album_with_tracks(1)
    cover = album_dir / "cover.jpg"
    small = _sized_jpeg(400, 400)
    cover.write_bytes(small)
    keep_one(small, mime="image/jpeg")

    plan = [ArtworkRevert("cover.jpg", artwork_store.digest(small), "sha-of-what-replaced-it")]
    first = tagger.restore_artwork(album_dir, plan)
    second = tagger.restore_artwork(album_dir, plan)

    assert (first.changed, second.changed) == (0, 0)  # already correct both times
    assert cover.read_bytes() == small


def test_gaps_are_filled_when_the_albums_own_image_wins(album_with_tracks, tmp_path):
    """#410 promotes the album's image to the folder cover and leaves the tracks
    alone — but a track with NO art is not "left alone", it is left empty. The
    gap should be filled from the winning image (#397)."""
    from harmonist import artwork_store

    artwork_store.configure(tmp_path / "artwork")
    album_dir = album_with_tracks(2)
    big = _sized_jpeg(1000, 1000)
    _embed_cover(album_dir / "01 Track 1.m4a", big)
    # Track 2 carries nothing at all.
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(_sized_jpeg(400, 400))

    tagger.tag_and_artwork(album_dir, _release_2_tracks(), cover_path=cover)

    assert bytes(MP4(album_dir / "01 Track 1.m4a")[ATOM_COVER][0]) == big  # untouched
    assert ATOM_COVER in MP4(album_dir / "02 Track 2.m4a"), "the gap was left empty"
    assert bytes(MP4(album_dir / "02 Track 2.m4a")[ATOM_COVER][0]) == big


def test_a_gap_is_filled_from_the_album_without_rewriting_the_rest(album_with_tracks, tmp_path):
    """#397 proper: one track missing art must not cost the others theirs. The
    folder cover here is no better — same size, different image — so filling the
    gap from the album's own image leaves nothing destroyed."""
    from harmonist import artwork_store

    artwork_store.configure(tmp_path / "artwork")
    album_dir = album_with_tracks(2)
    mine = _sized_jpeg(500, 500)
    _embed_cover(album_dir / "01 Track 1.m4a", mine)
    cover = tmp_path / "cover.jpg"
    theirs = _sized_jpeg(500, 500) + b"_a_different_image"
    cover.write_bytes(theirs)

    tagger.tag_and_artwork(album_dir, _release_2_tracks(), cover_path=cover)

    assert bytes(MP4(album_dir / "01 Track 1.m4a")[ATOM_COVER][0]) == mine  # not destroyed
    assert bytes(MP4(album_dir / "02 Track 2.m4a")[ATOM_COVER][0]) == mine  # gap filled
    assert cover.read_bytes() == theirs  # no promotion: ours is not better, only equal


def test_a_larger_archive_image_wins_and_is_written(album_with_tracks, tmp_path):
    """#276: the Cover Art Archive is the third candidate. Cached by an earlier
    check — a tagging never reaches the network — and it wins on size like any
    other, so it is embedded and the folder cover catches up."""
    from harmonist import artwork_store, cover_art

    artwork_store.configure(tmp_path / "artwork")
    cover_art.configure_cache(tmp_path / "caa")
    album_dir = album_with_tracks(1)
    mine = _sized_jpeg(500, 500)
    _embed_cover(album_dir / "01 Track 1.m4a", mine)
    cover = album_dir / "cover.jpg"
    folder = _sized_jpeg(800, 800)
    cover.write_bytes(folder)
    theirs = _sized_jpeg(1400, 1400)
    release = _single_track_release()
    cover_art.cache_image(release["id"], theirs, "image/jpeg")

    assert _update_artwork(album_dir, release, cover) == 1

    # The archive takes the FOLDER COVER, which is the cheap carrier, and the
    # tracks keep what they have (#479).
    assert bytes(MP4(album_dir / "01 Track 1.m4a")[ATOM_COVER][0]) == mine
    assert cover.read_bytes() == theirs
    # …and what it replaced is recoverable, since this overwrote a folder cover.
    assert artwork_store.path_for(artwork_store.digest(folder)) is not None


def test_a_smaller_archive_image_is_ignored(album_with_tracks, tmp_path):
    """Cached does not mean better. The archive loses like any other candidate
    that does not beat what is already there."""
    from harmonist import artwork_store, cover_art

    artwork_store.configure(tmp_path / "artwork")
    cover_art.configure_cache(tmp_path / "caa")
    album_dir = album_with_tracks(1)
    big = _sized_jpeg(2000, 2000)
    _embed_cover(album_dir / "01 Track 1.m4a", big)
    cover = album_dir / "cover.jpg"
    cover.write_bytes(_sized_jpeg(1000, 1000))
    release = _single_track_release()
    cover_art.cache_image(release["id"], _sized_jpeg(400, 400), "image/jpeg")

    _update_artwork(album_dir, release, cover)

    assert bytes(MP4(album_dir / "01 Track 1.m4a")[ATOM_COVER][0]) == big
    assert cover.read_bytes() == big  # the album's own image still won


def test_tagging_never_asks_the_archive(album_with_tracks, tmp_path, monkeypatch):
    """A tagging reads the cache and nothing else. `plan_album` runs this same
    code on the gardener's path, where a request per album is exactly what must
    not happen."""
    from harmonist import artwork_store, cover_art

    artwork_store.configure(tmp_path / "artwork")
    cover_art.configure_cache(tmp_path / "caa")

    def _boom(*a, **k):
        raise AssertionError("a tagging asked the Cover Art Archive")

    monkeypatch.setattr(cover_art, "check_front", _boom)
    album_dir = album_with_tracks(1)
    _embed_cover(album_dir / "01 Track 1.m4a", _sized_jpeg(500, 500))
    cover = album_dir / "cover.jpg"
    cover.write_bytes(_sized_jpeg(800, 800))

    tagger.tag_and_artwork(album_dir, _single_track_release(), cover_path=cover)


@pytest.mark.parametrize(
    ("source", "embiggened"),
    [(FIXTURES_DIR / "sine.m4a", True), (FIXTURES_DIR / "sine-aac.m4a", False)],
    ids=["alac", "aac"],
)
def test_a_larger_archive_image_wins_with_no_folder_cover(
    album_with_tracks, tmp_path, source, embiggened
):
    """The album shape an adopted library arrives in: art embedded in the files,
    no `cover.jpg` beside them (#442).

    The archive needs no folder cover to be a candidate — the folder file is not
    what carries it — so it is judged against the tracks' own image and written
    when it wins. The page says the same thing, through the same `beats`.

    Both containers are `.m4a`, so only the codec inside tells the tagger
    whether the tracks may be embiggened (#872). The archive's image is heavy:
    past the lossy cap for the AAC album, and no matter for the ALAC one.
    """
    from harmonist import artwork_store, cover_art

    artwork_store.configure(tmp_path / "artwork")
    cover_art.configure_cache(tmp_path / "caa")
    album_dir = album_with_tracks(2, source=source)
    mine = _sized_jpeg(500, 500)
    for track in ("01 Track 1.m4a", "02 Track 2.m4a"):
        _embed_cover(album_dir / track, mine)
    theirs = _sized_jpeg(1400, 1400, padding=_HEAVY)
    release = _release_2_tracks()
    cover_art.cache_image(release["id"], theirs, "image/jpeg")

    changed = _update_artwork(album_dir, release, None)

    # The folder cover the album lacked, from the archive (#469). On lossless
    # audio the tracks take it too (#872); on lossy they keep the image they
    # carry when it would grow them by too much (#479).
    assert changed == (3 if embiggened else 1)
    tracks = mine if not embiggened else theirs
    assert bytes(MP4(album_dir / "01 Track 1.m4a")[ATOM_COVER][0]) == tracks
    assert bytes(MP4(album_dir / "02 Track 2.m4a")[ATOM_COVER][0]) == tracks
    assert (album_dir / "cover.jpg").read_bytes() == theirs
    # …and pressing again finds everything already where it belongs.
    assert _update_artwork(album_dir, release, None) == 0


def test_a_smaller_archive_image_is_ignored_with_no_folder_cover(album_with_tracks, tmp_path):
    """With no cover file the tracks' own image is the incumbent, and it keeps
    the tie: a same-sized different picture is not an improvement. It is also
    what the missing folder cover is created from — the largest image the album
    can offer, which here is its own."""
    from harmonist import artwork_store, cover_art

    artwork_store.configure(tmp_path / "artwork")
    cover_art.configure_cache(tmp_path / "caa")
    album_dir = album_with_tracks(1)
    mine = _sized_jpeg(1400, 1400)
    _embed_cover(album_dir / "01 Track 1.m4a", mine)
    release = _single_track_release()
    cover_art.cache_image(release["id"], _sized_jpeg(1400, 1400) + b"_other", "image/jpeg")

    assert _update_artwork(album_dir, release, None) == 1
    assert bytes(MP4(album_dir / "01 Track 1.m4a")[ATOM_COVER][0]) == mine
    assert (album_dir / "cover.jpg").read_bytes() == mine


def test_per_track_artwork_survives_an_archive_cover_with_no_folder_cover(
    album_with_tracks, tmp_path
):
    """The promise, and the report that says Harmonist made a decision.

    The sleeves survive structurally — an album with more than one image has no
    single `_album_image`, so nothing measurable is on offer for the archive to
    beat — and that held before this change too. What changes is that the album
    now SAYS so: the per-track-art guard used to be keyed on there being a
    folder cover, so a coverless compilation fell out through the early return
    with the flag unset, and its History recorded nothing about the images
    Harmonist chose not to touch (#260, #442).
    """
    from harmonist import artwork_store, cover_art

    artwork_store.configure(tmp_path / "artwork")
    cover_art.configure_cache(tmp_path / "caa")
    album_dir = album_with_tracks(2)
    first, second = _sized_jpeg(500, 500), _sized_jpeg(500, 500) + b"_different"
    _embed_cover(album_dir / "01 Track 1.m4a", first)
    _embed_cover(album_dir / "02 Track 2.m4a", second)
    release = _release_2_tracks()
    archive = _sized_jpeg(3000, 3000)
    cover_art.cache_image(release["id"], archive, "image/jpeg")

    # One write: the folder cover the album lacked, from the archive. The
    # sleeves are user data and nothing overwrites them; a compilation's first
    # sleeve is not the album's cover, but the archive's front cover is.
    assert _update_artwork(album_dir, release, None) == 1
    assert bytes(MP4(album_dir / "01 Track 1.m4a")[ATOM_COVER][0]) == first
    assert bytes(MP4(album_dir / "02 Track 2.m4a")[ATOM_COVER][0]) == second
    assert (album_dir / "cover.jpg").read_bytes() == archive
    # …and it is reported as the decision it is, rather than as nothing having
    # happened. This is the half the guard change actually moves.
    plan = tagger.decide_artwork(album_dir, sorted(album_dir.glob("*.m4a")), None)
    assert plan.preserves_per_track_art is True


def test_a_compilation_with_no_archive_cover_gets_no_folder_cover(album_with_tracks, tmp_path):
    """Per-track artwork and nothing from outside: no image is the album's, so
    none is written — not even into the folder, where the first sleeve would
    claim to be the cover of a record it is one track of."""
    from harmonist import cover_art

    cover_art.configure_cache(tmp_path / "caa")  # configured, and empty
    album_dir = album_with_tracks(2)
    _embed_cover(album_dir / "01 Track 1.m4a", _sized_jpeg(500, 500))
    _embed_cover(album_dir / "02 Track 2.m4a", _sized_jpeg(900, 900))

    assert _update_artwork(album_dir, _release_2_tracks(), None) == 0
    tagger.tag_album(album_dir, _release_2_tracks())
    assert cover_art.cached_cover(album_dir) is None


def test_a_losing_archive_still_lets_the_albums_own_art_fill_a_gap(album_with_tracks, tmp_path):
    """The consequence of making the tracks' image the incumbent (#442).

    Once there is a candidate to weigh, the album's own image is a real winner
    rather than the None a coverless album used to get — so #397's rule reaches
    an album with no `cover.jpg`, and the track that lost its art is filled from
    the rest. Additive: the track that HAS art keeps exactly what it had.
    """
    from harmonist import artwork_store, cover_art

    artwork_store.configure(tmp_path / "artwork")
    cover_art.configure_cache(tmp_path / "caa")
    album_dir = album_with_tracks(2)
    mine = _sized_jpeg(500, 500)
    _embed_cover(album_dir / "01 Track 1.m4a", mine)  # …and track 2 has none
    release = _release_2_tracks()
    cover_art.cache_image(release["id"], _sized_jpeg(300, 300), "image/jpeg")

    tagger.tag_and_artwork(album_dir, release)

    assert bytes(MP4(album_dir / "01 Track 1.m4a")[ATOM_COVER][0]) == mine
    assert bytes(MP4(album_dir / "02 Track 2.m4a")[ATOM_COVER][0]) == mine


# ---------- the folder cover, created from the plan (#457, #469) ----------


def _audit(prefix: str) -> list:
    from harmonist import activity_store
    from harmonist.activity_store import Source

    return [
        e for e in activity_store.recent(200, source=Source.AUDIT) if e.message.startswith(prefix)
    ]


def test_a_first_tagging_creates_the_folder_cover_from_the_albums_own_image(
    album_with_tracks, tmp_path, monkeypatch
):
    """The shape a Bandcamp download arrives in: art embedded, no `cover.jpg`.
    The cover is created from the winner of the size rule, like every other
    image a tagging writes — the album's own here, with nothing from the
    archive — and recorded as the addition it is."""
    from harmonist import activity_store, cover_art, id_registry, images

    activity_store.init(tmp_path / "audit.db")
    monkeypatch.setattr(cover_art, "_caa_root", None)
    album_dir = album_with_tracks(2)
    mine = _sized_jpeg(800, 800)
    _embed_cover(album_dir / "01 Track 1.m4a", mine)

    tagger.tag_and_artwork(album_dir, _release_2_tracks())

    assert (album_dir / "cover.jpg").read_bytes() == mine
    assert bytes(MP4(album_dir / "02 Track 2.m4a")[ATOM_COVER][0]) == mine  # the gap
    digest = images.digest(mine)
    [write] = _audit("cover.write")
    assert "overwrote=False" in write.message
    assert f"digest={digest}" in write.message
    # Under the id the album answers to before any sidecar names it (#456).
    assert write.album_id == id_registry.peek(album_dir)
    # …and in the shape History renders and the artwork Undo reads: the image
    # added, and the absence it was added to.
    [line] = [e for e in _audit("tag.track") if "file=cover.jpg" in e.message]
    detail = activity_store.tag_changes_for([line.id])[line.id]
    assert detail.changes == {owned.ARTWORK: [None, digest]}

    # A second tagging finds the cover there and writes nothing more.
    tagger.tag_and_artwork(album_dir, _release_2_tracks())
    assert len(_audit("cover.write")) == 1


def test_a_larger_archive_image_becomes_the_created_cover(album_with_tracks, tmp_path, monkeypatch):
    """What a tagging fetched from the archive is a candidate, not the folder
    cover by right: it lands because it is the largest image on offer. The track
    that already has art keeps it — a tagging replaces nothing (#418)."""
    from harmonist import activity_store, cover_art

    activity_store.init(tmp_path / "audit.db")
    monkeypatch.setattr(cover_art, "_caa_root", None)
    # Lossy, and heavy enough that #479 keeps the tracks' own image: a light
    # image, or lossless audio, would take the archive's into both (#872).
    album_dir = album_with_tracks(2, source=FIXTURES_DIR / "sine-aac.m4a")
    mine = _sized_jpeg(800, 800)
    _embed_cover(album_dir / "01 Track 1.m4a", mine)
    theirs = _sized_jpeg(3000, 3000, padding=_HEAVY)

    tagger.tag_and_artwork(
        album_dir, _release_2_tracks(), archive=cover_art.Front(theirs, "image/jpeg")
    )

    # TWO IMAGES IN ONE ACTION (#479), and the reason the plan carries both:
    # the folder cover takes the archive's, because it is the better image and
    # cheap to hold; the artless track is filled from the album's OWN, so it
    # matches its sibling instead of standing out from it.
    assert (album_dir / "cover.jpg").read_bytes() == theirs
    assert bytes(MP4(album_dir / "01 Track 1.m4a")[ATOM_COVER][0]) == mine
    assert bytes(MP4(album_dir / "02 Track 2.m4a")[ATOM_COVER][0]) == mine


def test_a_smaller_archive_image_does_not_become_the_created_cover(
    album_with_tracks, tmp_path, monkeypatch
):
    """The ladder this replaced took the archive first whatever its size, and
    gave an album with a 3000px image in its tracks a 1200px `cover.jpg` — which
    the album page then offered to replace (#457)."""
    from harmonist import activity_store, cover_art

    activity_store.init(tmp_path / "audit.db")
    monkeypatch.setattr(cover_art, "_caa_root", None)
    album_dir = album_with_tracks(1)
    mine = _sized_jpeg(3000, 3000)
    _embed_cover(album_dir / "01 Track 1.m4a", mine)

    tagger.tag_and_artwork(
        album_dir,
        _single_track_release(),
        archive=cover_art.Front(_sized_jpeg(1200, 1200), "image/jpeg"),
    )

    assert (album_dir / "cover.jpg").read_bytes() == mine


def test_a_tagging_writes_no_artwork_its_preview_did_not_show(
    album_with_tracks, tmp_path, monkeypatch, caplog
):
    """Re-tag carries the page's fingerprint of what it would add. A plan that
    no longer matches it — the album changed after the page was drawn — tags the
    album and writes no image at all, and says so (#469)."""
    import logging

    from harmonist import activity_store, artwork, cover_art

    activity_store.init(tmp_path / "audit.db")
    monkeypatch.setattr(cover_art, "_caa_root", None)
    album_dir = album_with_tracks(2)
    _embed_cover(album_dir / "01 Track 1.m4a", _sized_jpeg(800, 800))
    files = sorted(album_dir.glob("*.m4a"))
    shown = tagger.decide_artwork(album_dir, files, None).fingerprint(artwork.Scope.ADDITIONS)
    # …and then the image the page showed is swapped for another.
    _embed_cover(album_dir / "01 Track 1.m4a", _sized_jpeg(900, 900))

    with caplog.at_level(logging.WARNING, logger="harmonist"):
        tagger.tag_and_artwork(album_dir, _release_2_tracks(), expected_artwork=shown)

    assert not (album_dir / "cover.jpg").exists()
    assert ATOM_COVER not in MP4(album_dir / "02 Track 2.m4a")
    # The tags are the point, and they were written.
    assert (
        MP4(album_dir / "02 Track 2.m4a")[ATOM_MB_ALBUM_ID][0].decode()
        == (_release_2_tracks()["id"])
    )
    assert "changed after the page showed it" in caplog.text


def test_a_tagging_writes_the_artwork_its_preview_showed(album_with_tracks, tmp_path, monkeypatch):
    """The same check passing — without this, a mutation that withheld every
    page-driven tagging's artwork would go unnoticed."""
    from harmonist import activity_store, artwork, cover_art

    activity_store.init(tmp_path / "audit.db")
    monkeypatch.setattr(cover_art, "_caa_root", None)
    album_dir = album_with_tracks(2)
    mine = _sized_jpeg(800, 800)
    _embed_cover(album_dir / "01 Track 1.m4a", mine)
    files = sorted(album_dir.glob("*.m4a"))
    shown = tagger.decide_artwork(album_dir, files, None).fingerprint(artwork.Scope.ADDITIONS)

    tagger.tag_and_artwork(album_dir, _release_2_tracks(), expected_artwork=shown)

    assert (album_dir / "cover.jpg").read_bytes() == mine
    assert bytes(MP4(album_dir / "02 Track 2.m4a")[ATOM_COVER][0]) == mine


def test_the_artwork_action_leaves_an_image_changed_since_its_plan(album_with_tracks, tmp_path):
    """Every target is re-read before it is written. An edit made between the
    plan and the write stands, and is named in the outcome (#469)."""
    from harmonist import activity_store, artwork_store

    activity_store.init(tmp_path / "audit.db")
    artwork_store.configure(tmp_path / "artwork")
    album_dir = album_with_tracks(2)
    _embed_cover(album_dir / "01 Track 1.m4a", _sized_jpeg(400, 400))  # track 2 has none
    cover = album_dir / "cover.jpg"
    cover.write_bytes(_sized_jpeg(1400, 1400))
    files = sorted(album_dir.glob("*.m4a"))
    plan = tagger.decide_artwork(album_dir, files, cover, overwrite_art=True)
    theirs = _sized_jpeg(400, 400) + b"_edited_since"
    _embed_cover(album_dir / "01 Track 1.m4a", theirs)

    outcome = tagger.apply_artwork(album_dir, plan, files=files, cover_path=cover)

    assert outcome.stale == ("01 Track 1.m4a",)
    assert outcome.changed == 1
    assert bytes(MP4(album_dir / "01 Track 1.m4a")[ATOM_COVER][0]) == theirs
    assert bytes(MP4(album_dir / "02 Track 2.m4a")[ATOM_COVER][0]) == cover.read_bytes()


def test_rows_chosen_separately_take_different_images_in_one_apply(album_with_tracks, tmp_path):
    """One plan, two images for the tracks (#659): track 1 chose the archive's
    image, and track 2's gap keeps the size rule's suggestion — the album's own
    image, which is track 1's. That image has to be read off track 1 BEFORE
    track 1 is overwritten, or the fill finds the archive's bytes there and
    refuses as if the album had changed under it."""
    from harmonist import activity_store, artwork, artwork_store, cover_art, images

    activity_store.init(tmp_path / "audit.db")
    artwork_store.configure(tmp_path / "artwork")
    album_dir = album_with_tracks(2)
    mine = _sized_jpeg(400, 400)
    theirs = _sized_jpeg(300, 300) + b"_archive"
    _embed_cover(album_dir / "01 Track 1.m4a", mine)  # track 2 has none
    files = sorted(album_dir.glob("*.m4a"))
    archive = cover_art.Front(data=theirs, mime="image/jpeg")
    plan = tagger.decide_artwork(
        album_dir,
        files,
        None,
        archive=archive,
        choices={images.digest(mine): artwork.Choice.ARCHIVE},
        folder_cover=artwork.FolderCoverPolicy.NEVER,
    )

    outcome = tagger.apply_artwork(album_dir, plan, files=files, cover_path=None, archive=archive)

    assert outcome.changed == 2 and not outcome.stale
    assert bytes(MP4(album_dir / "01 Track 1.m4a")[ATOM_COVER][0]) == theirs
    assert bytes(MP4(album_dir / "02 Track 2.m4a")[ATOM_COVER][0]) == mine


def test_a_row_picked_by_archive_id_is_written_from_that_image(album_with_tracks, tmp_path):
    """A pick names a particular archive image (#659); its original is what
    gets written — not the release's front, which the size rule weighs."""
    from harmonist import activity_store, artwork, artwork_store, cover_art, images

    activity_store.init(tmp_path / "audit.db")
    artwork_store.configure(tmp_path / "artwork")
    album_dir = album_with_tracks(2)
    mine = _sized_jpeg(400, 400)
    front = _sized_jpeg(300, 300) + b"_front"
    picked = _sized_jpeg(500, 500) + b"_picked"
    for track in ("01 Track 1.m4a", "02 Track 2.m4a"):
        _embed_cover(album_dir / track, mine)
    files = sorted(album_dir.glob("*.m4a"))
    archive = cover_art.Front(data=front, mime="image/jpeg")
    picks = {"777": cover_art.Front(data=picked, mime="image/jpeg")}
    plan = tagger.decide_artwork(
        album_dir,
        files,
        None,
        archive=archive,
        picks=picks,
        choices={images.digest(mine): "777"},
        folder_cover=artwork.FolderCoverPolicy.NEVER,
    )

    outcome = tagger.apply_artwork(
        album_dir, plan, files=files, cover_path=None, archive=archive, picks=picks
    )

    assert outcome.changed == 2
    for track in ("01 Track 1.m4a", "02 Track 2.m4a"):
        assert bytes(MP4(album_dir / track)[ATOM_COVER][0]) == picked


def test_a_track_whose_image_cannot_be_written_is_named_not_raised(
    album_with_tracks, tmp_path, monkeypatch
):
    """A failed artwork write is one file's bad news, not the tagging's (#494).

    The exception went all the way out of `apply_artwork` — past a composition
    layer that catches only `ArtworkChangedError` — and reached the route as
    "Re-tag failed", after the tags had already been written and with the
    sidecar bookkeeping skipped. The outcome has had a place to say this all
    along: `failed` is what the folder cover already uses.
    """
    from harmonist import activity_store, artwork_store

    activity_store.init(tmp_path / "audit.db")
    artwork_store.configure(tmp_path / "artwork")
    album_dir = album_with_tracks(2)
    cover = album_dir / "cover.jpg"
    cover.write_bytes(_sized_jpeg(1400, 1400))
    files = sorted(album_dir.glob("*.m4a"))
    plan = tagger.decide_artwork(album_dir, files, cover, overwrite_art=True)
    doomed = album_dir / "01 Track 1.m4a"
    real = formats_mod.write_cover

    def fail_on_the_doomed_one(path, data):
        if path == doomed:
            raise OSError("no space left on device")
        real(path, data)

    monkeypatch.setattr(formats_mod, "write_cover", fail_on_the_doomed_one)

    outcome = tagger.apply_artwork(album_dir, plan, files=files, cover_path=cover)

    assert outcome.failed == ("01 Track 1.m4a",)
    # The other track still got its image: one bad file does not stop the rest.
    assert outcome.changed == 1
    assert ATOM_COVER not in MP4(doomed)
    assert bytes(MP4(album_dir / "02 Track 2.m4a")[ATOM_COVER][0]) == cover.read_bytes()


def test_the_artwork_action_refuses_a_winner_that_has_moved(album_with_tracks, tmp_path):
    """The plan names an image by digest. If the file it was found in now holds
    something else, nothing is written — the preview described the old one."""
    from harmonist import activity_store

    activity_store.init(tmp_path / "audit.db")
    album_dir = album_with_tracks(1)
    cover = album_dir / "cover.jpg"
    cover.write_bytes(_sized_jpeg(1400, 1400))
    files = sorted(album_dir.glob("*.m4a"))
    plan = tagger.decide_artwork(album_dir, files, cover)
    cover.write_bytes(_sized_jpeg(1400, 1400) + b"_swapped")

    with pytest.raises(tagger.ArtworkChangedError):
        tagger.apply_artwork(album_dir, plan, files=files, cover_path=cover)

    assert ATOM_COVER not in MP4(files[0])


# ---------- no retained backup, no replacement (#470) ----------


def _plan_over(album_dir, cover, *, overwrite=True):
    """A plan that REPLACES the embedded art, which is what these tests are
    about. Asked for explicitly since #479: a bigger folder cover no longer
    proposes it on its own."""
    files = sorted(album_dir.glob("*.m4a"))
    return files, tagger.decide_artwork(album_dir, files, cover, overwrite_art=overwrite)


def test_an_embedded_image_that_cannot_be_kept_is_not_replaced(album_with_tracks, tmp_path):
    """No store at all — nothing can be kept, so nothing is replaced, and the
    outcome names what was left. The addition beside it destroys nothing and
    still happens."""
    from harmonist import activity_store, artwork_store

    activity_store.init(tmp_path / "audit.db")
    artwork_store.configure(None)
    album_dir = album_with_tracks(2)
    mine = _sized_jpeg(400, 400)
    _embed_cover(album_dir / "01 Track 1.m4a", mine)  # track 2 has none
    cover = album_dir / "cover.jpg"
    cover.write_bytes(_sized_jpeg(1400, 1400))
    files, plan = _plan_over(album_dir, cover)

    outcome = tagger.apply_artwork(album_dir, plan, files=files, cover_path=cover)

    assert outcome.unkept == ("01 Track 1.m4a",)
    assert bytes(MP4(album_dir / "01 Track 1.m4a")[ATOM_COVER][0]) == mine
    assert bytes(MP4(album_dir / "02 Track 2.m4a")[ATOM_COVER][0]) == cover.read_bytes()
    # No record claims the refused replacement happened.
    assert not [e for e in _audit("tag.track") if "01 Track 1" in e.message]


def test_a_folder_cover_that_cannot_be_kept_is_not_replaced(album_with_tracks, tmp_path):
    """A zero cap: a store that keeps nothing disables replacement, not merely
    its undo."""
    from harmonist import activity_store, artwork_store

    activity_store.init(tmp_path / "audit.db")
    artwork_store.configure(tmp_path / "artwork", max_bytes=0)
    album_dir = album_with_tracks(1)
    _embed_cover(album_dir / "01 Track 1.m4a", _sized_jpeg(1400, 1400))
    cover = album_dir / "cover.jpg"
    small = _sized_jpeg(400, 400)
    cover.write_bytes(small)
    # The ordinary rule: the album's own bigger image promotes into the folder
    # cover (#410), which is the replacement this test is about.
    files, plan = _plan_over(album_dir, cover, overwrite=False)

    outcome = tagger.apply_artwork(album_dir, plan, files=files, cover_path=cover)

    assert outcome.unkept == ("cover.jpg",)
    assert cover.read_bytes() == small
    assert not _audit("cover.write")


def test_a_store_that_cannot_be_written_replaces_nothing(album_with_tracks, tmp_path):
    """The write itself failing — here, a file where the store's directory
    should be."""
    from harmonist import activity_store, artwork_store

    activity_store.init(tmp_path / "audit.db")
    blocked = tmp_path / "artwork"
    blocked.write_bytes(b"not a directory")
    artwork_store.configure(blocked)
    album_dir = album_with_tracks(1)
    mine = _sized_jpeg(400, 400)
    _embed_cover(album_dir / "01 Track 1.m4a", mine)
    cover = album_dir / "cover.jpg"
    cover.write_bytes(_sized_jpeg(1400, 1400))
    files, plan = _plan_over(album_dir, cover)

    outcome = tagger.apply_artwork(album_dir, plan, files=files, cover_path=cover)

    assert outcome.unkept == ("01 Track 1.m4a",)
    assert bytes(MP4(album_dir / "01 Track 1.m4a")[ATOM_COVER][0]) == mine


def test_when_only_some_backups_fit_only_those_images_are_replaced(
    album_with_tracks, tmp_path, caplog
):
    """Two distinct images to replace and room to keep one. Kept one at a time,
    the sweep for the second evicted the first after its caller had been told it
    was safe — and the first image was then overwritten with no copy anywhere.
    Kept together, exactly the one that survived is replaced; the other track
    keeps its image, and the tagging still writes every tag."""
    import logging

    from harmonist import activity_store, artwork_store

    activity_store.init(tmp_path / "audit.db")
    first = _sized_jpeg(500, 500) + b"_one" * 50
    second = _sized_jpeg(500, 500) + b"_two" * 50
    artwork_store.configure(tmp_path / "artwork", max_bytes=len(first) + 10)
    album_dir = album_with_tracks(2)
    _embed_cover(album_dir / "01 Track 1.m4a", first)
    _embed_cover(album_dir / "02 Track 2.m4a", second)
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(_sized_jpeg(1400, 1400))
    originals = {"01 Track 1.m4a": first, "02 Track 2.m4a": second}

    with caplog.at_level(logging.WARNING, logger="harmonist"):
        tagger.tag_and_artwork(album_dir, _release_2_tracks(), cover, overwrite_art=True)

    now = {name: bytes(MP4(album_dir / name)[ATOM_COVER][0]) for name in originals}
    replaced = [name for name, art in now.items() if art == cover.read_bytes()]
    assert len(replaced) == 1
    [left] = set(originals) - set(replaced)
    assert now[left] == originals[left]
    # The image that WAS overwritten has its copy — the whole point.
    assert artwork_store.path_for(artwork_store.digest(originals[replaced[0]])) is not None
    for name in originals:
        assert MP4(album_dir / name)[ATOM_MB_ALBUM_ID][0].decode() == _release_2_tracks()["id"]
    assert "could not be kept" in caplog.text


def test_an_undo_that_cannot_keep_what_it_overwrites_is_refused(album_with_tracks, tmp_path):
    """An undo overwrites too, and is refused whole rather than done in part —
    a partial restore is a state the album never had."""
    from harmonist import activity_store, artwork_store

    activity_store.init(tmp_path / "audit.db")
    store = tmp_path / "artwork"
    artwork_store.configure(store)
    album_dir = album_with_tracks(1)
    track = album_dir / "01 Track 1.m4a"
    old = _sized_jpeg(500, 500)
    key = keep_one(old)
    assert key is not None
    new = _sized_jpeg(900, 900) + b"_since"
    _embed_cover(track, new)
    # No room left to keep the image the undo would destroy.
    artwork_store.configure(store, max_bytes=len(old) - 1)

    with pytest.raises(tagger.ArtworkUnavailableError, match="could not be kept"):
        tagger.restore_artwork(
            album_dir, [ArtworkRevert(track.name, key, artwork_store.digest(new))]
        )

    assert bytes(MP4(track)[ATOM_COVER][0]) == new


# ---------- undoing an addition back to absence (#471) ----------


def _undo_latest(album_dir, *, paths=None):
    """Undo every artwork change recorded so far — what History's button runs,
    for tests that make one change."""
    from harmonist import tag_history

    return tagger.restore_artwork(
        album_dir, tag_history.artwork_revert_plan(_detail()), paths=paths
    )


def test_undoing_a_taggings_additions_takes_them_off_again(
    album_with_tracks, tmp_path, monkeypatch
):
    """A tagging filled a track that had no image and created the folder cover.
    Undo takes both back to absence — and leaves the tags, the image the
    tagging did not touch, and every unrelated file exactly as they are."""
    from harmonist import activity_store, artwork_store, cover_art

    activity_store.init(tmp_path / "audit.db")
    artwork_store.configure(tmp_path / "artwork")
    monkeypatch.setattr(cover_art, "_caa_root", None)
    album_dir = album_with_tracks(2)
    mine = _sized_jpeg(800, 800)
    _embed_cover(album_dir / "01 Track 1.m4a", mine)
    (album_dir / "notes.txt").write_text("the user's own file")
    tagger.tag_and_artwork(album_dir, _release_2_tracks())
    assert (album_dir / "cover.jpg").exists()
    assert ATOM_COVER in MP4(album_dir / "02 Track 2.m4a")
    files = sorted(album_dir.glob("*.m4a"))
    tags = {f: formats_mod.read_owned(f) for f in files}

    outcome = _undo_latest(album_dir)

    assert (outcome.removed, outcome.restored, outcome.stale) == (2, 0, ())
    assert ATOM_COVER not in MP4(album_dir / "02 Track 2.m4a")
    assert not (album_dir / "cover.jpg").exists()
    assert bytes(MP4(album_dir / "01 Track 1.m4a")[ATOM_COVER][0]) == mine
    assert {f: formats_mod.read_owned(f) for f in files} == tags
    assert (album_dir / "notes.txt").read_text() == "the user's own file"
    # What it took off is kept, as any image an undo destroys is.
    assert artwork_store.path_for(artwork_store.digest(mine)) is not None
    # …and a second undo finds nothing left to do.
    assert _undo_latest(album_dir).changed == 0


def test_undoing_an_addition_leaves_a_picture_added_since_alone(
    album_with_tracks, tmp_path, monkeypatch
):
    """DATA SAFETY (#489): a track can carry more than one image. The undo takes
    back off the one the change added — the cover Harmonist read, kept and
    wrote — and leaves a back cover appended afterwards, which Harmonist never
    saw, never kept, and could not put back."""
    from harmonist import activity_store, artwork_store, cover_art

    activity_store.init(tmp_path / "audit.db")
    artwork_store.configure(tmp_path / "artwork")
    monkeypatch.setattr(cover_art, "_caa_root", None)
    album_dir = album_with_tracks(2)
    mine = _sized_jpeg(800, 800)
    _embed_cover(album_dir / "01 Track 1.m4a", mine)
    tagger.tag_and_artwork(album_dir, _release_2_tracks())
    filled = album_dir / "02 Track 2.m4a"
    booklet = _sized_jpeg(200, 200) + b"_booklet"
    _append_cover(filled, booklet)

    outcome = _undo_latest(album_dir)

    assert [bytes(c) for c in MP4(filled)[ATOM_COVER]] == [booklet]
    assert outcome.stale == ()


@pytest.mark.parametrize("extra_native_picture", [False, True])
def test_flac_addition_undo_preserves_pictures_in_both_locations(tmp_path, extra_native_picture):
    """Undo removes the native picture it added, not a comment picture added
    since. Both storage locations can coexist in a FLAC file (#508)."""
    import base64

    from mutagen.flac import FLAC, Picture

    from harmonist import activity_store, artwork_store

    activity_store.init(tmp_path / "audit.db")
    artwork_store.configure(tmp_path / "artwork")
    album_dir = tmp_path / "album"
    album_dir.mkdir()
    track = album_dir / "track.flac"
    shutil.copy(Path(__file__).parent / "fixtures" / "sine.flac", track)
    mine = _sized_jpeg(800, 800)
    cover = album_dir / "cover.jpg"
    cover.write_bytes(mine)
    plan = tagger.decide_artwork(album_dir, [track], cover)
    assert tagger.apply_artwork(album_dir, plan, files=[track], cover_path=cover).changed == 1

    booklet = Picture()
    booklet.type = 4
    booklet.mime = "image/jpeg"
    booklet.desc = "Back cover added afterwards"
    booklet.data = _sized_jpeg(200, 200) + b"_booklet"
    encoded = base64.b64encode(booklet.write()).decode("ascii")
    audio = FLAC(track)
    audio["metadata_block_picture"] = [encoded]
    audio["comment"] = ["Keep this personal note"]
    if extra_native_picture:
        audio.add_picture(booklet)
    audio.save()
    tags = dict(FLAC(track).tags)
    remaining_native = [p.write() for p in FLAC(track).pictures[1:]]

    outcome = _undo_latest(album_dir)

    restored = FLAC(track)
    assert dict(restored.tags) == tags
    assert [p.write() for p in restored.pictures] == remaining_native
    assert (outcome.removed, outcome.restored, outcome.stale) == (1, 0, ())
    assert formats_mod.read_cover(track) == (booklet.data, booklet.mime)
    assert artwork_store.path_for(artwork_store.digest(mine)) is not None
    before_repeat = track.read_bytes()
    assert _undo_latest(album_dir).changed == 0
    assert track.read_bytes() == before_repeat


def test_one_artwork_action_undoes_its_additions_and_replacements_together(
    album_with_tracks, tmp_path
):
    from harmonist import activity_store, artwork_store

    activity_store.init(tmp_path / "audit.db")
    artwork_store.configure(tmp_path / "artwork")
    album_dir = album_with_tracks(2)
    small = _sized_jpeg(400, 400)
    _embed_cover(album_dir / "01 Track 1.m4a", small)  # track 2 has none
    cover = album_dir / "cover.jpg"
    big = _sized_jpeg(1400, 1400)
    cover.write_bytes(big)
    # Explicitly, so the action really does both: a bigger folder cover is a
    # layout rather than an upgrade since #479.
    _update_artwork(album_dir, _release_2_tracks(), cover, overwrite_art=True)

    outcome = _undo_latest(album_dir)

    assert (outcome.restored, outcome.removed) == (1, 1)
    assert bytes(MP4(album_dir / "01 Track 1.m4a")[ATOM_COVER][0]) == small
    assert ATOM_COVER not in MP4(album_dir / "02 Track 2.m4a")
    assert cover.read_bytes() == big  # never part of the change


def test_an_image_put_there_since_is_not_taken_away(album_with_tracks, tmp_path, monkeypatch):
    """The undo acts only where a file still carries what the change left. One
    the user has changed since keeps their image, and is named."""
    from harmonist import activity_store, artwork_store, cover_art

    activity_store.init(tmp_path / "audit.db")
    artwork_store.configure(tmp_path / "artwork")
    monkeypatch.setattr(cover_art, "_caa_root", None)
    album_dir = album_with_tracks(2)
    _embed_cover(album_dir / "01 Track 1.m4a", _sized_jpeg(800, 800))
    tagger.tag_and_artwork(album_dir, _release_2_tracks())
    theirs = _sized_jpeg(900, 900) + b"_the_users"
    _embed_cover(album_dir / "02 Track 2.m4a", theirs)

    outcome = _undo_latest(album_dir)

    assert outcome.stale == ("02 Track 2.m4a",)
    assert bytes(MP4(album_dir / "02 Track 2.m4a")[ATOM_COVER][0]) == theirs
    assert not (album_dir / "cover.jpg").exists()  # still what the change left


def test_additions_across_split_discs_come_off_the_right_files(tmp_path):
    from harmonist import activity_store, artwork_store

    activity_store.init(tmp_path / "audit.db")
    artwork_store.configure(tmp_path / "artwork")
    cd1, files = _split_album(tmp_path)
    cover = cd1 / "cover.jpg"
    cover.write_bytes(_sized_jpeg(600, 600))
    tagger.tag_and_artwork(cd1, _release_2_tracks_same_title(), cover, files=files)
    assert all(ATOM_COVER in MP4(f) for f in files)

    outcome = _undo_latest(cd1, paths=[f.parent for f in files])

    assert outcome.removed == 2
    assert not any(ATOM_COVER in MP4(f) for f in files)
    assert cover.exists()  # it was there before the tagging, and stays


def test_unreadable_folder_art_does_not_block_tags(
    album_with_tracks, tmp_path, monkeypatch, caplog
):
    from harmonist import activity_store, cover_art

    activity_store.init(tmp_path / "audit.db")
    monkeypatch.setattr(cover_art, "_caa_root", None)
    album = album_with_tracks(2)
    cover = album / "cover.jpg"
    cover.write_bytes(_sized_jpeg(800, 800))
    original = _sized_jpeg(400, 400)
    _embed_cover(album / "01 Track 1.m4a", original)
    read = Path.read_bytes

    def deny(path):
        if path == cover:
            raise PermissionError("cannot read folder cover")
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", deny)
    outcome = tagger.tag_and_artwork(album, _release_2_tracks(), cover)

    assert outcome.files == 2
    assert outcome.artwork_unavailable
    assert outcome.artwork.changed == 0
    for path in sorted(album.glob("*.m4a")):
        assert MP4(path)[ATOM_MB_ALBUM_ID][0].decode() == "rel-aaa"
    assert bytes(MP4(album / "01 Track 1.m4a")[ATOM_COVER][0]) == original
    assert ATOM_COVER not in MP4(album / "02 Track 2.m4a")
    assert read(cover) == _sized_jpeg(800, 800)
    assert "could not prepare artwork" in caplog.text
    assert _audit("tag.track")
    # Repeating writes no new track changes; the still-unreadable art remains
    # a reported failure, not a successful no-op.
    count = len(_audit("tag.track"))
    again = tagger.tag_and_artwork(album, _release_2_tracks(), cover)
    assert again.artwork_unavailable
    assert len(_audit("tag.track")) == count
    # Correcting permissions is sufficient to retry the artwork normally.
    monkeypatch.setattr(Path, "read_bytes", read)
    recovered = tagger.tag_and_artwork(album, _release_2_tracks(), cover)
    assert not recovered.artwork_unavailable
    assert recovered.artwork.changed == 1
    assert bytes(MP4(album / "02 Track 2.m4a")[ATOM_COVER][0]) == original
    assert tagger.tag_and_artwork(album, _release_2_tracks(), cover).artwork.changed == 0


def test_tag_mismatch_is_checked_before_unreadable_art(album_with_tracks, monkeypatch):
    album = album_with_tracks(1)
    cover = album / "cover.jpg"
    cover.write_bytes(b"cover")
    before = (album / "01 Track 1.m4a").read_bytes()
    read = Path.read_bytes

    def deny(path):
        if path == cover:
            raise PermissionError("cannot read folder cover")
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", deny)
    with pytest.raises(TagMismatchError):
        tagger.tag_and_artwork(album, _release_2_tracks(), cover)
    assert (album / "01 Track 1.m4a").read_bytes() == before


def _vorbis_album(tmp_path):
    from mutagen.flac import FLAC

    from harmonist import activity_store

    activity_store.init(tmp_path / "audit.db")
    album = tmp_path / "album"
    album.mkdir()
    files = [album / "01.flac", album / "02.flac"]
    for path in files:
        shutil.copy(FIXTURES_DIR / "sine.flac", path)
    release = _release_2_tracks()
    tagger.tag_album(album, release)
    for path, missing in zip(
        files, [("TOTALTRACKS", "TOTALDISCS"), ("TRACKTOTAL", "DISCTOTAL")], strict=True
    ):
        audio = FLAC(path)
        for key in missing:
            if key in audio:
                del audio[key]
        audio["COMMENT"] = ["keep"]
        audio.save()
    return album, files, release


def test_either_vorbis_spelling_alone_needs_no_tagging(tmp_path):
    album, files, release = _vorbis_album(tmp_path)
    before = [path.stat().st_mtime_ns for path in files]
    assert tagger.plan_album(album, release, artwork=False).changes == {}
    tagger.tag_album(album, release)
    assert [path.stat().st_mtime_ns for path in files] == before


def test_undo_restores_vorbis_totals_even_when_only_the_spelling_changed(tmp_path):
    from mutagen.flac import FLAC

    from harmonist import tag_history

    album, files, release = _vorbis_album(tmp_path)
    audio = FLAC(files[1])
    audio["TRACKTOTAL"] = ["7", "10"]
    audio["DISCTOTAL"] = ["02"]
    audio.save()
    original = [dict(FLAC(path).tags) for path in files]

    # Change an unrelated tag. Both logical counts were already right.
    release["title"] = "New title"
    tagger.tag_album(album, release)
    tagged = [dict(FLAC(path).tags) for path in files]
    for tags in tagged:
        assert tags["totaltracks"] == tags["tracktotal"] == ["2"]
        assert tags["totaldiscs"] == tags["disctotal"] == ["1"]
    assert tagger.plan_album(album, release, artwork=False).changes == {}
    assert [row.field for row in tag_history.summarise(_detail()[-2:])] == ["album"]
    assert tagger.revert_tags(album, _plan(last=2)).files == 2
    assert [dict(FLAC(path).tags) for path in files] == original
    assert tagger.revert_tags(album, _plan(last=2)).files == 2
    assert [dict(FLAC(path).tags) for path in files] == tagged


def test_undo_preserves_a_later_edit_to_just_one_vorbis_alias(tmp_path):
    from mutagen.flac import FLAC

    album, files, release = _vorbis_album(tmp_path)
    audio = FLAC(files[0])
    audio["TRACKTOTAL"] = ["9"]
    audio["DISCTOTAL"] = ["3"]
    audio.save()
    tagger.tag_and_artwork(
        album, release, artwork_included=False, assignment={files[0]: 0, files[1]: 1}
    )
    audio = FLAC(files[0])
    audio["TRACKTOTAL"] = ["42"]
    audio.save()
    outcome = tagger.revert_tags(album, _plan(last=1))
    assert "track_total" in outcome.stale
    restored = FLAC(files[0])
    assert restored["TRACKTOTAL"] == ["42"]
    assert restored["TOTALTRACKS"] == ["2"]
    assert restored["DISCTOTAL"] == ["3"]
    assert "TOTALDISCS" not in restored


def test_vorbis_history_keeps_logical_pairs_and_restores_inline_totals(tmp_path):
    from mutagen.flac import FLAC

    album, files, release = _vorbis_album(tmp_path)
    audio = FLAC(files[0])
    del audio["TRACKTOTAL"]
    audio["TrackNumber"] = ["01/12"]
    audio.save()
    tagger.tag_and_artwork(
        album, release, artwork_included=False, assignment={files[0]: 0, files[1]: 1}
    )
    # Older readers still see plain integer pairs. Extra detail is for Undo.
    assert _detail()[-1].changes["track_total"] == [12, 2]
    assert tagger.revert_tags(album, _plan(last=1)).files == 1
    restored = FLAC(files[0])
    assert restored["TRACKNUMBER"] == ["01/12"]
    assert "TOTALTRACKS" not in restored and "TRACKTOTAL" not in restored
    assert _detail()[-1].changes["track_total"] == [2, 12]


def test_undo_of_old_vorbis_history_only_reverts_the_key_it_owned(tmp_path):
    from mutagen.flac import FLAC

    from harmonist.tag_history import FileRevert

    album, files, _ = _vorbis_album(tmp_path)
    audio = FLAC(files[0])
    audio["TOTALTRACKS"] = ["3"]
    audio.save()
    # A pre-#1363 write added TOTALTRACKS without touching TRACKTOTAL.
    plan = [FileRevert(files[0].name, {"track_total": (None, 3)})]
    assert tagger.revert_tags(album, plan).files == 1
    restored = FLAC(files[0])
    assert "TOTALTRACKS" not in restored
    assert restored["TRACKTOTAL"] == ["2"]
    assert tagger.revert_tags(album, _plan(last=1)).files == 1
    assert FLAC(files[0])["TOTALTRACKS"] == ["3"]
