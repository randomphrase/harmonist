"""Tests for the disk-vs-MusicBrainz comparison model (#106).

Values throughout are real ones from a Bandcamp library, because the cases that
matter are the ones a synthetic "foo" vs "bar" never produces: separator
punctuation in an artist credit, a date MusicBrainz knows more precisely, a
featured credit MB keeps out of the title.
"""

from __future__ import annotations

import shutil
from dataclasses import replace
from pathlib import Path

from harmonist import formats
from harmonist.compare import (
    MAX_EARNED_COLUMNS,
    PANEL_FIELDS,
    Agreement,
    AlbumComparison,
    ComparedTrack,
    Consensus,
    Kind,
    MBTrack,
    Medium,
    TrackColumn,
    TracklistComparison,
    TrackState,
    advisory,
    album_fields,
    compare_field,
    consensus,
    diff_runs,
    disk_tracklist,
    headline,
    tracklist,
)
from harmonist.formats.owned import ALBUM_FIELDS, LABELS, Owned
from harmonist.formats.types import TagSet, TrackTags
from harmonist.transforms import TaggingChoices


def _text(runs) -> str:
    return "".join(r.text for r in runs)


def _changed(runs) -> list[str]:
    return [r.text for r in runs if r.changed]


# ---------- consensus across tracks ----------


def test_unanimous_tracks_give_the_album_its_value():
    c = consensus([(f"{i:02d}.flac", "Obreel") for i in range(1, 9)])
    assert c.value == "Obreel"
    assert c.is_unanimous and c.agreeing == 8 and c.total == 8
    assert c.outliers == ()


def test_a_majority_wins_and_names_the_outliers():
    """A field on six of eight tracks IS what the album says — with two tracks
    to point at, not an absent value."""
    tracks: list[tuple[str, str | None]] = [
        (f"{i:02d}.flac", "Galán | Spieth | Guentner") for i in range(1, 7)
    ]
    tracks += [("07 Fernwald.mp3", "Benoît Pioulard"), ("08 Halde.mp3", None)]
    c = consensus(tracks)
    assert c.value == "Galán | Spieth | Guentner"
    assert (c.agreeing, c.total) == (6, 8)
    assert not c.is_unanimous
    assert c.outliers == (("07 Fernwald.mp3", "Benoît Pioulard"), ("08 Halde.mp3", None))


def test_a_tie_is_broken_by_track_order():
    """A 4/4 split has no most-common value, so track 1 decides — a rule that
    fits in one sentence. The count beside it already tells the user this isn't
    the album's settled answer."""
    tracks = [(f"{i}.flac", "B") for i in range(4)] + [(f"{i}.flac", "A") for i in range(4, 8)]
    c = consensus(tracks)
    assert c.value == "B"  # track 1's value, not the alphabetically first
    assert (c.agreeing, c.total, c.distinct) == (4, 8, 2)
    assert not c.is_unanimous


def test_a_tie_skips_tracks_with_no_value_at_all():
    """Track 1 means the first track that actually has a value — an untagged
    opening track shouldn't decide the album has no artist."""
    tracks: list[tuple[str, str | None]] = [("01.flac", None), ("02.flac", "B"), ("03.flac", "A")]
    assert consensus(tracks).value == "B"


def test_no_tracks_and_no_values_are_distinguishable_from_a_tie_by_total():
    assert consensus([]) == Consensus(value=None, agreeing=0, total=0)
    empty = consensus([("01.flac", None), ("02.flac", None)])
    assert empty.value is None and empty.total == 2


# ---------- in-value emphasis ----------


def test_a_date_marks_only_the_added_precision():
    a_runs, b_runs = diff_runs("2019", "2019-03-15")
    assert _text(a_runs) == "2019" and _text(b_runs) == "2019-03-15"
    assert _changed(a_runs) == []
    assert _changed(b_runs) == ["-03-15"]


def test_separator_punctuation_is_marked_in_place():
    """The case that motivates in-value emphasis at all: two values that look
    identical at a glance and differ only in how the artists are joined."""
    a_runs, b_runs = diff_runs("Galán | Spieth | Guentner", "Galán, Spieth & Guentner")
    assert _text(a_runs) == "Galán | Spieth | Guentner"
    assert _text(b_runs) == "Galán, Spieth & Guentner"
    assert _changed(a_runs) and _changed(b_runs)
    # Only the joins, never the names.
    assert all("Spieth" not in r and "Guentner" not in r for r in _changed(a_runs))


def test_one_contiguous_change_is_marked_however_big_it_is():
    """Size alone is the wrong test for confetti — fragmentation is. A whole
    featured-artist suffix is 80% of the value and perfectly readable marked."""
    a_runs, b_runs = diff_runs("Halde (feat. Ana Quiroga)", "Halde")
    assert _changed(a_runs) == [" (feat. Ana Quiroga)"]
    assert _changed(b_runs) == []


def test_wholly_different_values_get_no_emphasis():
    """Past a third of the characters the runs stop being a signal and start
    looking like confetti — both values render plain instead."""
    assert diff_runs("Kaskade", "Rainbow Connection") == ((), ())


def test_identical_values_produce_no_runs():
    assert diff_runs("Fernwald", "Fernwald") == ((), ())


def test_runs_reconstruct_the_originals_exactly():
    """Emphasis must never alter what's displayed — a lost or duplicated
    character would misreport the user's tags."""
    for a, b in [
        ("Obreel pt. II", "Obreel, Pt. II"),
        ("2019", "2019-03-15"),
        ("Halde (feat. Ana Quiroga)", "Halde"),
    ]:
        a_runs, b_runs = diff_runs(a, b)
        if a_runs or b_runs:
            assert _text(a_runs) == a
            assert _text(b_runs) == b


# ---------- field comparison ----------


def test_matching_field_is_not_a_finding():
    f = compare_field("Album", disk=consensus([("1.flac", "Obreel")]), mb="Obreel")
    assert f.agreement is Agreement.MATCHES
    assert not f.differs
    assert f.disk_runs == () and f.mb_runs == ()


def test_absent_on_disk_reads_as_only_mb_not_as_a_conflict():
    """Label and catalogue number aren't disagreements — there's nothing of
    yours to disagree with. The row carries the MB value alone."""
    f = compare_field("Label", disk=consensus([("1.flac", None)]), mb="Dial Records")
    assert f.agreement is Agreement.ONLY_MB
    assert f.disk is None and f.mb == "Dial Records"
    assert f.differs


def test_a_field_musicbrainz_has_no_opinion_on_is_not_a_difference():
    """The comment carries the Bandcamp URL. MB has no counterpart, so
    comparing would invent a finding."""
    # `comparable=False` as `album_fields` marks it — the comment names no
    # TagSet attribute, so MusicBrainz has no counterpart for it. Since #340 that
    # flag is what separates this from a barcode MusicBrainz merely lacks, so a
    # bare `compare_field` here would no longer be the object production builds.
    f = replace(
        compare_field(
            "Comment",
            disk=consensus([("1.flac", "https://pioulard.bandcamp.com/album/obreel")]),
            mb=None,
        ),
        comparable=False,
    )
    assert f.agreement is Agreement.ONLY_DISK
    assert not f.differs


def test_differing_field_carries_runs_for_a_small_change():
    f = compare_field(
        "Date",
        kind=Kind.SCALAR,
        disk=consensus([("1.flac", "2019")]),
        mb="2019-03-15",
    )
    assert f.agreement is Agreement.DIFFERS
    assert f.differs
    assert _changed(f.mb_runs) == ["-03-15"]


def test_an_unreadable_file_is_neither_matching_nor_absent():
    """#112: reporting a file Harmonist couldn't open as untagged is how a
    failing disk gets an album re-tagged."""
    f = compare_field("Artist", disk=None, mb="Galán, Spieth & Guentner", unreadable=True)
    assert f.agreement is Agreement.UNREADABLE
    assert f.differs  # the user has to be told, not quietly shown an absence


def test_evenly_split_tracks_still_produce_a_comparison():
    """Uneven tagging must not suppress the row — the comparison is made against
    track 1's value, and the consensus counts travel alongside so the UI can say
    how shaky it is."""
    tracks = [(f"{i}.flac", "A") for i in range(2)] + [(f"{i}.flac", "B") for i in range(2, 4)]
    f = compare_field("Artist", disk=consensus(tracks), mb="A")
    assert f.agreement is Agreement.MATCHES  # track 1 says "A", and so does MB
    assert f.disk == "A"
    assert f.consensus is not None
    assert (f.consensus.agreeing, f.consensus.total) == (2, 4)
    assert not f.consensus.is_unanimous  # ...but only half the album agrees


def test_an_untagged_field_is_absent_not_inconsistent():
    """The tracks all agree — they agree there's nothing there. Reporting that
    as "the tracks disagree" would call every field of an untagged album
    inconsistent."""
    f = compare_field(
        "Label",
        disk=consensus([("1.flac", None), ("2.flac", None), ("3.flac", None)]),
        mb="Dial Records",
    )
    assert f.agreement is Agreement.ONLY_MB


def test_a_majority_value_is_still_compared_against_musicbrainz():
    """Uneven tagging doesn't stop the comparison — it annotates it."""
    tracks = [(f"{i}.flac", "Obreel") for i in range(6)] + [("7.flac", "obreel")]
    f = compare_field("Album", disk=consensus(tracks), mb="Obreel")
    assert f.agreement is Agreement.MATCHES
    assert f.consensus is not None
    assert (f.consensus.agreeing, f.consensus.total) == (6, 7)
    assert not f.consensus.is_unanimous  # the UI has something to flag


# ---------- the album headline ----------


def _tagset(**overrides: object) -> TagSet:
    """A minimal MusicBrainz-side TagSet — the required fields, plus whatever
    the caller is actually asserting about."""
    base: dict[str, object] = {
        "mb_album_id": "rel-1",
        "album": "Obreel",
        "album_artist": "A",
        "title": "T",
        "artist": "A",
        "track_num": 1,
        "track_total": 1,
    }
    return TagSet(**{**base, **overrides})  # type: ignore[arg-type]


def test_a_tag_musicbrainz_lacks_is_reported_as_a_pending_removal():
    """#340. A re-tag clears an owned field MusicBrainz has no value for, and the
    panel used to say nothing at all about it — while the update flag counted it.
    The page reported "1 of 18 tags differ" on an album flagged for two others.

    Two rules over one set of facts: `owned.diff` sees `'X' -> None` as a change
    because it is one, and `differs` excluded ONLY_DISK wholesale. The exclusion
    was written for a field MusicBrainz has no counterpart for — it is now scoped
    to exactly that.
    """
    row = compare_field("Barcode", disk=consensus([("1.flac", "602547690074")]), mb=None)

    assert row.agreement is Agreement.ONLY_DISK
    assert row.differs, "a re-tag would delete it, and the reader is never told"


def test_a_tag_musicbrainz_never_had_a_counterpart_for_stays_quiet():
    """The case the ONLY_DISK exclusion was written for, and it must keep working.

    The recovered Bandcamp URL lives in `comment`, which MusicBrainz has no
    counterpart for at all — `album_fields` marks it `comparable=False`. Nothing
    is pending there: a re-tag preserves it, so calling it a finding would put
    every adopted album permanently in the Inbox over a URL Harmonist put there.
    """
    row = replace(
        compare_field("Comment", disk=consensus([("1.flac", "https://x")]), mb=None),
        comparable=False,
    )

    assert row.agreement is Agreement.ONLY_DISK
    assert not row.differs


def test_summary_counts_only_real_findings():
    fields = (
        compare_field("Album", disk=consensus([("1.flac", "Obreel")]), mb="Obreel"),
        compare_field("Artist", disk=consensus([("1.flac", "A | B")]), mb="A, B"),
        compare_field("Label", disk=consensus([("1.flac", None)]), mb="Dial Records"),
        # No MusicBrainz counterpart at all — marked as `album_fields` marks it.
        replace(
            compare_field("Comment", disk=consensus([("1.flac", "https://x")]), mb=None),
            comparable=False,
        ),
    )
    album = AlbumComparison(fields=fields)
    # Artist and Label; NOT the matching album title, NOT the comment.
    assert len(album.differing) == 2
    # Three in the denominator, not four: MusicBrainz was never asked about the
    # comment, so counting it in a sentence about matching MusicBrainz claims a
    # check that didn't happen (#164).
    assert album.summary == "2 of 3 album tags differ"


def test_the_album_panel_is_exactly_the_album_tags_harmonist_writes(tmp_path):
    """End to end, through `album_fields`.

    Every row is a tag a re-tag writes, so every row is compared and the count
    above it is the number of rows (#224). Genre used to be a row too, shown and
    never compared: Harmonist doesn't write it (#12), so all it could ever report
    was the user's own files disagreeing about something nothing here changes.
    """
    tags = TrackTags(album="Obreel", album_artist="A", comment="https://x.bandcamp.com")
    mb = _tagset(album="Obreel", album_artist="A")

    fields = album_fields([("1.flac", tags)], mb)

    assert all(f.comparable for f in fields), [f.label for f in fields if not f.comparable]
    # Stated against `owned` rather than as literals: the gap between a
    # hand-written count here and the real field set is what let this panel
    # omit twenty-one fields (#295), and a test asserting "18" would have to be
    # edited by the same person who forgot to add the field.
    #
    # The exception is spelled out rather than imported, so a SECOND row dropped
    # from the panel has to be argued for here. `mb_album_id` is the release the
    # comparison is fetched by, and the header already shows and links it, so the
    # row matched on every album but a merge (#298).
    from harmonist.formats.owned import ALBUM_FIELDS, LABELS, Owned

    compared = [f for f in ALBUM_FIELDS if f is not Owned.MB_ALBUM_ID]
    assert [f.label for f in fields] == [f.label for f in AlbumComparison(fields=fields).comparable]
    assert {f.label for f in fields} == {LABELS[f] for f in compared}


