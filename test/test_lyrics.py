"""Lyrics on disk, independent of the album's MusicBrainz status (#1270)."""

import shutil
from datetime import UTC, datetime

import pytest
from bs4 import BeautifulSoup
from mutagen import File
from mutagen.id3 import SYLT, USLT
from mutagen.mp4 import MP4

from harmonist import formats, mb_lookup
from test.test_formats import FIXTURES_DIR, _tagset
from test.test_web import _id_for, _make_album, _make_tagged_album, cfg, client  # noqa: F401

LRC = "[ar:Example]\n[00:01.25]Private words\n[00:03.00]Next line"
ELRC = "[00:01.00]<00:01.00>Private <00:01.65>words"


def test_cleanup_proposes_only_exact_pairs_and_binds_the_whole_snapshot():
    from harmonist.formats.lyrics import Copy, Field

    copies = [
        Copy("USLT", LRC, "eng", encoding=1),
        Copy("USLT", ELRC, "jpn", "live"),
        Copy("USLT", LRC, "fra"),
        Copy("USLT", LRC, "XXX"),
        Copy("USLT", ELRC, "XXX", "live"),
        Copy("USLT", ELRC, "XXX", "translation"),
    ]
    field = Field.from_copies(copies, "")
    proposal = field.cleanup
    assert proposal is not None
    # Both eng and fra match the first XXX. Only the live copy has one match.
    assert proposal.pairs == ((5, 2),)
    assert proposal.fingerprint == field.review_fingerprint
    assert "Private" not in repr(proposal)
    assert field.without({5}).cleanup is None
    assert Field.from_copies(copies[:-1], "").cleanup != proposal
    blank = [Copy("USLT", "[00:01.00]", lang) for lang in ("eng", "XXX")]
    assert Field.from_copies(blank, "").cleanup is None


@pytest.mark.parametrize("language", ["eng", "fra", "fre", "deu", "SPA", "zho", "yue"])
def test_cleanup_keeps_the_single_matching_language_even_with_other_versions(language):
    from harmonist.formats.lyrics import Copy, Field

    copies = [
        Copy("USLT", ELRC, "XXX"),
        Copy("USLT", ELRC.replace("01.65", "01.66"), "ita"),
        Copy("USLT", ELRC, language, encoding=1),
        Copy("USLT", ELRC, "kor", "translation"),
    ]
    proposal = Field.from_copies(copies, "").cleanup
    assert proposal and proposal.pairs == ((1, 3),)


@pytest.mark.parametrize(
    "language", ["", "xxx", "und", "mul", "art", "ART", "mis", "zxx", "qaa", "zzz", "12?", "fr"]
)
def test_cleanup_requires_a_specific_language_on_the_frame(language):
    from harmonist.formats.lyrics import Copy, Field

    copies = [Copy("USLT", LRC, "XXX"), Copy("USLT", LRC, language)]
    assert Field.from_copies(copies, "").cleanup is None


def test_empty_end_cues_do_not_imply_word_sync():
    from harmonist.formats.lyrics import parse

    line = parse(".lrc", "[00:01.00]One line<00:02.00><00:03.00>")
    assert line is not None and line.timing == "Line-synced" and line.text == "One line"
    assert parse(".lrc", "[00:01.00]<00:02.00><00:03.00>") is None


def test_preview_omits_lrc_headers_and_cues_and_preserves_verses():
    from harmonist.formats.lyrics import parse

    source = parse(
        "LYRICS",
        "\ufeff[ar:Example]\r\n[offset:-300]\n[00:00.00]\n"
        "[00:01.00][01:00.00]First\n[00:02.00]<00:02.00>Second <00:02.60>line\n"
        "\n[00:03.00]Third\n[00:04.00]Fourth\n",
    )
    assert source is not None and source.timing == "Word-synced"
    assert source.preview == "First\nSecond line\n\nThird"
    assert source.text == "First\nSecond line\n\nThird\nFourth"


def test_long_unbroken_line_has_a_preview_and_the_entire_text():
    from harmonist.formats.lyrics import parse

    text = "a" * 5000 + "\nShort line\nAnother line\nLast line"
    source = parse("USLT", text)
    assert source is not None and source.text == text
    first, second, third = source.preview.splitlines()
    assert 0 < len(first) <= 240
    assert (second, third) == ("Short line", "Another line")


