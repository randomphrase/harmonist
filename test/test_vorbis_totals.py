"""Track and disc totals as written by rippers, Picard and Harmonist (#1363)."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from mutagen import File

from harmonist import formats

FIXTURES = Path(__file__).parent / "fixtures"


def _track(tmp_path, comments, suffix=".flac"):
    album = tmp_path / "album"
    album.mkdir()
    path = album / ("01" + suffix)
    shutil.copy(FIXTURES / ("sine" + suffix), path)
    audio = File(path)
    audio.clear()
    for key, value in comments.items():
        audio[key] = [value]
    audio.save()
    return path


@pytest.mark.parametrize(
    "comments, expected",
    [
        ({"TRACKTOTAL": "11", "DISCTOTAL": "1"}, (11, 1)),  # Whipper
        ({"tracktotal": "11", "totaldiscs": "1"}, (11, 1)),  # cyanrip
        ({"ToTaLtRaCkS": "13", "DiScToTaL": "2"}, (13, 2)),
        ({"TRACKTOTAL": "9", "TOTALTRACKS": "11", "TOTALDISCS": "2", "DISCTOTAL": "3"}, (11, 2)),
        ({"TRACKNUMBER": "3/10", "DISCNUMBER": "1/2"}, (10, 2)),
        (
            {"TRACKNUMBER": "3/10", "TRACKTOTAL": "11", "DISCNUMBER": "1/2", "DISCTOTAL": "3"},
            (11, 3),
        ),
        ({"TRACKNUMBER": "3", "DISCNUMBER": "1"}, (None, None)),
    ],
)
def test_scan_and_comparison_agree_on_totals(tmp_path, comments, expected):
    path = _track(tmp_path, comments)
    for read in (formats.read_startup_fields, formats.read_scan_fields):
        fields = read(path)
        assert (fields.track_total, fields.disc_total) == expected
    for values in (formats.read_tags(path).owned, formats.read_owned(path)):
        assert (values["track_total"], values["disc_total"]) == expected


@pytest.mark.parametrize("suffix", [".flac", ".opus"])
def test_writing_and_clearing_both_spellings(tmp_path, suffix):
    path = _track(tmp_path, {"tracktotal": "10", "disctotal": "3", "COMMENT": "keep"}, suffix)
    tags = formats.TagSet("id", "Album", "Artist", "Track", "Artist", 1, 11, disc_total=2)
    formats.write_tags(path, tags, None)
    audio = File(path)
    assert audio["TOTALTRACKS"] == audio["TRACKTOTAL"] == ["11"]
    assert audio["TOTALDISCS"] == audio["DISCTOTAL"] == ["2"]
    before = formats.read_owned(path)
    formats.write_owned(path, {**before, "track_total": None, "disc_total": None})
    cleared = File(path)
    for key in ("TOTALTRACKS", "TRACKTOTAL", "TOTALDISCS", "DISCTOTAL"):
        assert key not in cleared
    assert cleared["COMMENT"] == ["keep"]
    formats.write_owned(path, before)
    assert dict(File(path).tags) == dict(audio.tags)


def test_no_vorbis_comment_block_has_no_totals(tmp_path):
    from mutagen.flac import FLAC

    path = _track(tmp_path, {})
    FLAC(path).delete()
    assert FLAC(path).tags is None
    original = formats.read_owned(path)
    assert original["track_total"] is None and original["disc_total"] is None
    before = formats.read_owned(path, history=True)
    formats.write_tags(path, formats.TagSet("id", "Album", "A", "Title", "A", 1, 3), None)
    assert FLAC(path)["TRACKTOTAL"] == ["3"]
    formats.write_owned(path, before)
    assert not FLAC(path).tags