def test_unreadable_files_cannot_push_the_count_past_the_total():
    """The arithmetic that used to be possible: every field goes UNREADABLE,
    including the two that were never comparable, so a naive count could reach
    "9 of 7 differ" (#164)."""
    fields = album_fields([("1.flac", TrackTags(unreadable=True))], _tagset(album="Obreel"))
    album = AlbumComparison(fields=fields)

    from harmonist.formats.owned import ALBUM_FIELDS, Owned

    # Less the one row the panel doesn't carry — see the note in
    # `test_summary_excludes_fields_musicbrainz_has_no_opinion_on` (#298).
    total = len([f for f in ALBUM_FIELDS if f is not Owned.MB_ALBUM_ID])
    n = len([f for f in album.comparable if f.differs])
    assert n <= len(album.comparable)
    assert album.summary == f"{total} of {total} album tags differ"


# ---------- what the consensus pill says (#164) ----------


def test_pill_names_a_missing_tag_as_missing():
    """Absence and disagreement need different words because they need
    different fixes: a missing tag is filled in, a differing one reconciled."""
    c = consensus([("1.flac", "Ambient"), ("2.flac", "Ambient"), ("3.flac", None)])
    assert c.missing_count == 1
    assert c.odd_summary == "missing on 1 track"


def test_pill_names_a_differing_tag_as_differing():
    c = consensus([("1.flac", "Ambient"), ("2.flac", "Ambient"), ("3.flac", "Drone")])
    assert c.missing_count == 0
    assert c.odd_summary == "1 track differs"


def test_pill_agrees_with_itself_in_number():
    """The verb has to agree with the count, not just the noun — "1 track
    differ" is what a helper that only pluralises the noun produces."""
    two_differ = consensus([("1.flac", "A"), ("2.flac", "A"), ("3.flac", "B"), ("4.flac", "C")])
    assert two_differ.odd_summary == "2 tracks differ"

    two_missing = consensus([("1.flac", "A"), ("2.flac", "A"), ("3.flac", None), ("4.flac", None)])
    assert two_missing.odd_summary == "missing on 2 tracks"


def test_pill_says_so_when_the_outliers_are_a_mix():
    """One absent and one different is neither of the simple cases, and calling
    it either would be wrong about half of it."""
    c = consensus([("1.flac", "A"), ("2.flac", "A"), ("3.flac", "B"), ("4.flac", None)])
    assert c.odd_summary == "2 tracks differ or are missing"

    one_each = consensus([("1.flac", "A"), ("2.flac", "A"), ("3.flac", None)])
    assert one_each.odd_summary == "missing on 1 track"


# ---------- end to end: real files against a real release ----------


def _release() -> dict:
    """A MusicBrainz release with the fields the album panel shows."""
    return {
        "id": "rel-obreel",
        "title": "Obreel",
        "date": "2019-03-15",
        "barcode": "4053804203319",
        "artist-credit": [{"artist": {"id": "a1", "name": "Galán, Spieth & Guentner"}}],
        "release-group": {"id": "rg-1", "primary-type": "Album"},
        "label-info-list": [{"label": {"name": "Dial Records"}, "catalog-number": "DIAL 042"}],
        "medium-list": [
            {
                "position": "1",
                "format": "Digital Media",
                "track-list": [
                    {"id": "t1", "title": "Kaskade", "recording": {"id": "r1", "title": "Kaskade"}}
                ],
            }
        ],
    }


def test_a_tagged_album_compares_clean_against_the_release_it_was_tagged_from(tmp_path):
    """The end-to-end guarantee, and the one most worth having: tag an album
    FROM a release, compare it BACK against that release, and nothing should
    differ. Any mismatch between what the tagger writes and what the reader
    reads shows up here as a difference the user would be told to fix — against
    tags Harmonist itself just wrote."""
    from harmonist.tagger import tag_album, tagsets_for

    d = tmp_path / "Artist" / "Obreel"
    d.mkdir(parents=True)
    shutil.copy(Path(__file__).parent / "fixtures" / "sine.m4a", d / "01 Kaskade.m4a")

    release = _release()
    assert tag_album(d, release) == 1

    tracks = [(f.name, formats.read_tags(f)) for f in sorted(d.glob("*.m4a"))]
    fields = album_fields(tracks, tagsets_for(release, TaggingChoices())[0])

    differing = [f.label for f in fields if f.differs]
    assert differing == [], f"tagging then comparing reported a difference: {differing}"

    by_label = {f.label: f for f in fields}
    assert by_label["Label"].disk == "Dial Records"  # …and it really did read them
    assert by_label["Cat. no."].disk == "DIAL 042"
    assert by_label["Date"].agreement is Agreement.MATCHES


def test_an_untagged_album_shows_musicbrainz_values_as_additions(tmp_path):
    """Nothing on disk to disagree with, so every MB field is ONLY_MB — the
    'lone purple line' case, not a conflict."""
    from harmonist.tagger import tagsets_for

    d = tmp_path / "Artist" / "Untagged"
    d.mkdir(parents=True)
    shutil.copy(Path(__file__).parent / "fixtures" / "sine.m4a", d / "01 Track.m4a")

    tracks = [(f.name, formats.read_tags(f)) for f in sorted(d.glob("*.m4a"))]
    by_label = {
        f.label: f for f in album_fields(tracks, tagsets_for(_release(), TaggingChoices())[0])
    }

    assert by_label["Label"].agreement is Agreement.ONLY_MB
    assert by_label["Label"].mb == "Dial Records"
    assert by_label["Label"].disk is None


def test_an_unreadable_track_does_not_report_its_tags_as_missing(tmp_path):
    """#112 reaching the comparison: a file Harmonist couldn't open must not
    vote 'absent' and drag every field to ONLY_MB, which would tell the user
    their tags are gone when the truth is Harmonist couldn't look."""
    from harmonist.tagger import tagsets_for

    d = tmp_path / "Artist" / "Broken"
    d.mkdir(parents=True)
    shutil.copy(Path(__file__).parent / "fixtures" / "sine.m4a", d / "01 Track.m4a")
    (d / "01 Track.m4a").write_bytes(b"not audio at all")

    tracks = [(f.name, formats.read_tags(f)) for f in sorted(d.glob("*.m4a"))]
    fields = album_fields(tracks, tagsets_for(_release(), TaggingChoices())[0])

    assert all(f.agreement is Agreement.UNREADABLE for f in fields)
    assert not any(f.agreement is Agreement.ONLY_MB for f in fields)


def test_summary_when_everything_matches():
    fields = (compare_field("Album", disk=consensus([("1.flac", "Obreel")]), mb="Obreel"),)
    assert AlbumComparison(fields=fields).summary == "All 1 album tags match"
    assert AlbumComparison().summary == "No album tags to compare"


# ---------- the tracklist (#135) ----------


#: What the album's release says its media hold, on both sides of the fixture —
#: named rather than written twice, because a file and a release disagreeing
#: about the track total is a difference the tracklist now reports (#309), and
#: two literals drifting apart would make every fixture album report one.
_TRACK_TOTAL = 4


def _mb_track(
    num: int, title: str, *, artist="Kavinsky", length=180_000, disc=1, total=_TRACK_TOTAL, **tags
) -> MBTrack:
    """One MusicBrainz track as the comparison sees it — what tagging would
    write, plus the length, which is not a tag.

    `**tags` sets any other TagSet field, so a test can name the one thing
    MusicBrainz says that the file does not.
    """
    return MBTrack(
        tags=TagSet(
            mb_album_id="rel-1",
            album="OutRun",
            album_artist="Kavinsky",
            title=title,
            artist=artist,
            track_num=num,
            track_total=total,
            disc_num=disc,
            **tags,
        ),
        length_ms=length,
    )


def _file(num: int | None, title: str, *, artist="Kavinsky", length=180_000, disc=1, **owned):
    """One file on disk, named after its number the way a tagger would.

    Carries the `owned` snapshot a real `read_tags` takes off the handle, not
    just the four named attributes. Without it every per-track tag MusicBrainz
    has and the fixture doesn't reads as a difference — and since #309 the
    tracklist's COLUMNS are derived from exactly those differences, so a thin
    fixture doesn't merely under-test, it changes the shape of the table under
    every assertion about it. (A fixture narrower than the code is how
    KNOWN_GAPS asserted for months that Harmonist doesn't write `DISCSUBTITLE`
    while the tagger was writing it.)

    Defaults to a file `_mb_track` agrees with completely, so a test makes ONE
    thing differ and names it in the call: `_file(6, "…", artist_sort="…")`.
    """
    name = f"{num:02d} {title}.flac" if num is not None else f"{title}.flac"
    snapshot = {
        "title": title,
        "artist": artist,
        "album": "OutRun",
        "album_artist": "Kavinsky",
        "track_num": num,
        "track_total": _TRACK_TOTAL,
        "disc_num": disc,
    }
    snapshot.update(owned)
    return name, TrackTags(
        title=title,
        artist=artist,
        track_num=num,
        disc_num=disc,
        duration_ms=length,
        owned=snapshot,
    )


def _labels(track: ComparedTrack) -> list[str]:
    return [f.label for f in track.fields]


def test_every_row_carries_the_columns_in_order():
    """The template renders one <td> per field, positionally, under headings it
    takes from `columns` — so a row whose fields disagree with them in order or
    in LENGTH puts every value after the divergence under the wrong heading.

    Asserted over every row of an album that has one of each state, because the
    rows are built by four different branches and only the present one is
    exercised by an album where nothing is wrong.
    """
    short = tracklist(
        [_file(1, "Nightcall"), ("dead.flac", TrackTags(unreadable=True))],
        [_mb_track(1, "Nightcall"), _mb_track(2, "Odd Look"), _mb_track(3, "Rampage")],
    )
    over = tracklist(
        [_file(1, "Nightcall"), _file(2, "Testarossa Autodrive")],
        [_mb_track(1, "Nightcall")],
    )
    assert {t.state for t in short.tracks} == {
        TrackState.PRESENT,
        TrackState.UNREADABLE,
        TrackState.MISSING,
    }
    assert TrackState.EXTRA in {t.state for t in over.tracks}

    for tl in (short, over):
        headings = [c.label for c in tl.columns]
        assert headings[0] == "#" and headings[-1] == "Length"
        assert all(_labels(t) == headings for t in tl.tracks)


def test_a_faithfully_tagged_album_shows_no_differences():
    tl = tracklist(
        [_file(1, "Nightcall"), _file(2, "Odd Look")],
        [_mb_track(1, "Nightcall"), _mb_track(2, "Odd Look")],
    )
    assert [t.state for t in tl.tracks] == [TrackState.PRESENT] * 2
    assert tl.differing == ()
    assert tl.summary == "All 2 tracks match"


def test_a_differing_title_is_the_only_thing_flagged():
    """The row reports the title and nothing else — the register is 'here is
    what differs', not 'this track is wrong'."""
    tl = tracklist([_file(1, "Odd Look")], [_mb_track(1, "Odd Look (feat. Kaas)")])
    (row,) = tl.tracks
    assert row.state is TrackState.PRESENT
    assert row.differs and row.shows_mb
    flagged = {f.label: f for f in row.fields if f.differs}
    assert list(flagged) == ["Title"]
    assert flagged["Title"].mb == "Odd Look (feat. Kaas)"
    assert tl.summary == "1 of 1 tracks differs"


# ---------- pairing files to MusicBrainz tracks ----------


def test_a_missing_track_does_not_shift_every_row_after_it():
    """The reason pairing is by number rather than position. With files 1, 2 and
    4 against a four-track release, positional pairing would compare file 4
    against track 3 and report the last two tracks as differing — two false
    findings from one absent file."""
    tl = tracklist(
        [_file(1, "Nightcall"), _file(2, "Odd Look"), _file(4, "Blizzard")],
        [
            _mb_track(1, "Nightcall"),
            _mb_track(2, "Odd Look"),
            _mb_track(3, "Protovision"),
            _mb_track(4, "Blizzard"),
        ],
    )
    assert [t.state for t in tl.tracks] == [
        TrackState.PRESENT,
        TrackState.PRESENT,
        TrackState.MISSING,
        TrackState.PRESENT,
    ]
    # Exactly one finding: the track that genuinely isn't there.
    assert len(tl.differing) == 1
    assert tl.summary == "1 of 4 tracks differs · 1 not in your files"


def test_a_missing_track_shows_what_musicbrainz_says_is_absent():
    tl = tracklist([_file(1, "Nightcall")], [_mb_track(1, "Nightcall"), _mb_track(2, "Odd Look")])
    missing = tl.tracks[1]
    assert missing.state is TrackState.MISSING
    assert missing.file_name is None
    assert missing.shows_mb  # ...so the row can say WHICH track is gone
    assert {f.label: f.mb for f in missing.fields}["Title"] == "Odd Look"
    assert all(f.disk is None for f in missing.fields)


def test_files_with_no_track_numbers_fall_back_to_file_order():
    """An album that was never numbered behaves exactly as positional pairing
    always did — the heuristic degrades, it doesn't refuse."""
    tl = tracklist(
        [_file(None, "Nightcall"), _file(None, "Odd Look")],
        [_mb_track(1, "Nightcall"), _mb_track(2, "Odd Look")],
    )
    assert [t.state for t in tl.tracks] == [TrackState.PRESENT] * 2
    # The number itself is a real difference: MB has one, the file doesn't.
    numbers = [f for t in tl.tracks for f in t.fields if f.label == "#"]
    assert all(f.agreement is Agreement.ONLY_MB for f in numbers)


def test_duplicate_track_numbers_are_not_trusted():
    """Two files both claiming track 1 is an ambiguity, not an assignment. Both
    fall back to file order rather than one of them winning the slot."""
    tl = tracklist(
        [_file(1, "Nightcall"), ("02 Odd Look.flac", TrackTags(title="Odd Look", track_num=1))],
        [_mb_track(1, "Nightcall"), _mb_track(2, "Odd Look")],
    )
    assert [t.file_name for t in tl.tracks] == ["01 Nightcall.flac", "02 Odd Look.flac"]
    assert [t.state for t in tl.tracks] == [TrackState.PRESENT] * 2