def test_singer_labels_are_preserved_and_a_long_preview_ends_between_words():
    from harmonist.formats.lyrics import parse

    words = "[Chorus: Zoe]\n" + "morning " * 50
    source = parse("USLT", words)
    assert source is not None and source.text == words.rstrip()
    assert source.preview.endswith("morning")


def test_each_distinct_lyric_in_a_tag_survives_even_with_the_same_timing():
    from harmonist.formats.lyrics import embedded

    sources = embedded("LYRICS", ["First", "Second", "First"])
    assert [s.text for s in sources] == ["First", "Second"]


def _page(browser, config, folder):
    return BeautifulSoup(browser.get(f"/album/{_id_for(config, folder)}").text, "html.parser")


def test_unmatched_album_lists_tracks_with_and_without_local_lyrics(client, cfg):  # noqa: F811
    folder = _make_album(cfg, "Mixed")
    first = folder / "01 Track.m4a"
    shutil.copyfile(first, folder / "02 No lyrics.m4a")
    audio = MP4(first)
    audio["©nam"] = ["A <title>"]
    audio["©lyr"] = ["A <script>tune</script> & a rhyme\nA second line\nA third"]
    audio.save()
    first.with_suffix(".lrc").write_text(LRC)
    page = _page(client, cfg, folder)
    section = page.select_one("section#album-lyrics")
    assert section is not None
    assert section.find("h2").get_text(strip=True) == "Lyrics"
    text = section.get_text(" ", strip=True)
    assert "A <title>" in text and "02 No lyrics" in text
    assert len(section.select("[data-current]")) == 2 and "No local lyrics" in text
    assert "Instrumental" not in text
    assert "Embedded" in text and "©lyr" in text and "Plain text" in text
    assert "LRC file" in text and "Line-synced" in text
    assert "A <script>tune</script> & a rhyme" in text and section.find("script") is None
    assert "Private words\nNext line" in text
    assert "[ar:Example]" not in text and "[00:01.25]" not in text
    assert len(section.select("#lyrics-local button[data-read]")) == 2
    assert section.select_one(".album-fold__digest").get_text(strip=True) == "1 track · 1 synced"

    # A neighbouring file can change without invalidating the audio tag cache.
    first.with_suffix(".lrc").unlink()
    updated = _page(client, cfg, folder).select_one("#album-lyrics")
    assert "Embedded" in updated.get_text() and "LRC file" not in updated.get_text()
    assert updated.select_one(".album-fold__digest").get_text(strip=True) == "1 track"


def test_folded_lyrics_say_when_a_file_could_not_be_read(client, cfg):  # noqa: F811
    folder = _make_album(cfg, "Broken")
    (folder / "01 Track.lrc").write_bytes(b"\xff\xfe\x00")
    digest = _page(client, cfg, folder).select_one("#album-lyrics .album-fold__digest")
    assert digest.get_text(strip=True) == "1 couldn’t be read"
    assert "text-warning" in digest["class"]


def test_album_without_lyrics_has_one_empty_state(client, cfg):  # noqa: F811
    folder = _make_album(cfg, "Empty")
    path = folder / "01 Track.m4a"
    audio = MP4(path)
    audio["©lyr"] = ["  "]
    audio["----:com.apple.iTunes:LYRICIST"] = [b"Writer"]
    audio.save()
    path.with_suffix(".lrc").write_text("[ar:Artist]\n[00:00.00]\n")
    path.with_suffix(".txt").write_text("Rip log")
    (folder / "other.lrc").write_text(LRC)
    local = _page(client, cfg, folder).select_one("#lyrics-local")
    assert "No local lyrics" in local.text and not local.select("[data-current], button")


@pytest.mark.parametrize("outcome", ["matched", "deleted", "offline"])
def test_matched_album_fills_lyrics_alongside_tracks(client, cfg, monkeypatch, outcome):  # noqa: F811
    def fetch(mbid):
        if outcome == "deleted":
            raise mb_lookup.ReleaseGoneError("deleted")
        if outcome == "offline":
            raise mb_lookup.MBError("offline")
        return {"id": mbid, "title": "Matched", "medium-list": []}

    folder = _make_tagged_album(cfg, "Matched", mbid="rel-lyrics", tagged_at=datetime.now(UTC))
    (folder / "01 Track.elrc").write_text(ELRC)
    monkeypatch.setattr(mb_lookup, "fetch_release", fetch)
    assert _page(client, cfg, folder).select_one("#album-lyrics") is not None
    result = client.get(f"/library/{_id_for(cfg, folder)}/compare")
    fragment = BeautifulSoup(result.text, "html.parser")
    section = fragment.select_one('#lyrics-local[hx-swap-oob="true"]')
    assert section is not None
    assert "Word-synced" in section.text and "ELRC file" in section.text
    assert "Private words" in section.text and "<00:01" not in section.text
    assert "01 Track.m4a" in section.text