def test_track_four_of_disc_two_is_not_track_four_of_disc_one():
    """The disc is part of the key. Without it both discs' track 4 collide and
    the comparison pairs the wrong halves of the album against each other."""
    mb = [
        _mb_track(1, "Nightcall", disc=1),
        _mb_track(1, "Protovision", disc=2),
    ]
    tl = tracklist(
        [_file(1, "Protovision", disc=2), _file(1, "Nightcall", disc=1)],
        mb,
    )
    assert [t.file_name for t in tl.tracks] == ["01 Nightcall.flac", "01 Protovision.flac"]
    assert tl.differing == ()
    # ...and a multi-disc release numbers its rows "disc-track", because "1"
    # alone doesn't identify a track on it.
    assert [f.disk for f in tl.tracks[1].fields if f.label == "#"] == ["2-1"]


def test_an_extra_file_is_stated_not_warned_about():
    """A bonus track MusicBrainz doesn't carry. It gets a row of its own with no
    MusicBrainz line to draw against it."""
    tl = tracklist([_file(1, "Nightcall"), _file(2, "Untitled Bonus")], [_mb_track(1, "Nightcall")])
    extra = tl.tracks[1]
    assert extra.state is TrackState.EXTRA
    assert extra.differs  # the user should see it
    assert not extra.shows_mb  # ...but there is nothing to show it against
    assert tl.summary == "1 of 2 tracks differs · 1 not in MusicBrainz"


# ---------- lengths ----------


def test_a_length_within_tolerance_is_not_a_difference():
    """Same constant the matcher uses. A page that flagged a 2-second gap would
    contradict the verdict Harmonist already acted on for this very release."""
    tl = tracklist(
        [_file(1, "Nightcall", length=182_000)], [_mb_track(1, "Nightcall", length=180_000)]
    )
    (length,) = [f for f in tl.tracks[0].fields if f.label == "Length"]
    assert length.agreement is Agreement.MATCHES
    assert length.disk == "3:02"  # the file's own length, which is the audio you have
    assert not tl.differing


def test_a_length_beyond_tolerance_is():
    tl = tracklist(
        [_file(1, "Nightcall", length=240_000)], [_mb_track(1, "Nightcall", length=180_000)]
    )
    (length,) = [f for f in tl.tracks[0].fields if f.label == "Length"]
    assert length.agreement is Agreement.DIFFERS
    assert (length.disk, length.mb) == ("4:00", "3:00")


def test_a_length_musicbrainz_does_not_know_is_not_a_difference_either():
    """MB carries no length for plenty of digital releases. Absent on their side
    is ONLY_DISK — nothing of theirs to disagree with — not a finding."""
    tl = tracklist([_file(1, "Nightcall")], [_mb_track(1, "Nightcall", length=None)])
    (length,) = [f for f in tl.tracks[0].fields if f.label == "Length"]
    assert length.agreement is Agreement.ONLY_DISK
    assert not tl.differing


def _skewed(n: int = 9, *, skew_from: int = 2) -> TracklistComparison:
    """The #550 album: every track but the first longer than MusicBrainz says.

    Nine tracks, eight of them 12 seconds over — the consistent one-sided skew of
    a release entered from a different master, which is what makes every one of
    them unfixable. Deliberately more than one row: the bug is that eight rows
    of unclearable findings dominate the page, and a one-row fixture would let a
    fix that only handles the singular case pass.
    """
    files = [
        _file(i, f"Track {i}", length=180_000 + (0 if i < skew_from else 12_000), track_total=n)
        for i in range(1, n + 1)
    ]
    return tracklist(
        files, [_mb_track(i, f"Track {i}", length=180_000, total=n) for i in range(1, n + 1)]
    )


def test_a_track_whose_only_difference_is_its_length_is_not_a_finding():
    """#550. A length is not a tag: nothing Harmonist writes can change one, so a
    row that differs in nothing else has no action behind it.

    Counting them was what put the album's page behind an orange hexagon reading
    "8 of 9 tracks differ" over an **Apply updates** button whose re-tag moves
    not one of those numbers — the only finding on this page that no action on
    it can ever clear.
    """
    tl = _skewed()
    row = tl.tracks[1]

    assert not row.differs
    assert not row.shows_mb  # no purple line, and so no hexagon
    assert not tl.differing
    assert tl.clean
    assert tl.summary == "All 9 tracks match"


def test_the_length_is_still_shown_against_musicbrainz_though():
    """Quieting the finding must not delete the evidence. A consistent skew says
    "a different master than MusicBrainz describes", and that is worth reading —
    it is simply not worth a hexagon."""
    (length,) = [f for f in _skewed().tracks[1].fields if f.label == "Length"]

    assert length.agreement is Agreement.DIFFERS
    assert (length.disk, length.mb) == ("3:12", "3:00")
    assert length.advisory


def test_musicbrainz_lengths_earn_a_column_of_their_own():
    """A COLUMN, not a second value squeezed into the Length cell.

    Two figures in one cell push the file's own left by however wide
    MusicBrainz's is, so a table of them has its lengths stepping in and out and
    nothing lines up — which is what a column exists to fix. Both are `numeric`,
    which is what right-aligns them against each other now that Length is no
    longer the last column and can't be found by position.
    """
    tl = _skewed()

    assert [c.label for c in tl.columns][-2:] == ["Length", "MusicBrainz"]
    assert all(c.numeric for c in tl.columns[-2:])
    assert tl.columns[-1].advisory and not tl.columns[-2].advisory
    # Every row carries a cell for it, including the one whose length agrees —
    # a row short of a cell slides its values under the wrong headings.
    assert all([f.label for f in t.fields] == [c.label for c in tl.columns] for t in tl.tracks)
    mb_cells = [t.fields[-1].disk for t in tl.tracks]
    assert mb_cells == [None] + ["3:00"] * 8  # blank where the two agree
    # Never a finding and never on the MusicBrainz line: the column IS
    # MusicBrainz's, and repeating it there would state one disagreement twice.
    assert not any(t.fields[-1].differs or t.fields[-1].advisory for t in tl.tracks)


def test_no_column_when_every_length_agrees():
    """Earned, like the tag columns. An album MusicBrainz has right — or has no
    lengths for at all — gets no second column of blanks."""
    agreeing = tracklist([_file(1, "Nightcall")], [_mb_track(1, "Nightcall")])
    unknown = tracklist([_file(1, "Nightcall")], [_mb_track(1, "Nightcall", length=None)])

    assert [c.label for c in agreeing.columns][-1] == "Length"
    assert [c.label for c in unknown.columns][-1] == "Length"


def test_the_page_says_once_why_a_length_cannot_be_re_tagged():
    """Neutral rows alone would leave the reader with the same unexplained
    numbers #550 was filed about. The note names the count and the two real
    remedies, under the table rather than per row."""
    note = _skewed().length_note

    assert note is not None
    assert note.startswith("8 tracks are a different length")
    assert "isn't a tag" in note
    assert _skewed(skew_from=9).length_note.startswith("One track is a different length")
    assert tracklist([_file(1, "Nightcall")], [_mb_track(1, "Nightcall")]).length_note is None


def test_a_row_that_differs_for_another_reason_still_does():
    """The exclusion is scoped to the LENGTH, not to the row carrying one. A
    track whose title MusicBrainz spells differently is a finding whether or not
    its length also drifts — and a fix that excused the whole row would hide a
    re-taggable change behind an unfixable one."""
    tl = tracklist(
        [_file(1, "Nightcall", length=240_000)],
        [_mb_track(1, "Night Call", length=180_000, total=_TRACK_TOTAL)],
    )
    (row,) = [t for t in tl.tracks if t.state is TrackState.PRESENT]

    assert row.differs and row.shows_mb
    assert [f.label for f in row.fields if f.differs] == ["Title"]
    # The length rides along on that row, and it is still advisory there: the
    # MusicBrainz line states pending changes, and a length is never one.
    (length,) = [f for f in row.fields if f.label == "Length"]
    assert length.advisory


# ---------- unreadable files (#112, #126) ----------


def test_an_unreadable_file_is_not_a_missing_one():
    """Three distinct answers, three distinct remedies: the file is there and
    won't open. Reporting it as untagged is #112; reporting it as absent would
    send the user looking for a track they already have."""
    tl = tracklist(
        [("01 Nightcall.flac", TrackTags(unreadable=True))],
        [_mb_track(1, "Nightcall")],
    )
    (row,) = tl.tracks
    assert row.state is TrackState.UNREADABLE
    assert row.file_name == "01 Nightcall.flac"  # "which one?" is the next question
    assert all(f.agreement is Agreement.UNREADABLE for f in row.fields)
    assert all(f.disk is None for f in row.fields)
    assert row.shows_mb  # MB still says what the track should be
    assert tl.summary == "1 of 1 tracks differs · 1 unreadable"


def test_an_unreadable_file_takes_the_slot_left_free_by_the_numbered_ones():
    """It carries no tags at all, so it can't be placed by number — but the
    numbered files around it place themselves, and the gap they leave is where
    it belongs."""
    tl = tracklist(
        [
            _file(1, "Nightcall"),
            ("02 Odd Look.flac", TrackTags(unreadable=True)),
            _file(3, "Protovision"),
        ],
        [_mb_track(1, "Nightcall"), _mb_track(2, "Odd Look"), _mb_track(3, "Protovision")],
    )
    assert [t.state for t in tl.tracks] == [
        TrackState.PRESENT,
        TrackState.UNREADABLE,
        TrackState.PRESENT,
    ]
    assert tl.tracks[1].file_name == "02 Odd Look.flac"


def test_an_album_with_no_release_to_compare_against_says_so():
    assert tracklist([], []).summary == "No tracks to compare"


# ---------- the disk-only view: MusicBrainz has deleted the release (#228) ----------


def test_a_disk_only_tracklist_shows_the_tracks_without_calling_them_extra():
    """The tracks never depended on MusicBrainz, so they still render — but
    nothing here is a finding: MusicBrainz was never asked. `tracklist(t, [])`
    reaches a similar shape by calling every row EXTRA ("not in MusicBrainz"),
    which is a claim about the track rather than about the release."""
    tl = disk_tracklist([_file(1, "Nightcall"), _file(2, "Odd Look")])

    assert [t.state for t in tl.tracks] == [TrackState.PRESENT, TrackState.PRESENT]
    assert [t.fields[1].disk for t in tl.tracks] == ["Nightcall", "Odd Look"]
    assert not any(t.shows_mb for t in tl.tracks), "no MusicBrainz line to draw"


def test_a_disk_only_view_says_it_compared_nothing():
    """The note is the one place the absence is stated. Left to the defaults it
    would have read "All 7 tags match · All 2 tracks match" for a release
    MusicBrainz has deleted — every field lands in ONLY_DISK, which is
    deliberately not a finding (#228).

    Said ONCE for the whole note since #328, by `headline` rather than by each
    half: the two clauses share one line now, and "no comparison" twice in it
    would be the same non-answer given twice.
    """
    fields = album_fields([_file(1, "Nightcall")], None)
    tracks = disk_tracklist([_file(1, "Nightcall"), _file(2, "Odd Look")])

    assert headline(AlbumComparison(fields=fields, mb_available=False), tracks) == (
        "No comparison — showing your own tags and 2 tracks"
    )
    assert headline(
        AlbumComparison(fields=fields, mb_available=False),
        disk_tracklist([_file(1, "Nightcall")]),
    ).endswith("and 1 track")


# ---------- is the note advisory, or is it a finding? (#352) ----------


def _matching_album() -> AlbumComparison:
    """An album whose every comparable tag matches, with a Comment MusicBrainz
    has no opinion on — the shape a clean adopted album really has."""
    return AlbumComparison(
        fields=(
            compare_field("Album", disk=consensus([("1.flac", "Obreel")]), mb="Obreel"),
            compare_field("Artist", disk=consensus([("1.flac", "A")]), mb="A"),
            replace(
                compare_field("Comment", disk=consensus([("1.flac", "https://x")]), mb=None),
                comparable=False,
            ),
        )
    )


def _matching_tracks():
    return tracklist([_file(1, "Nightcall")], [_mb_track(1, "Nightcall")], [Medium(1, None, "CD")])


def test_a_note_with_nothing_to_act_on_is_advisory():
    """The tint follows this, and the legend follows `headline` — so this has to
    agree with the sentence it will be drawn behind."""
    album, tracks = _matching_album(), _matching_tracks()

    assert headline(album, tracks) == "All 2 album tags match · The track matches"
    assert advisory(album, tracks)


def test_a_tag_that_differs_makes_the_note_a_finding():
    album = AlbumComparison(
        fields=(compare_field("Album", disk=consensus([("1.flac", "Obreel")]), mb="Obreel II"),)
    )

    assert not advisory(album, _matching_tracks())


def test_a_track_that_differs_makes_the_note_a_finding():
    tracks = tracklist([_file(1, "Nightcall")], [_mb_track(1, "Odd Look")], [Medium(1, None, "CD")])

    assert not advisory(_matching_album(), tracks)


def test_a_missing_track_makes_the_note_a_finding():
    """A track MusicBrainz lists and the files don't have is a clause of the
    headline in its own right, so it must be one here too — the tags all match
    and no compared track differs, which is exactly how it could be missed."""
    tracks = tracklist(
        [_file(1, "Nightcall")],
        [_mb_track(1, "Nightcall", total=2), _mb_track(2, "Odd Look", total=2)],
        [Medium(1, None, "CD")],
    )

    assert not advisory(_matching_album(), tracks)


def test_a_disc_absent_from_disk_makes_the_note_a_finding():
    """An absent disc's tracks are excluded from every count (#216), so the
    tracks that ARE there all match and the tags all match — the album reads
    entirely clean unless the absence is asked about directly."""
    # `media` and `track_total` off the release, so disc 1 has nothing to say —
    # else its heading differs and the assertion below passes for that instead.
    tracks = tracklist(
        [_file(1, "Nightcall", disc=1, track_total=1, media="CD")],
        [
            _mb_track(1, "Nightcall", disc=1, total=1),
            _mb_track(1, "Rampage", disc=2, total=1),
        ],
        [Medium(1, None, "CD"), Medium(2, None, "DVD")],
    )

    assert tracks.summary == "The track matches · Disc 2 not in your files"
    assert not advisory(_matching_album(), tracks)


def test_a_disc_that_differs_makes_the_note_a_finding():
    """The roll-up (#320) can put a difference on a disc heading while every
    track matches — the case that already needed its own headline clause."""
    tracks = _two_discs(
        media=[Medium(1, None, "CD"), Medium(2, "Live Angle", "CD")],
        mb={2: {"disc_subtitle": "Live Angle"}},
    )

    assert "Disc 2 differs" in tracks.summary
    assert not advisory(_matching_album(), tracks)


def test_a_change_stated_under_the_tracklist_makes_the_note_a_finding():
    """#373. `collapsed` was a clause `summary` and `clean` were never told about.

    MusicBrainz holds an ISRC no file carries, and holds the same one on every
    track — so there is no column to earn, and the band under the tracklist
    states it as the pending change it is (#360). Every track still matches on
    everything the table shows, so `clean` said the tracklist was clean and the
    headline printed "The track matches" directly above a band saying a re-tag
    would change it.

    Worse where the tags match as well: both halves clean makes the note
    advisory, and an advisory note draws NO update section — no significance
    chip and no Re-tag button — on an album the Library is flagging as having an
    update available.
    """
    tracks = tracklist(
        [_file(1, "Nightcall")],
        [_mb_track(1, "Nightcall", isrcs=["FRZ109800001"])],
        [Medium(1, None, "CD")],
    )

    assert next(c for c in tracks.collapsed if c.label == "ISRC").differs
    assert tracks.summary == "ISRC differs on every track"
    assert not tracks.clean
    assert not advisory(_matching_album(), tracks)


def test_the_tracks_clause_names_every_tag_the_band_states_a_change_in():
    """Named rather than counted, for the reason `identifier_summary` is (#112):
    the reader has to know which band row to go and look at, and "2 tags differ
    on every track" over a band of eight rows does not tell them.

    The "All N tracks match" clause goes when one of these is present. It is not
    a second finding beside the count — it is a change to every track of the
    album, and printing both would be the headline arguing with itself.
    """
    tracks = tracklist(
        [_file(1, "Nightcall"), _file(2, "Odd Look")],
        [
            _mb_track(1, "Nightcall", isrcs=["FRZ109800001"], artist_sort="Kavinsky, Mr"),
            _mb_track(2, "Odd Look", isrcs=["FRZ109800001"], artist_sort="Kavinsky, Mr"),
        ],
        [Medium(1, None, "CD")],
    )

    assert tracks.summary == "Artist sort and ISRC differ on every track"


def test_a_band_row_that_agrees_leaves_the_tracks_clause_alone():
    """The other side of it, and the one that would break loudly: nearly every
    album has a band, and almost none of it is a change. A row stating a value
    both sides agree on is what #112 put the band there for."""
    tracks = _matching_tracks()

    assert [c.label for c in tracks.collapsed] and not any(c.differs for c in tracks.collapsed)
    assert tracks.summary == "The track matches"
    assert tracks.clean and advisory(_matching_album(), tracks)


def test_a_disk_only_view_is_not_advisory():
    """A note reading "No comparison" is not one saying nothing is wrong —
    MusicBrainz was not reached, so every field lands in ONLY_DISK and nothing
    was checked at all (#228)."""
    album = replace(_matching_album(), mb_available=False)

    assert not advisory(album, _matching_tracks())


def test_an_album_with_no_comparable_tags_is_not_advisory():
    """A note reading "No tags to compare" fails for the same reason: an empty
    check is not a pass."""
    album = AlbumComparison(
        fields=(
            replace(
                compare_field("Comment", disk=consensus([("1.flac", "https://x")]), mb=None),
                comparable=False,
            ),
        )
    )

    assert album.summary == "No album tags to compare"
    assert not advisory(album, _matching_tracks())


def test_a_disk_only_tracklist_keeps_the_unreadable_state():
    """A file that won't open is still a file that won't open — that answer
    doesn't come from MusicBrainz, so losing it here would report a dead file as
    a track shown normally."""
    tl = disk_tracklist([("01 Nightcall.flac", TrackTags(unreadable=True))])
    (row,) = tl.tracks
    assert row.state is TrackState.UNREADABLE
    assert row.file_name == "01 Nightcall.flac"


def test_a_disk_only_tracklist_groups_by_the_files_own_discs():
    tl = disk_tracklist([_file(1, "Nightcall", disc=1), _file(1, "Protovision", disc=2)])
    assert [g.medium.position for g in tl.discs] == [1, 2]


# ---------- the album title a transform would write (#283, #547) ----------


def _album_row(disk_album: str, **track_overrides):
    tags = TrackTags(album=disk_album, **track_overrides)
    return {f.label: f for f in album_fields([("1.flac", tags)], _tagset(album="Obreel"))}


def test_a_missing_secondary_release_type_is_reported_as_a_difference():
    """The half of #331 that made it invisible rather than merely incomplete.

    Before the fix the release type was a scalar on both sides, so a file
    carrying "album" compared equal to a release whose type is "album; live" —
    the page said the tags matched, and the re-tag that followed wrote the
    truncation back. The finding and the loss cancelled each other out.

    Asserted through `album_fields`, because the panel is where the user would
    have seen it: a difference this table declines to report is one nothing else
    on the page can raise.
    """
    row = {
        f.label: f
        for f in album_fields(
            [("1.flac", TrackTags(album="Obreel", owned={"mb_album_type": ["album"]}))],
            _tagset(album="Obreel", mb_album_type=["album", "live"]),
        )
    }["Release type"]

    assert row.agreement is Agreement.DIFFERS
    assert (row.disk, row.mb) == ("album", "album; live")


def test_an_album_title_that_is_not_the_one_tagging_would_write_is_a_difference():
    """#547 reversed #283's answer here, and this is the reversal.

    The panel's question is not "do my files match MusicBrainz" but "do my files
    match what Harmonist would WRITE from this release" — `tagsets_for` says so.
    Under `album_disambiguation` a plain title does not, and a re-tag will
    rewrite it, so the row says so.

    #283 accepted the disambiguated spelling here instead, which silenced the
    row AND — because `advisory` is built from these rows — took the page's
    **Apply updates** button with it, leaving a change the user wanted with no
    control that offered it. The tolerance lives at the flag now, where it
    stops the album becoming an update to take without hiding it.
    """
    row = _album_row("Obreel (expanded edition)")["Album"]

    assert row.agreement is Agreement.DIFFERS
    # The row reports what is really on disk. Normalising the displayed value to
    # MusicBrainz's spelling would make the panel claim the files say something
    # they don't, which is the one thing this table exists to be trusted about.
    assert row.disk == "Obreel (expanded edition)"


def test_a_field_outside_the_old_nine_is_compared(tmp_path):
    """The bug #295 is about, in the shape it was found in.

    *Selected Ambient Works, Volume II* was listed under Update available while
    its page reported every field matching: MusicBrainz had an `original_date`
    the files did not carry, and `original_date` was not one of the nine fields
    this panel compared. The panel was not being terse — its "N of M fields
    differ" line was measuring a denominator that had nothing to do with what a
    re-tag would write.

    Goes through `formats.read_tags` rather than a hand-built `TrackTags`,
    because the fix depends on the `owned` snapshot being taken off the handle
    that read the file: a fixture that filled `owned` by hand would pass with
    the backends still not populating it.
    """
    d = tmp_path / "Artist" / "Album"
    d.mkdir(parents=True)
    dst = d / "01 Track.m4a"
    shutil.copy(Path(__file__).parent / "fixtures" / "sine.m4a", dst)
    formats.write_tags(dst, _tagset(album="Obreel", original_date="2019-03-15"), None)

    tags = formats.read_tags(dst)

    # MusicBrainz has an original date the files DO carry — so the row must read
    # MATCHES. Asserting a difference instead would prove nothing: an absent disk
    # side is what a broken snapshot produces too, and the test would pass with
    # the backends not populating `owned` at all.
    matching = album_fields(
        [("01 Track.m4a", tags)], _tagset(album="Obreel", original_date="2019-03-15")
    )
    by_label = {f.label: f for f in matching}
    assert by_label["Original date"].agreement is Agreement.MATCHES
    assert by_label["Original date"].disk == "2019-03-15"

    # And when it genuinely differs, the row says so — the Aphex case.
    differing = album_fields(
        [("01 Track.m4a", tags)], _tagset(album="Obreel", original_date="1994-03-07")
    )
    row = {f.label: f for f in differing}["Original date"]
    assert row.agreement is Agreement.DIFFERS
    assert (row.disk, row.mb) == ("2019-03-15", "1994-03-07")


def test_panel_fields_names_exactly_the_album_tags_the_panel_accounts_for():
    """The album half of the page's account of every tag (#297, #863).

    As a whole set, not a sample: `PANEL_FIELDS` is derived, so a field added to
    `Owned` lands OUTSIDE it by default and is the tracklist's to place. That is
    the right default, and it should still be a decision someone made rather than
    one that happened to them.

    `mb_album_id` is the one member named by hand rather than derived, because
    the panel states it as prose rather than as a row (#361) — so what is left
    over here is every per-track tag and nothing else.
    """
    assert {f.value for f in Owned} - PANEL_FIELDS == {
        # Every per-track tag. These are the tracklist's to place, and where it
        # places them depends on the album — see the columns tests below.
        "title",
        "artist",
        "artist_sort",
        "artists",
        "track_num",
        "track_total",
        "disc_num",
        "disc_subtitle",
        "media",
        "mb_track_id",
        "mb_release_track_id",
        "mb_artist_ids",
        "isrcs",
        "works",
        "mb_work_ids",
        "composers",
        "composer_sort",
        "mb_composer_ids",
        "lyricists",
        "writers",
    }


# ---------- which columns a tracklist earns (#309) ----------


def _headings(tl) -> list[str]:
    return [c.label for c in tl.columns]


def test_a_column_every_track_agrees_on_is_named_below_instead_of_shown():
    """The change #309 exists for, from the quiet end.

    A single-artist album's `Artist` column is its album artist printed once per
    row: it says nothing, and it was costing a quarter of a table whose width is
    the whole problem. It is dropped — but NAMED, because a column that simply
    vanished is indistinguishable from a tag Harmonist never looked at (#112).
    """
    tl = tracklist(
        [_file(1, "Nightcall"), _file(2, "Odd Look")],
        [_mb_track(1, "Nightcall"), _mb_track(2, "Odd Look")],
    )

    assert _headings(tl) == ["#", "Title", "Length"]
    collapsed = {c.label: c.value for c in tl.collapsed}
    assert collapsed["Artist"] == "Kavinsky"
    # Its one value is still on the page, and so is the fact that it was checked.
    assert "Artist" in {c.label for c in tl.collapsed}


def test_a_field_differing_on_one_track_earns_a_column_there():
    """#309's own example: one field, one track, and the box could only ever say
    "1 of 7 tracks" — correct, and not enough to act on."""
    # The shape of the real one: a sort name the pre-#183 tagger wrote without
    # its join phrase, on the one track with two credited artists.
    tl = tracklist(
        [
            _file(1, "Nightcall", artist_sort="Kavinsky"),
            _file(2, "Odd Look", artist_sort="KavinskySebastian"),
        ],
        [
            _mb_track(1, "Nightcall", artist_sort="Kavinsky"),
            _mb_track(2, "Odd Look", artist_sort="Kavinsky & Sebastian"),
        ],
    )

    assert _headings(tl) == ["#", "Title", "Artist sort", "Length"]
    assert [c.label for c in tl.collapsed] and "Artist sort" not in {c.label for c in tl.collapsed}
    # And it is on the row it belongs to, which is the entire point.
    sort_cells = [next(f for f in t.fields if f.label == "Artist sort") for t in tl.tracks]
    assert [f.differs for f in sort_cells] == [False, True]
    assert (sort_cells[1].disk, sort_cells[1].mb) == ("KavinskySebastian", "Kavinsky & Sebastian")


def test_tracks_disagreeing_with_each_other_earn_a_column_without_musicbrainz():
    """Rule 2, which is what an album tagged unevenly over decades trips — and it
    fires with no MusicBrainz difference at all, which rule 1 alone cannot see."""
    tl = tracklist(
        [_file(1, "Nightcall", artist="Kavinsky"), _file(2, "Odd Look", artist="Kavinsky ")],
        [_mb_track(1, "Nightcall"), _mb_track(2, "Odd Look", artist="Kavinsky ")],
    )
    assert "Artist" in _headings(tl)


def test_a_featured_credit_earns_the_artist_column_back():
    """Rule 3. Every track matches MusicBrainz and the tracks all differ from
    each other only on the one that carries a guest — but track 6 is credited to
    two artists where the album is credited to one, and that IS the finding."""
    guest = "Kavinsky feat. Lovefoxxx"
    tl = tracklist(
        [_file(1, "Nightcall"), _file(2, "Odd Look", artist=guest)],
        [_mb_track(1, "Nightcall"), _mb_track(2, "Odd Look", artist=guest)],
    )

    assert "Artist" in _headings(tl)
    assert not any(t.differs for t in tl.tracks)  # nothing here differs from MB