@pytest.mark.parametrize("fixture", ["sine.flac", "sine.opus", "sine.m4a", "sine-aac.m4a"])
def test_ordinary_lyric_tags_can_contain_timing(tmp_path, fixture):
    path = tmp_path / fixture
    shutil.copyfile(FIXTURES_DIR / fixture, path)
    audio = File(path)
    key = "©lyr" if path.suffix == ".m4a" else "LYRICS"
    audio[key] = ["", LRC]
    if key == "LYRICS":
        audio["UNSYNCEDLYRICS"] = ["An ordinary line"]
    audio.save()
    entries = formats.read_tags(path).lyrics
    assert entries[0].text == "Private words\nNext line"
    assert [(e.tag, e.timing) for e in entries] == (
        [(key, "Line-synced")]
        if key == "©lyr"
        else [(key, "Line-synced"), ("UNSYNCEDLYRICS", "Plain text")]
    )
    before = formats.write_tags(path, _tagset(), None)
    formats.write_owned(path, before)
    assert LRC in File(path)[key]


def test_id3_keeps_language_and_description_and_skips_non_lyric_frames(tmp_path):
    path = tmp_path / "song.mp3"
    shutil.copyfile(FIXTURES_DIR / "sine.mp3", path)
    audio = File(path)
    audio.tags.add(USLT(encoding=3, lang="eng", desc="Original", text=LRC))
    audio.tags.add(USLT(encoding=3, lang="fra", desc="Translation", text="Des mots"))
    segments = [("One", 250), (" more", 500), ("\r\nTwo", 750)]
    audio.tags.add(SYLT(encoding=3, lang="eng", desc="", format=2, type=1, text=segments))
    audio.tags.add(
        SYLT(encoding=3, lang="eng", desc="Events", format=2, type=4, text=[("Bell", 0)])
    )
    audio.save()
    assert {e.text for e in formats.read_tags(path).lyrics} == {
        "Private words\nNext line",
        "Des mots",
        "One more\nTwo",
    }
    assert {
        (e.tag, e.timing, e.language, e.description) for e in formats.read_tags(path).lyrics
    } == {
        ("USLT", "Line-synced", "eng", "Original"),
        ("USLT", "Plain text", "fra", "Translation"),
        ("SYLT", "Synced", "eng", ""),
    }
    before = formats.write_tags(path, _tagset(), None)
    formats.write_owned(path, before)
    assert File(path).tags.getall("SYLT::eng")[0].text == segments
    assert File(path).tags.getall("USLT:Original:eng")[0].text == LRC


@pytest.mark.parametrize("problem", ["symlink", "large", "encoding"])
def test_unreadable_file_does_not_hide_the_embedding(client, cfg, problem):  # noqa: F811
    folder = _make_album(cfg, "Damaged")
    path = folder / "01 Track.m4a"
    audio = MP4(path)
    audio["©lyr"] = [LRC]
    audio.save()
    external = path.with_suffix(".lrc")
    if problem == "symlink":
        other = folder.parent / "other.lrc"
        other.write_text(ELRC)
        external.symlink_to(other)
    elif problem == "large":
        external.write_text(ELRC + " " * 1024**2)
    else:
        external.write_bytes(b"\xff\xf0")
    section = _page(client, cfg, folder).select_one("#album-lyrics")
    assert "Couldn’t read 01 Track.lrc" in section.text
    assert "Line-synced" in section.text and "Word-synced" not in section.text


def test_same_named_tracks_on_two_discs_have_their_own_lyrics(tmp_path):
    from harmonist import lyrics
    from harmonist.models import Album, AlbumState

    audio = []
    for disc in ("CD1", "CD2"):
        folder = tmp_path / disc
        folder.mkdir()
        audio.append((folder / "01 Intro.flac", formats.TrackTags()))
    (tmp_path / "CD2" / "01 Intro.LRC").write_text(LRC, encoding="utf-16")
    album = Album("test", tmp_path / "CD1", "Album", "Artist", 2, AlbumState.NEEDS_MBID)
    first, row = lyrics.tracks(album, audio)
    assert not first.sources
    assert row.filename == "CD2/01 Intro.flac"
    assert row.sources[0].timing == "Line-synced"