def test_a_change_that_reads_the_same_on_every_track_goes_to_the_band():
    """Rule 1's second half, isolated to the one field it turns on.

    ISRC has no album-level counterpart and the files carry none of it, so rules
    2 and 3 are both silent and only rule 1 can decide. When MusicBrainz has one
    ISRC for the whole album, every track reads the same way, a single line is
    the entire fact, and a column would spend one of three slots printing a
    position nobody asked for. When MusicBrainz has a different one per track,
    "which track" has an answer and the column is the only thing that gives it.

    Where that single line is drawn is what #360 changed. It used to be the
    re-tag box, in the album's Tags section — a per-track fact stated away from
    the tracks and labelled "all tracks", directly above a band whose caption is
    "The same on every track". The band carries it now, and `shown_fields` names
    it so the box cannot state it a second time.
    """

    def album(*isrcs: str):
        return tracklist(
            [_file(1, "Nightcall"), _file(2, "Odd Look")],
            [
                _mb_track(1, "Nightcall", isrcs=[isrcs[0]]),
                _mb_track(2, "Odd Look", isrcs=[isrcs[1]]),
            ],
        )

    uniform = album("FRZ109800001", "FRZ109800001")
    assert "ISRC" not in _headings(uniform), "no column — 'which track' has no answer"
    isrc = next(c for c in uniform.collapsed if c.label == "ISRC")
    assert isrc.differs, "the band states it as the change it is, not as agreement"
    assert isrc.mb == "FRZ109800001"
    assert "isrcs" in uniform.shown_fields, "accounted for, by the band"

    assert "ISRC" in _headings(album("FRZ109800001", "FRZ109800002"))


def test_a_tag_musicbrainz_holds_on_only_some_tracks_earns_a_column():
    """#374. The other half of rule 1's question, from the side nobody asked.

    MusicBrainz has one ISRC on the release and it is on track 2; no file carries
    one. Rule 1 used to count only the tracks whose MusicBrainz value was set, so
    the twenty-three tracks MusicBrainz says nothing about dropped out, one pair
    was left, and "which track" was ruled to have no answer — when it has a
    perfectly good one. The field fell to a band captioned "The same on every
    track", which is exactly what it is not.
    """
    tl = tracklist(
        [_file(1, "Nightcall"), _file(2, "Odd Look")],
        [_mb_track(1, "Nightcall"), _mb_track(2, "Odd Look", isrcs=["FRZ109800002"])],
    )

    assert "ISRC" in _headings(tl), "the column that answers 'which track'"
    assert "ISRC" not in {c.label for c in tl.collapsed}
    cells = [next(f for f in t.fields if f.label == "ISRC") for t in tl.tracks]
    assert [f.differs for f in cells] == [False, True]
    assert cells[1].mb == "FRZ109800002"
    # An identifier column starts hidden (#319), so the row that differs only
    # there opens the control itself rather than showing the reader nothing.
    assert tl.reveal_identifiers


def test_a_field_musicbrainz_reads_two_ways_is_never_stated_as_one_band_line():
    """#374's second half: what `_collapsed` said about the album above.

    MusicBrainz's side of a band row was taken from the FIRST track on the
    strength of a uniformity flag that only ever looked at the disk. Track 1 had
    no ISRC, so the row read `mb=None` with `differs=True` — which the band draws
    as a removal, the exact opposite of the addition MusicBrainz was offering.

    Stated over the collapsed set as a whole rather than over ISRC alone: any
    field that reaches the band must read one way on BOTH sides, because a single
    line is all the band can say.
    """
    tl = tracklist(
        [_file(1, "Nightcall"), _file(2, "Odd Look")],
        [_mb_track(1, "Nightcall"), _mb_track(2, "Odd Look", isrcs=["FRZ109800002"])],
    )
    assert not any(c.differs and c.mb is None and c.value is None for c in tl.collapsed)


def test_identifier_columns_are_off_the_cap_and_named_by_their_control():
    """#319. An MBID and an ISRC are correct to keep and correct to link, and not
    what anyone opens this page to look at — so they start hidden, and a hidden
    column has no business spending one of the three slots the readable tags are
    competing for.

    They are still COLUMNS, and `shown_fields` still claims them: the control
    that reveals them is named and states what is behind it, which is the same
    standing the collapsed set has. A hidden column and a column nobody checked
    must not read the same (#112).
    """
    tl = tracklist(
        [_file(1, "Nightcall"), _file(2, "Odd Look")],
        [
            _mb_track(
                i,
                t,
                artist_sort=f"Kavinsky {i}",
                isrcs=[f"FRZ10980000{i}"],
                mb_track_id=f"rec-{i}",
                mb_release_track_id=f"trk-{i}",
            )
            for i, t in enumerate(["Nightcall", "Odd Look"], 1)
        ],
    )

    assert [c.label for c in tl.identifier_columns] == ["ISRC", "Recording", "Release track"]
    # Three identifiers AND the readable one, on a cap of three: the identifiers
    # did not crowd out `Artist sort`, which is the whole point.
    assert "Artist sort" in _headings(tl)
    assert tl.shown_fields >= {"isrcs", "mb_track_id", "mb_release_track_id"}
    assert tl.identifier_summary == "ISRC, Recording and Release track differ here."


def test_included_pregap_is_content_of_track_one_without_masking_other_differences():
    files = [
        _file(1, "Nightcall", length=240_000, mb_release_track_id="first"),
        _file(2, "Odd Look", mb_release_track_id="second"),
    ]
    mb = [
        _mb_track(0, "Prelude", length=60_000, mb_release_track_id="gap"),
        _mb_track(1, "Nightcall", mb_release_track_id="first"),
        _mb_track(2, "Odd Look", mb_release_track_id="second"),
    ]
    accepted = tracklist(files, mb, included_pregaps={"gap": "first"})
    assert len(accepted.tracks) == 2
    assert accepted.tracks[0].pregap_note == "Includes pregap: Prelude"
    assert accepted.tracks[0].pregap_length == "1:00"
    assert accepted.summary == "All 2 tracks match"
    assert accepted.length_note is None
    assert not any(c.advisory for c in accepted.columns)
    assert accepted.identifier_summary == ""
    assert not any(t.shows_mb for t in accepted.tracks)

    # Accepting the layout does not accept changed titles, IDs or another
    # track's length. Its advisory column must leave track one's cell blank.
    changed = [
        mb[0],
        replace(mb[1], tags=replace(mb[1].tags, title="Nightcall (new title)")),
        replace(mb[2], tags=replace(mb[2].tags, mb_track_id="new-recording"), length_ms=190_000),
    ]
    review = tracklist(files, changed, included_pregaps={"gap": "first"})
    assert review.tracks[0].shows_mb
    assert review.tracks[1].differs  # its added recording, told in its own cell (#1103)
    assert review.identifier_summary == "Recording differs here."
    assert review.length_note.startswith("One track is a different length")
    assert review.tracks[0].fields[-1].disk is None
    assert review.tracks[1].fields[-1].disk == "3:10"

    absent = tracklist(files, mb)
    assert absent.tracks[0].state is TrackState.MISSING
    assert "not in your files" in absent.summary
    assert absent.length_note.startswith("One track is a different length")


def test_a_row_whose_only_difference_is_hidden_hides_its_musicbrainz_line_too():
    """`shows_mb` exists to stop a row being given "an empty purple row carrying
    only a hexagon — a difference marked against nothing". Hiding the identifier
    CELLS while leaving the line recreated exactly that, one #319 later: three
    tracks, each with a lone hexagon under it and nothing beside it.

    A display state, not a finding — the line is still worth drawing, and is
    drawn the moment the identifiers are revealed.
    """
    hidden = tracklist(
        [_file(1, "Nightcall", mb_track_id="old-1"), _file(2, "Odd Look", mb_track_id="old-2")],
        [
            _mb_track(i, t, mb_track_id=f"rec-{i}")
            for i, t in enumerate(["Nightcall", "Odd Look"], 1)
        ],
    )
    assert all(t.shows_mb for t in hidden.tracks), "there IS a line, once you ask"
    assert all(t.mb_only_identifiers for t in hidden.tracks)

    # A readable difference on the same row and the line stays: it has something
    # to show without the identifiers being revealed.
    mixed = tracklist(
        [_file(1, "Nightcall", mb_track_id="old-1"), _file(2, "Odd Look", mb_track_id="old-2")],
        [
            _mb_track(1, "Nightcall", mb_track_id="rec-1"),
            _mb_track(2, "Odd Look (radio edit)", mb_track_id="rec-2"),
        ],
    )
    assert [t.mb_only_identifiers for t in mixed.tracks] == [True, False]


def test_an_added_or_removed_tag_is_told_on_its_row_and_a_change_under_it():
    """#1103. A change has two readings, and the MusicBrainz line under the row
    is where the second lines up under the first. An addition or a removal has
    one. Drawn on that line, a track's added work sat a row below its title
    while its added composer, in the Credits cell, sat on the title's row; and
    a removal, which the line has no value for, was drawn nowhere. Told whole in
    its own cell, as a credit is, each reads alike wherever it is."""
    tl = tracklist(
        [
            _file(1, "Nightcall", works=["Nightcall"]),
            _file(2, "Odd Look"),
            _file(3, "Roadgame", works=["Roadgame"]),
        ],
        [
            _mb_track(1, "Nightcall (edit)", works=["Nightcall"]),
            _mb_track(2, "Odd Look", works=["Odd Look"]),
            _mb_track(3, "Roadgame"),
        ],
    )
    nightcall, odd_look, roadgame = tl.tracks
    changed, added, removed = (
        {c.label: f for c, f in tl.cells(t) if f is not None} for t in tl.tracks
    )

    assert changed["Title"].agreement is Agreement.DIFFERS
    assert not nightcall.whole_in_cell(changed["Title"])
    assert added["Work"].agreement is Agreement.ONLY_MB
    assert odd_look.whole_in_cell(added["Work"])
    assert removed["Work"].agreement is Agreement.ONLY_DISK
    assert roadgame.whole_in_cell(removed["Work"])
    assert [t.shows_mb for t in tl.tracks] == [True, False, False]


def test_the_musicbrainz_line_draws_what_its_row_does_not_already_show():
    """The table asks `on_mb_line` both which cells the line fills and which
    cells of the row span down beside it, so it must answer for every value
    the line draws, findings or not: a missing track's length is none, and is
    drawn. A length the row already states (#550) and an added work (#1103)
    are not, and a changed title is."""
    tl = tracklist(
        [_file(1, "Nightcall", length=200_000), _file(2, "Odd Look")],
        [
            _mb_track(1, "Nightcall (edit)", works=["Nightcall"]),
            _mb_track(2, "Odd Look"),
            _mb_track(3, "Roadgame"),
        ],
    )
    present, _, missing = ({c.label: f for c, f in tl.cells(t) if f is not None} for t in tl.tracks)
    first, _, gone = tl.tracks
    title, work, length = (present[k] for k in ("Title", "Work", "Length"))

    assert length.advisory
    assert first.on_mb_line(title)
    assert not first.on_mb_line(work) and not first.on_mb_line(length)
    assert gone.on_mb_line(missing["Length"]) and not missing["Length"].differs
    assert gone.on_mb_line(missing["Title"])


def test_a_line_left_holding_only_hidden_changes_hides_with_them():
    """#319, #1103. An added work told in its own cell is in view, so it does
    not keep the MusicBrainz line up: the line's only change is the hidden ISRC,
    and a line of nothing but hidden cells is the empty purple row `shows_mb`
    exists to prevent. The work accounts for the row's difference, so the
    identifiers stay hidden."""
    tl = tracklist(
        [_file(1, "Nightcall", isrcs=["GBAAA0000001"]), _file(2, "Odd Look", works=["Odd Look"])],
        [
            _mb_track(1, "Nightcall", isrcs=["GBAAA0000002"], works=["Nightcall"]),
            _mb_track(2, "Odd Look", works=["Odd Look"]),
        ],
    )
    first = tl.tracks[0]

    assert first.shows_mb and first.mb_only_identifiers
    assert not tl.reveal_identifiers


def test_identifiers_start_shown_when_an_added_one_is_all_a_row_differs_by():
    """#339, #1103. An added recording id is told in its own cell, so there is
    no MusicBrainz line to hide, but the cell hides with its column: hidden,
    every difference on the row is out of sight while the summary counts it."""
    tl = tracklist(
        [_file(1, "Nightcall"), _file(2, "Odd Look")],
        [
            _mb_track(i, t, mb_track_id=f"rec-{i}")
            for i, t in enumerate(["Nightcall", "Odd Look"], 1)
        ],
    )

    assert not any(t.shows_mb for t in tl.tracks)
    assert tl.reveal_identifiers


def test_the_table_stops_at_the_cap_and_the_rest_goes_under_its_own_track():
    """The second limit on rule 1, for the album where its first limit does not
    bite: an inconsistently tagged one, where the readable per-track tags part
    company track by track and would all arrive at once.

    A SINGLE-disc release, which since #320 is the shape that can reach the cap:
    a multi-disc one rolls the medium-derived three into its disc headings, and
    they stop competing. With one disc there is no heading to roll them into, so
    they are ordinary candidates again — and an album whose two halves were
    tagged from different rips has them disagreeing with each other, which is
    rule 2 and enough to earn.

    What overflows is deliberately NOT collapsed: the collapsed set claims the
    field is the same on every track, which of a field that earned a column
    would be false. Since #863 it is stated under each track, where it used to
    go to a box in another section that listed it by track number. Since #951
    that is every track that has it, matching or not, as a track's credits are
    listed.
    """
    tl = tracklist(
        [
            _file(
                n,
                t,
                artist=a,
                artist_sort=f"{a},",
                artists=[a],
                media=m,
                disc_subtitle=f"Side {a}",
            )
            for n, t, a, m in ((1, "Nightcall", "A", "CD"), (2, "Rampage", "B", "DVD"))
        ],
        [
            # `artists` differs from MusicBrainz where `artist` does not, so the
            # `Artist` column cannot absorb it (#319) and it stays in the
            # competition — it is the third earner, and the cap bites after it.
            #
            # MusicBrainz's medium is a CD throughout, so the first track's media
            # agrees and only the second one's changes.
            _mb_track(n, t, artist=a, artist_sort=f"{a},", artists=["Kavinsky"], media="CD")
            for n, t, a in ((1, "Nightcall", "A"), (2, "Rampage", "B"))
        ],
    )

    earned = [h for h in _headings(tl) if h not in ("#", "Title", "Length")]
    assert earned == ["Artist", "Artist sort", "Artists"]  # priority order
    assert len(earned) == MAX_EARNED_COLUMNS
    # `disc_subtitle` and `media` earned and overflowed, and each is on the row
    # it belongs to, in column order: the first track's media agrees, and is
    # listed all the same.
    assert not {c.label for c in tl.collapsed} & {"Disc subtitle", "Media"}
    assert [[(f.label, f.disk, f.mb) for f in t.overflow] for t in tl.tracks] == [
        [("Disc subtitle", "Side A", None), ("Media", "CD", "CD")],
        [("Disc subtitle", "Side B", None), ("Media", "DVD", "CD")],
    ]
    assert [f.differs for f in tl.tracks[0].overflow] == [True, False]
    # With them, every tag Harmonist writes has a place on the page: the box that
    # caught whatever had none went in #863, so this is what stands in for it.
    assert {o.value for o in Owned} <= PANEL_FIELDS | tl.shown_fields


def _over_the_cap(view=tracklist):
    """Four tags whose tracks disagree, every one agreeing with MusicBrainz:
    Artist, Artist sort and Disc subtitle take the three columns, and Media,
    CD on one track and Vinyl on the other, is over the cap."""
    specs = ((1, "Nightcall", "A", "CD"), (2, "Rampage", "B", "Vinyl"))
    tags = [
        {"artist": a, "artist_sort": f"{a},", "disc_subtitle": f"Side {a}", "media": m}
        for _, _, a, m in specs
    ]
    files = [_file(n, t, **f) for (n, t, *_), f in zip(specs, tags)]
    if view is disk_tracklist:
        return disk_tracklist(files)
    return tracklist(files, [_mb_track(n, t, **f) for (n, t, *_), f in zip(specs, tags)])


def test_a_tag_over_the_cap_is_listed_on_every_track_that_has_it():
    """#951. A tag over the column cap was stated only on the tracks it changes
    on, so one whose tracks disagree and all agree with MusicBrainz was stated
    nowhere: no column, no line, and not the band, which takes only a tag that
    reads the same on every track. It is listed under every track that has it,
    as a track's credits are, and claims no change where there is none."""
    tl = _over_the_cap()

    assert tl.overflowed == {"media"}
    assert [[(f.label, f.disk, f.mb) for f in t.overflow] for t in tl.tracks] == [
        [("Media", "CD", "CD")],
        [("Media", "Vinyl", "Vinyl")],
    ]
    assert not any(t.differs for t in tl.tracks)


def test_the_disk_only_view_lists_a_tag_over_the_cap_as_the_files_have_it():
    """#951, for a release MusicBrainz deleted (#228): compared against nothing,
    so listed as the files carry it, and never a change."""
    tl = _over_the_cap(disk_tracklist)

    assert [[(f.label, f.disk, f.mb) for f in t.overflow] for t in tl.tracks] == [
        [("Media", "CD", None)],
        [("Media", "Vinyl", None)],
    ]
    assert not any(f.differs for t in tl.tracks for f in t.overflow)


def test_the_artist_column_accounts_for_artists_rather_than_repeating_it():
    """#319. `artists` is the same credit unjoined, and since #309 the `Artist`
    column renders the artists it names as links — so a column beside it saying
    "Ben Lukas Boysen; Sebastian Plano" is one fact twice.

    Absorbed, not collapsed and not boxed: it is not missing from the page, it is
    there and spelled better. The invariant survives — `shown_fields` claims it,
    so the box cannot list it too.
    """
    # The compilation shape: every track a different artist, so `artist` and
    # `artists` BOTH earn by rule 2, and both are correct on disk.
    tl = tracklist(
        [
            _file(1, "Nightcall", artist="Bing & Ruth", artists=["Bing & Ruth"]),
            _file(2, "Odd Look", artist="Nils Frahm", artists=["Nils Frahm"]),
        ],
        [
            _mb_track(1, "Nightcall", artist="Bing & Ruth", artists=["Bing & Ruth"]),
            _mb_track(2, "Odd Look", artist="Nils Frahm", artists=["Nils Frahm"]),
        ],
    )

    assert "Artist" in _headings(tl), "the tracks disagree, so it earns"
    assert "Artists" not in _headings(tl)
    assert "Artists" not in {c.label for c in tl.collapsed}
    assert {"artist", "artists"} <= tl.shown_fields, "accounted for, by the one column"


def test_artists_keeps_its_own_column_when_it_has_its_own_difference():
    """The guard on that. `Artist` can only stand in for `artists` while there is
    nothing of its own to report — a column cannot represent a change it is not
    showing, and swallowing one would be the "never none" half of #309's
    invariant broken quietly."""
    tl = tracklist(
        [_file(1, "Nightcall", artist="Bing & Ruth"), _file(2, "Odd Look", artist="Nils Frahm")],
        [
            _mb_track(1, "Nightcall", artist="Bing & Ruth", artists=["Bing", "Ruth"]),
            _mb_track(2, "Odd Look", artist="Nils Frahm", artists=["Nils Frahm"]),
        ],
    )

    assert "Artists" in _headings(tl)


def _credited(num: int, title: str, composers: list[str], lyricists: list[str]) -> MBTrack:
    """A MusicBrainz track performing one work, with its composers and lyricists
    credited on the work the way #680 reads them."""
    return _mb_track(
        num,
        title,
        works=[title],
        mb_work_ids=[f"work-{num}"],
        composers=composers,
        composer_sort=[", ".join(reversed(c.split(" "))) for c in composers],
        mb_composer_ids=[f"art-{c}" for c in composers],
        lyricists=lyricists,
    )


def _credits(tl) -> list[list[tuple[str, str | None, str | None]]]:
    """Each track's credit list, as (label, on disk, in MusicBrainz) lines."""
    return [[(f.label, f.disk, f.mb) for f in t.credits] for t in tl.tracks]


def test_a_credits_sort_names_and_ids_ride_on_its_names_line():
    """#863, and #948. Files tagged before #680 carry no credits, so every
    credit tag arrives at once, each differing track by track.

    Composer sort and Composer IDs are the same people as Composer, spelled for
    sorting and for MusicBrainz, and Work IDs is the same work as Work. Each
    changes exactly where its name changes, so the name's line or column states
    it: the names are links to the ids, and three places say what seven tags do.
    Work has a column, since a slot is free (#1035).
    """
    tl = tracklist(
        [_file(1, "Overture"), _file(2, "Aria"), _file(3, "Finale")],
        [
            _credited(1, "Overture", ["Ann Lee"], ["Bo Day"]),
            _credited(2, "Aria", ["Cy Fox", "Ann Lee"], ["Di Ray"]),
            _credited(3, "Finale", ["Ed Kay"], ["Fi Moe"]),
        ],
    )

    assert _headings(tl) == ["#", "Title", "Work", "Credits", "Length"], "one for the people"
    assert _credits(tl)[1] == [
        ("Composer", None, "Cy Fox; Ann Lee"),
        ("Lyricist", None, "Di Ray"),
    ]
    assert {
        "works",
        "mb_work_ids",
        "composers",
        "composer_sort",
        "mb_composer_ids",
        "lyricists",
    } <= tl.shown_fields
    assert not any(t.overflow for t in tl.tracks)


def test_a_credit_id_that_changes_on_its_own_gets_a_line_of_its_own():
    """The guard on that, as `artists` has one (#319). A composer MusicBrainz
    merged into another artist of the same name keeps its name and changes its
    id: the Composer line has no change on that track, so it cannot stand in
    for one, and Composer IDs is stated on a line of its own — on that track
    only. On the second the id is in step with the name, and on the third both
    change, so the Composer line draws the new name linked to the new id."""
    composers = (["Ann Lee"], ["Cy Fox"], ["Ed Kay"])
    tl = tracklist(
        [
            _file(n, t, composers=c, mb_composer_ids=[f"old-{n}"])
            for n, t, c in (
                (1, "Overture", composers[0]),
                (2, "Aria", composers[1]),
                (3, "Finale", composers[2]),
            )
        ],
        [
            _mb_track(1, "Overture", composers=composers[0], mb_composer_ids=["new-1"]),
            _mb_track(2, "Aria", composers=composers[1], mb_composer_ids=["old-2"]),
            _mb_track(3, "Finale", composers=["Di Ray"], mb_composer_ids=["new-3"]),
        ],
    )

    assert _credits(tl) == [
        [("Composer", "Ann Lee", "Ann Lee"), ("Composer IDs", "old-1", "new-1")],
        [("Composer", "Cy Fox", "Cy Fox")],
        [("Composer", "Ed Kay", "Di Ray")],
    ]
    assert not tl.identifier_columns


# ---------- each track's credits, in a column of their own (#948, #1101) ----------

_WORKS = ("Protection", "Karmacoma", "Three", "Weather Storm")


def _credit_album(credits: list[dict], files: list[dict] | None = None, *, extra=(), missing=()):
    """A track per work, each credited as `credits` says, with files that agree
    unless `files` says otherwise. `missing` adds MusicBrainz tracks nobody
    ripped; `extra` adds files MusicBrainz doesn't list."""
    titles = _WORKS[: len(credits)]
    on_disk = files or credits
    n = len(titles)
    return tracklist(
        [
            *(_file(i, t, works=[t], **f) for i, (t, f) in enumerate(zip(titles, on_disk), 1)),
            *(_file(90 + i, f"Bonus {i}", **f) for i, f in enumerate(extra)),
        ],
        [
            *(_mb_track(i, t, works=[t], **c) for i, (t, c) in enumerate(zip(titles, credits), 1)),
            *(_mb_track(n + i, f"Unripped {i}", **c) for i, c in enumerate(missing, 1)),
        ],
    )


def _credit_column(tl) -> TrackColumn | None:
    """The tracklist's Credits column, if it has one."""
    return next((c for c in tl.columns if c.credits), None)


def test_a_tracks_credits_are_listed_in_a_column_of_their_own():
    """#948, #1101. Mezzanine's remixes credit three works to their writers and
    one to its composers. As a column each, Composer and Writer took a slot
    that most rows left empty, and a track credited both ways split them across
    a column, the MusicBrainz line and the line under the track (#948).

    Listed under each track instead, the list spanned every column, so its
    names started at a point that lined up with nothing, and every track was
    two rows or more (#1101). So the list has one column, holding a line per
    tag the track has and none for a tag it doesn't, each labelled. It sits
    where the credit tags sort, after the work they are credited on, which has
    a column since a slot is free (#1035).

    The column takes no field of its own: a row's cells are its fields with
    the credits between them, which `cells` pairs with the headings."""
    tl = _credit_album(
        [
            {"writers": ["Robert Del Naja", "Grant Marshall"]},
            {"composers": ["Craig Armstrong"], "writers": ["Bob Locke"]},
        ]
    )

    assert _headings(tl) == ["#", "Title", "Work", "Credits", "Length"]
    column = _credit_column(tl)
    assert column is not None and column.labelled
    assert {"composers", "writers"} <= set(column.fields)
    for t in tl.tracks:
        cells = tl.cells(t)
        assert [c.label for c, _ in cells] == _headings(tl)
        assert [f for c, f in cells if not c.credits] == list(t.fields)
        assert [f for c, f in cells if c.credits] == [None]
    assert _credits(tl) == [
        [
            ("Writer", "Robert Del Naja; Grant Marshall", "Robert Del Naja; Grant Marshall"),
        ],
        [
            ("Composer", "Craig Armstrong", "Craig Armstrong"),
            ("Writer", "Bob Locke", "Bob Locke"),
        ],
    ]
    assert not any(t.differs for t in tl.tracks), "the files agree with MusicBrainz"


def test_a_credits_column_of_one_tag_is_headed_by_it():
    """#1101. An album whose tracks are each credited to their composers, and
    to nothing else, has one kind of credit, so the column is headed Composer
    and its names need no label: the column a Composer tag would have had. One
    track credited to its writer instead makes it Credits, each name labelled,
    rather than a Composer column that misnames that track's credit."""
    composed = _credit_album(
        [{"composers": ["Alexandre Scheffer"]}, {"composers": ["Hidetoshi Koizumi"]}]
    )
    written = _credit_album(
        [{"composers": ["Alexandre Scheffer"]}, {"writers": ["Hidetoshi Koizumi"]}]
    )

    assert _headings(composed) == ["#", "Title", "Work", "Composer", "Length"]
    assert not _credit_column(composed).labelled
    assert _headings(written) == ["#", "Title", "Work", "Credits", "Length"]
    assert _credit_column(written).labelled


def test_a_credit_the_same_on_every_track_is_stated_once_below_the_table():
    """A classical album credits one composer throughout. Listed beside every
    track, it would say "J.S. Bach" twenty times; it goes to the band under the
    table instead, as any tag that reads the same on every track does (#309),
    and the table has no Credits column with nothing in it."""
    bach = {"composers": ["Johann Sebastian Bach"]}
    tl = _credit_album([bach, bach])

    assert _credits(tl) == [[], []]
    assert "Composer" in {c.label for c in tl.collapsed}
    assert _credit_column(tl) is None


def test_a_credit_musicbrainz_lacks_is_listed_as_a_removal():
    """A credit the files carry and MusicBrainz doesn't is removed by a re-tag.
    In a column it was drawn as an unchanged value, because the MusicBrainz line
    under a row draws only what MusicBrainz has. Listed, it is a line of its own
    with nothing on MusicBrainz's side, which the page draws as a removal."""
    tl = _credit_album(
        [{"writers": ["Paul Hartnoll"]}, {"composers": ["Craig Armstrong"]}],
        files=[
            {"writers": ["Paul Hartnoll"], "composers": ["Paul Hartnoll/Phil Hartnoll"]},
            {"composers": ["Craig Armstrong"]},
        ],
    )

    composer = next(f for f in tl.tracks[0].credits if f.label == "Composer")
    assert (composer.disk, composer.mb) == ("Paul Hartnoll/Phil Hartnoll", None)
    assert composer.differs
    assert tl.tracks[0].differs
    assert not tl.tracks[1].differs


def test_credits_take_no_column_slot():
    """Three columns are earned at most (`MAX_EARNED_COLUMNS`), and credits used
    to spend them, pushing the track's other tags onto the line under it (#863).
    Their one column (#1101) competes for nothing; Work takes the slot the
    others leave (#1035)."""
    tl = _credit_album(
        [
            {"artist": "Massive Attack", "writers": ["Robert Del Naja"]},
            {"artist": "Mad Professor", "composers": ["Craig Armstrong"]},
        ]
    )

    assert _headings(tl) == ["#", "Title", "Artist", "Work", "Credits", "Length"]
    assert not tl.overflowed


def test_a_track_nobody_ripped_lists_no_credits():
    """A missing track's row says the whole of it: the track is not in your
    files. Listing MusicBrainz's credits under it would state, line by line,
    tags of a file that doesn't exist."""
    tl = _credit_album(
        [{"writers": ["Ann Lee"]}, {"composers": ["Bo Day"]}],
        missing=[{"composers": ["Cy Fox"]}],
    )

    assert [len(t.credits) for t in tl.tracks] == [1, 1, 0]
    assert tl.tracks[2].state is TrackState.MISSING


def test_the_disk_only_view_lists_credits_as_the_files_have_them():
    """A release MusicBrainz deleted (#228) is compared against nothing, so its
    credits are listed as the files carry them, in their column (#1101), and
    none is a change."""
    tl = disk_tracklist(
        [_file(1, "Overture", writers=["Ann Lee"]), _file(2, "Aria", writers=["Bo Day"])]
    )

    assert _headings(tl) == ["#", "Title", "Writer", "Length"]
    assert _credits(tl) == [[("Writer", "Ann Lee", None)], [("Writer", "Bo Day", None)]]
    assert not any(f.differs for t in tl.tracks for f in t.credits)


# ---------- Work, in a column while one is free (#1035) ----------


def test_work_takes_a_column_while_one_is_free():
    """#1035. Work is often a track's only credit, and listed under the track
    every track was two rows, its title and its work, with the table's width
    empty beside them. While a column slot is free, Work is a column beside the
    title, drawn quiet so the title still leads (#942). The people credited on
    the work are listed in the Credits column beside it (#1101)."""
    tl = _credit_album([{"writers": ["Robert Del Naja"]}, {"composers": ["Craig Armstrong"]}])

    assert _headings(tl) == ["#", "Title", "Work", "Credits", "Length"]
    assert [t.fields[2].disk for t in tl.tracks] == ["Protection", "Karmacoma"]
    assert [c.label for c in tl.columns if c.quiet] == ["Work"]
    assert _credits(tl) == [
        [("Writer", "Robert Del Naja", "Robert Del Naja")],
        [("Composer", "Craig Armstrong", "Craig Armstrong")],
    ]


def _works_beside(tags: list[dict]):
    """Two tracks, each performing its own work, with `tags` agreeing on both
    sides."""
    specs = ((1, "Nightcall"), (2, "Rampage"))
    return tracklist(
        [_file(n, t, works=[t], **f) for (n, t), f in zip(specs, tags, strict=True)],
        [_mb_track(n, t, works=[t], **f) for (n, t), f in zip(specs, tags, strict=True)],
    )


def test_work_never_takes_a_column_another_tag_needs():
    """#1035. Work takes a slot only once every other tag has had its column:
    beside two earned columns it is the third, and beside three it is listed
    with the track's credits, as it was before, rather than push a tag that
    answers "which track" onto the line under it (#863). The credits have a
    column of their own (#1101), taking no slot, so with nothing else to list
    it is headed Work, in the place the credits sort."""
    two = [{"artist": a, "artist_sort": f"{a},"} for a in "AB"]
    three = [{**t, "disc_subtitle": f"Side {a}"} for t, a in zip(two, "AB", strict=True)]

    beside_two = _works_beside(two)
    assert _headings(beside_two) == ["#", "Title", "Artist", "Artist sort", "Work", "Length"]
    assert not any(t.credits for t in beside_two.tracks)
    assert _credit_column(beside_two) is None

    beside_three = _works_beside(three)
    assert _headings(beside_three) == [
        "#",
        "Title",
        "Artist",
        "Artist sort",
        "Work",
        "Disc subtitle",
        "Length",
    ]
    assert _credit_column(beside_three) is not None
    assert _credits(beside_three) == [
        [("Work", "Nightcall", "Nightcall")],
        [("Work", "Rampage", "Rampage")],
    ]
    assert not beside_three.overflowed


def test_a_work_id_that_changes_on_its_own_keeps_an_identifier_column():
    """#1035, and the guard `artists` has (#319). A work MusicBrainz merged
    into another of the same name keeps its name and changes its id, so the
    Work column has no change on that row to stand in for, and Work IDs is a
    column of its own, behind Show identifiers like the other ids."""
    tl = tracklist(
        [
            _file(n, t, works=[t], mb_work_ids=[f"old-{n}"])
            for n, t in ((1, "Overture"), (2, "Aria"))
        ],
        [
            _mb_track(1, "Overture", works=["Overture"], mb_work_ids=["new-1"]),
            _mb_track(2, "Aria", works=["Aria"], mb_work_ids=["old-2"]),
        ],
    )

    assert "Work" in _headings(tl)
    assert [c.label for c in tl.identifier_columns] == ["Work IDs"]
    assert not any(t.credits for t in tl.tracks)


def test_a_tag_musicbrainz_does_not_have_is_stated_as_a_removal():
    """A per-track tag the files carry and MusicBrainz does not is deliberately
    NOT a difference — ONLY_DISK never reads as a finding, or the recovered
    Bandcamp URL becomes one — so it earns no column. But it IS a change: a
    re-tag removes it, and the page has to say so.

    It used to be kept out of the band on the grounds that filing it under "the
    same on every track and matches MusicBrainz" would be false twice. Half of
    that stopped being true in #328, which dropped the MusicBrainz clause from
    the caption; #360 dropped the other half by letting the band state a change.
    So it belongs here, said as a removal — and once, which `shown_fields` is
    what enforces.
    """
    tl = tracklist(
        [
            _file(1, "Nightcall", artist_sort="Kavinsky"),
            _file(2, "Odd Look", artist_sort="Kavinsky"),
        ],
        [_mb_track(1, "Nightcall"), _mb_track(2, "Odd Look")],  # MusicBrainz has no sort name
    )

    assert "Artist sort" not in _headings(tl), "not a difference, so not a column"
    sort = next(c for c in tl.collapsed if c.label == "Artist sort")
    assert sort.value == "Kavinsky"
    assert sort.mb is None, "nothing to replace it with — the re-tag takes it away"
    assert sort.differs, "which is a change, and the band must not read it as agreement"
    assert "artist_sort" in tl.shown_fields, "accounted for, by the band"


def test_a_tag_holding_only_an_empty_string_is_not_stated_as_a_removal():
    """#896. The removal above, with nothing to remove. A file can carry a tag
    whose one value is empty — 36's *The Box* arrived with a blank composer and
    lyricist on every track — and that reads back as `[""]`. The band drew it as
    "→ removed" with nothing to the left of the arrow, and counted it as a
    change, over a tag that says nothing. It is unset, as MusicBrainz is.
    """
    blank = {"composers": [""], "lyricists": [""]}
    tl = tracklist(
        [_file(1, "Nightcall", **blank), _file(2, "Odd Look", **blank)],
        [_mb_track(1, "Nightcall"), _mb_track(2, "Odd Look")],
    )

    rows = {c.label: c for c in tl.collapsed}
    for label in ("Composer", "Lyricist"):
        assert rows[label].value is None, f"{label}: unset, not an empty value"
        assert not rows[label].differs, f"{label}: nothing is pending"


def test_the_disk_only_view_collapses_on_agreement_between_the_tracks_alone():
    """MusicBrainz has deleted the release (#228), so every field is ONLY_DISK
    and `_matches_everywhere` has nothing to check. The tracks still agree with
    each other, which is all that was looked at — and all the footer claims.

    The footer's caption used to have a second form for this view, because
    "and match MusicBrainz" would have been a claim about a comparison that never
    happened. #328 dropped the clause outright, which is why there is nothing to
    assert about it here any more: the same sentence is now true either way.
    """
    tl = disk_tracklist([_file(1, "Nightcall"), _file(2, "Odd Look")])

    assert "Artist" in {c.label for c in tl.collapsed}


def test_the_number_column_accounts_for_the_disc_on_a_multi_disc_release():
    """`_number` renders "2-4" there, so `disc_num` must not ALSO take a column —
    the same fact twice across one row. On a single-disc release it renders
    `disc or 1`, saying nothing about the disc, so the field stays eligible."""
    one_disc = tracklist([_file(1, "Nightcall")], [_mb_track(1, "Nightcall")])
    # Asserted on the number column's own `fields` rather than on the whole of
    # `shown_fields`, which since #360 also names everything the band under the
    # table states — a wider set that would drown the one claim being made here.
    assert one_disc.columns[0].fields == ("track_num",)

    two_discs = tracklist(
        [_file(1, "Nightcall", disc=1), _file(1, "Rampage", disc=2)],
        [_mb_track(1, "Nightcall", disc=1), _mb_track(1, "Rampage", disc=2)],
    )
    assert "disc_num" in two_discs.shown_fields
    assert "Disc no." not in _headings(two_discs)


def test_no_per_track_tag_is_in_two_places_or_in_none():
    """#309's invariant, over an album built to make each rule fire.

    Every per-track tag ends up in exactly one place: a column, the named
    collapsed set, or a line under each track it changes on (#863). The failure this
    catches is a field claimed by `shown_fields` AND listed as collapsed, which
    reads on the page as a row printed twice: the exact complaint #297 was filed
    about, one level down.
    """
    tl = tracklist(
        [_file(1, "Nightcall"), _file(2, "Odd Look", artist_sort="Kavinsky, DJ", isrcs=["X"])],
        [_mb_track(1, "Nightcall"), _mb_track(2, "Odd Look")],
    )

    per_track = {f.value for f in Owned} - PANEL_FIELDS
    collapsed = {c.label for c in tl.collapsed}
    columns = {c.label for c in tl.columns}
    assert not collapsed & columns
    # Nothing is missing either: every per-track tag is accounted for by one of
    # the three.
    overflow = per_track - tl.shown_fields - {f.value for f in Owned if LABELS[f] in collapsed}
    assert overflow == set()


# ---------- the medium-derived tags roll up to the disc heading (#320) ----------


def _two_discs(*, media: list, files: dict | None = None, mb: dict | None = None):
    """A two-disc release of one track each, agreeing about all three medium tags.

    The files take their `media` and `track_total` from `media` and from the
    shape of the release itself, so the fixture starts with nothing to report and
    a test names the ONE thing a disc says differently — the discipline `_file`
    documents, and the one that stops a heading assertion passing because of a
    difference the test never meant to create.

    `files` and `mb` are keyed by disc number:
    `_two_discs(media=[...], files={2: {"media": "Digital Media"}})`.
    """
    files, mb = files or {}, mb or {}
    by_disc = {m.position: m for m in media}
    discs = ((1, "Nightcall", 1), (1, "Rampage", 2))
    return tracklist(
        [
            _file(
                n,
                t,
                disc=d,
                **{"media": by_disc[d].format, "track_total": 1, **files.get(d, {})},
            )
            for n, t, d in discs
        ],
        [_mb_track(n, t, disc=d, total=1, **mb.get(d, {})) for n, t, d in discs],
        media,
    )


def test_a_disc_subtitle_change_lands_on_the_disc_heading_not_in_a_column():
    """The case #320 was filed about.

    MusicBrainz names Hybrid's two media *Wide Angle* and *Live Angle*; the files
    carry neither. That is a real change a re-tag would make, and #309's
    uniform-difference rule does NOT suppress it: the readings vary by disc, so
    the column is earned and draws twenty-nine rows of "— → Live Angle".

    They vary by disc because they ARE the disc. So the heading takes it, and the
    column, the collapsed set and the box all decline it — `shown_fields` claims
    it, which is what stops the box listing it underneath.
    """
    tl = _two_discs(
        files={},
        media=[Medium(1, "Wide Angle", "CD"), Medium(2, "Live Angle", "CD")],
        mb={1: {"disc_subtitle": "Wide Angle"}, 2: {"disc_subtitle": "Live Angle"}},
    )

    assert "Disc subtitle" not in _headings(tl)
    assert "Disc subtitle" not in {c.label for c in tl.collapsed}
    assert "disc_subtitle" in tl.shown_fields

    # And it is on the page, per disc, in the heading that names that disc.
    two = tl.discs[1]
    assert two.heading is not None
    assert two.heading.differs
    name, media, tracks = two.heading.slots
    assert (name.disk, name.mb) == ("Disc 2", "Disc 2 — Live Angle")
    # Only the slot that changed is restated. The medium and the track count
    # agree, so their MusicBrainz cells stay blank rather than saying it twice.
    assert (media.mb, tracks.mb) == (None, None)


def test_the_heading_states_the_medium_and_the_track_count_too():
    """`media` and `track_total` are the same shape of thing — per-medium values
    wearing per-track clothes — and the heading has always printed both, from
    MusicBrainz, as "CD, 16 tracks". So they roll up with the subtitle.

    All three or none: the heading is one line describing one disc's shape, and
    half of it comparing against the files while the other half quietly described
    MusicBrainz would be two registers in one sentence.
    """
    tl = _two_discs(
        files={2: {"media": "Digital Media"}},
        media=[Medium(1, None, "CD"), Medium(2, None, "CD")],
        mb={1: {"media": "CD"}, 2: {"media": "CD"}},
    )

    assert not {"Media", "Track total", "Disc subtitle"} & set(_headings(tl))
    assert {"media", "track_total", "disc_subtitle"} <= tl.shown_fields

    name, media, tracks = tl.discs[1].heading.slots
    assert (media.disk, media.mb) == ("Digital Media", "CD")
    assert name.mb is None  # the disc's name did not change; it is not restated
    # One track on each disc, and both sides agree — the count is stated once.
    assert (tracks.disk, tracks.mb) == ("1 track", None)

    # Two slots changed, and both are restated: each sits under its own
    # counterpart, the unchanged count still blank between nothing.
    both = _two_discs(
        files={2: {"media": "Digital Media"}},
        media=[Medium(1, None, "CD"), Medium(2, "Live Angle", "CD")],
        mb={2: {"disc_subtitle": "Live Angle"}},
    )
    assert [s.mb for s in both.discs[1].heading.slots] == ["Disc 2 — Live Angle", "CD", None]


def test_identifiers_are_revealed_when_hiding_them_would_show_nothing():
    """#339. The page said "11 of 11 tracks differ" over a table where nothing at
    all was marked.

    Every track of *Surfing on Sine Waves* differs on its ISRC and nothing else.
    ISRC is an identifier column, hidden by default (#319) — and because every
    difference on those rows is hidden, `mb_only_identifiers` suppresses the
    purple line too, which on its own terms is right (it exists to prevent "a
    difference marked against nothing"). Together they state a finding and hide
    all of its evidence.
    """
    tl = tracklist(
        [_file(1, "Nightcall", isrcs=["GBAAA0000001"]), _file(2, "Odd Look", isrcs=["X"])],
        [
            _mb_track(1, "Nightcall", isrcs=["GBAAA0000002"]),
            _mb_track(2, "Odd Look", isrcs=["Y"]),
        ],
    )

    assert any(t.mb_only_identifiers for t in tl.tracks), "the shape this is about"
    assert tl.reveal_identifiers


def test_identifiers_stay_hidden_when_a_visible_column_explains_the_count():
    """The narrower half, and what keeps #319 worth having.

    A track differing on its title AND its ISRC has a visible difference that
    accounts for the headline, so the identifiers stay behind their control and
    the table stays narrow. Revealing on any identifier difference would undo
    #319 on most albums that have one.
    """
    tl = tracklist(
        [_file(1, "Nightcal", isrcs=["GBAAA0000001"])],
        [_mb_track(1, "Nightcall", isrcs=["GBAAA0000002"])],
    )

    assert not any(t.mb_only_identifiers for t in tl.tracks)
    assert not tl.reveal_identifiers


def test_the_headline_reports_a_disc_that_differs():
    """The roll-up moves three tags off the rows, so a disc can now differ while
    every track matches. Without a clause of its own the headline read "All 2
    tracks match MusicBrainz" above a heading drawing a difference in purple —
    the summary contradicting the table underneath it.

    Its own clause rather than folded into the track count: nothing is wrong with
    the tracks, and "2 of 2 differ" over a disc that is merely named differently
    points at the wrong thing.
    """
    tl = _two_discs(
        media=[Medium(1, None, "CD"), Medium(2, "Live Angle", "CD")],
        mb={2: {"disc_subtitle": "Live Angle"}},
    )

    assert tl.summary == "All 2 tracks match · Disc 2 differs"


def test_a_disc_whose_tracks_disagree_keeps_its_column():
    """The gate on the roll-up, and the reason it is a gate rather than a
    majority vote.

    When one disc's own files disagree about a medium tag — an album assembled
    from two rips — the readings are no longer per-disc constants. The column
    then answers *which track*, which is a column earning its place, and a
    heading built from the majority would quietly bury the outlier.
    """
    tl = tracklist(
        [
            _file(1, "Nightcall", disc=1, media="CD"),
            _file(2, "Odd Look", disc=1, media="Digital Media"),
            _file(1, "Rampage", disc=2, media="DVD"),
        ],
        [
            _mb_track(1, "Nightcall", disc=1, media="CD"),
            _mb_track(2, "Odd Look", disc=1, media="CD"),
            _mb_track(1, "Rampage", disc=2, media="DVD"),
        ],
        [Medium(1, None, "CD"), Medium(2, None, "DVD")],
    )

    assert "Media" in _headings(tl)
    assert tl.headings == ()  # no heading claims anything, so none is built
    assert all(g.heading is None for g in tl.discs)
    # And with the roll-up off, the other two go back to competing as well —
    # asserted against what the HEADINGS claim, which is the roll-up's own
    # output. `shown_fields` stopped answering this in #360: it now also names
    # what the band under the table states, so a tag reaching the band would
    # satisfy it without any heading being involved.
    assert "disc_subtitle" not in tl.heading_fields


def test_a_single_disc_album_has_no_heading_to_roll_anything_up_into():
    """#216: "a heading above the only disc is noise", so there is none — and
    nowhere for a subtitle change to go.

    Nothing is lost by that. With one disc the change is one fact rather than a
    per-disc one, so rule 1's uniform-difference clause declines it a column and
    the band under the table states it once, which is the whole of it. The
    assertion that matters is that the roll-up did NOT fire and leave it stated
    nowhere at all.

    Before #360 that one statement was made by the re-tag box, in the album's
    Tags section. Same fact, and now it is beside the tracks it describes.
    """
    tl = tracklist(
        [_file(1, "Nightcall"), _file(2, "Odd Look")],
        [
            _mb_track(1, "Nightcall", disc_subtitle="Bonus"),
            _mb_track(2, "Odd Look", disc_subtitle="Bonus"),
        ],
        [Medium(1, "Bonus", "CD")],
    )

    assert tl.headings == ()
    assert "Disc subtitle" not in _headings(tl)
    # The band has it, stated as the change it is: one reading on every track,
    # and not MusicBrainz's (#360).
    subtitle = next(c for c in tl.collapsed if c.label == "Disc subtitle")
    assert subtitle.differs
    assert subtitle.mb == "Bonus"
    assert "disc_subtitle" in tl.shown_fields, "accounted for, by the band"


def test_a_disc_nobody_ripped_gets_no_comparison():
    """A difference against files that do not exist has nothing to say.

    The absent disc is already collapsed to one line (#216); giving it a purple
    heading would mark a change to tags there is no file to carry. The discs that
    ARE on disk still get theirs — the absent one is skipped, not the roll-up.
    """
    tl = tracklist(
        [_file(1, "Nightcall", disc=1)],
        [_mb_track(1, "Nightcall", disc=1), _mb_track(1, "Rampage", disc=2)],
        [Medium(1, "Wide Angle", "CD"), Medium(2, "Live Angle", "DVD")],
    )

    ripped, absent = tl.discs
    assert absent.absent
    assert absent.heading is None
    assert ripped.heading is not None


def test_only_id_rows_carry_a_musicbrainz_entity():
    """`entity` is what tells the page a value is an MBID rather than something
    to read, and it doubles as the path segment its link needs (#298).

    Asserted as the whole mapping rather than by sampling the two rows that have
    one: the failure worth catching is a field wrongly GAINING an entity — a
    date rendered as a link to `musicbrainz.org/artist/2019-03-15` — and that is
    invisible to a test which only checks that the two right ones are set.
    """
    fields = album_fields([("1.flac", TrackTags(album="Obreel"))], _tagset(album="Obreel"))

    assert {f.label: f.entity for f in fields if f.entity} == {
        "Album artist IDs": "artist",
        "Release group": "release-group",
    }


def test_only_credit_rows_are_marked_as_credits():
    """`credit` is what lets a value be redrawn as the artists it names (#309),
    and it is scoped to the fields that ARE credits rather than to any value that
    happens to match a credit phrase.

    Asserted as the whole set, for the reason above: the failure worth catching
    is a row wrongly gaining it — an album named after its artist turning its
    Album row into an artist link — which sampling the right ones cannot see.
    """
    fields = album_fields([("1.flac", TrackTags(album="Obreel"))], _tagset(album="Obreel"))

    assert {f.label for f in fields if f.credit} == {"Album artist"}
    # And the per-track half, which reaches the same table through a column.
    tl = tracklist(
        [_file(1, "Nightcall", artist="Kavinsky feat. Lovefoxxx")],
        [_mb_track(1, "Nightcall", artist="Kavinsky feat. Lovefoxxx")],
    )
    assert {f.label for f in tl.tracks[0].fields if f.credit} == {"Artist"}


def test_the_panel_pairs_release_fields_against_artist_fields():
    """#307. The grid fills row-major, two label/value pairs per row, so the
    field sequence decides which COLUMN each row lands in — and `Owned` order,
    which this used until now, was never chosen for that. It split the artist
    fields across both columns and the release fields across both, so reading
    down either one gave three subjects interleaved.

    Pinned as the whole sequence, because the property being asserted is about
    ADJACENCY: it lives in the pairs, and sampling two of them cannot see a
    third that has drifted into the wrong column.

    `Album artists` and `Compilation` (#322, #323) both landed in the release/
    artist blocks, which makes the album fields an even eighteen again — so
    `Script` keeps its old place beside `Disc total`.
    """
    fields = album_fields([("1.flac", TrackTags(album="Obreel"))], _tagset(album="Obreel"))

    assert [f.label for f in fields] == [
        "Album",           "Album artist",
        "Release group",   "Album artists",
        "Release type",    "Album artist sort",
        "Compilation",     "Album artist IDs",
        "Release status",  "Country",
        "Date",            "Original date",
        "Label",           "Cat. no.",
        "Barcode",         "ASIN",
        "Disc total",      "Script",
    ]  # fmt: skip


def test_display_order_cannot_drop_a_field():
    """The order is a sort key, not a second list of what to show.

    That distinction is the whole safety property. A hand-written list of rows
    is exactly what let this panel omit twenty-one fields (#295), and it is
    still hand-written here — so a field nobody remembered to place has to end
    up at the BOTTOM of the panel, never absent from it.

    `mb_album_id` is a real album field that `_DISPLAY_ORDER` genuinely does not
    name, so this asserts against the live gap rather than a fabricated one.
    """
    from harmonist.compare import _DISPLAY_ORDER, _in_display_order

    assert Owned.MB_ALBUM_ID not in _DISPLAY_ORDER

    placed = _in_display_order(list(ALBUM_FIELDS))
    assert set(placed) == set(ALBUM_FIELDS)  # nothing lost
    assert placed[-1] is Owned.MB_ALBUM_ID  # and the unplaced one is last


# ---------- a flag's absence is a value, not silence (#383) ----------


def _flag_tracks(carrying: int, total: int) -> list[tuple[str, TrackTags]]:
    """`total` files, the FIRST `carrying` of which have the compilation tag.

    Shaped like the rip that found this: XLD wrote `cpil` on the bonus disc it
    ripped in a second session and on nothing else.
    """
    return [
        (f"{i}.m4a", TrackTags(owned={Owned.COMPILATION: True if i <= carrying else None}))
        for i in range(1, total + 1)
    ]


def _compilation_row(tracks, mb):
    return next(f for f in album_fields(tracks, mb) if f.label == LABELS[Owned.COMPILATION])


def test_a_flag_musicbrainz_leaves_unset_reads_as_no_not_as_no_opinion():
    """MusicBrainz is not silent about U.F.Orb being a compilation: it says the
    release is credited to The Orb, and spells "not a compilation" by leaving
    the tag off. Read as an absence, that became "MusicBrainz has no
    counterpart" — ONLY_DISK, which the panel draws exactly like a match while
    the headline counts it among the differences."""
    row = _compilation_row(_flag_tracks(carrying=4, total=11), _tagset(compilation=None))

    assert row.agreement is Agreement.DIFFERS
    assert (row.disk, row.mb) == ("Yes", "No")
    assert row.flag and row.differs


def test_one_track_carrying_a_flag_speaks_for_the_whole_album():
    """Presence anywhere wins, where every other field takes the majority. A
    flag is a claim about the album and players read it off each file, so one
    file claiming it is an album claiming it — and the majority rule would
    answer "No" here, agree with MusicBrainz, and leave the panel silent about
    a tag the re-tag deletes."""
    row = _compilation_row(_flag_tracks(carrying=1, total=11), _tagset(compilation=None))

    assert row.disk == "Yes"
    assert row.differs, "ten quiet files must not outvote the one carrying it"


def test_a_flag_counts_the_tracks_carrying_it_rather_than_calling_them_missing():
    """ "missing on 7 tracks" reads as seven tracks lacking a tag they should
    have — the opposite of the truth, which is four carrying one none should."""
    row = _compilation_row(_flag_tracks(carrying=4, total=11), _tagset(compilation=None))

    assert row.consensus.missing_count == 0
    assert row.consensus.odd_summary == "on 4 of 11 tracks"


def test_an_album_that_is_not_a_compilation_and_never_claimed_to_be_matches():
    """The ordinary case, and the one that must stay quiet: no file carries the
    tag, MusicBrainz doesn't set it, and both sides say No. A flag row that read
    as a finding here would put every album in the library into the Inbox."""
    row = _compilation_row(_flag_tracks(carrying=0, total=8), _tagset(compilation=None))

    assert row.agreement is Agreement.MATCHES
    assert (row.disk, row.mb) == ("No", "No")
    assert not row.differs
    assert row.consensus.is_unanimous


def test_a_real_various_artists_compilation_matches_on_every_track():
    row = _compilation_row(_flag_tracks(carrying=8, total=8), _tagset(compilation=True))

    assert row.agreement is Agreement.MATCHES
    assert (row.disk, row.mb) == ("Yes", "Yes")
    assert not row.differs


def test_a_flag_musicbrainz_sets_and_the_files_lack_is_still_a_difference():
    """The other direction: a compilation Harmonist has yet to tag. It is the
    files' No against MusicBrainz's Yes — a difference, not "only MusicBrainz
    has this", because the files gave an answer."""
    row = _compilation_row(_flag_tracks(carrying=0, total=8), _tagset(compilation=True))

    assert row.agreement is Agreement.DIFFERS
    assert (row.disk, row.mb) == ("No", "Yes")
    assert row.differs


def test_with_no_musicbrainz_release_a_flag_is_left_as_the_files_carry_it():
    """The disk-only view (#228) reads tags without comparing them. There is no
    MusicBrainz answer to hold a flag against, so translating absence into "No"
    would invent an opinion out of a fetch that never happened."""
    row = _compilation_row(_flag_tracks(carrying=4, total=11), None)

    assert not row.flag
    assert row.agreement is Agreement.ONLY_DISK
    assert row.disk == "True"
