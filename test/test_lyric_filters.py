"""Library lyrics findings come from the scan and a stored release (#1301)."""

import shutil
from datetime import UTC, datetime

import pytest
from bs4 import BeautifulSoup
from mutagen import File
from mutagen.id3 import USLT
from mutagen.mp4 import MP4

from harmonist import activity_store, contributions, formats, mb_cache, mb_lookup, scanner, sidecar
from harmonist.models import Sidecar
from harmonist.web.main import _library_filters
from test.test_formats import FIXTURES, FIXTURES_DIR, _tagset
from test.test_gardener import _release
from test.test_lyrics import ELRC, LRC
from test.test_web import _make_tagged_album, cfg, client  # noqa: F401


@pytest.fixture(autouse=True)
def cache(tmp_path):
    activity_store.init(tmp_path / "activity.db")


def _findings(album):
    return {
        slug
        for slug, (_, matches) in _library_filters({}).items()
        if "lyrics" in slug and matches(album)
    }


def _performance(language=None, *, credit=None, instrumental=False):
    return {
        "type": "performance",
        "attribute-list": ["instrumental"] if instrumental else [],
        "work": {
            "id": "work",
            "language": language,
            "artist-relation-list": [{"type": credit}] if credit else [],
        },
    }


def _album(root, name="Record", *, mbid="rel-aaa", fixture="sine.m4a"):
    folder = root / name
    folder.mkdir()
    path = folder / fixture
    shutil.copyfile(FIXTURES_DIR / fixture, path)
    formats.write_tags(
        path, _tagset(mb_album_id=mbid, mb_release_track_id="rt-001", mb_track_id="rec-001"), None
    )
    sidecar.write(folder, Sidecar(mb_release_id=mbid, tagged_at=datetime.now(UTC)))
    return path


@pytest.mark.parametrize(
    "relations,expected",
    [
        ([_performance("eng")], True),
        ([_performance(credit="lyricist")], True),
        ([_performance(credit="librettist")], True),
        ([{"type": "performance", "work": {"id": "w", "languages": ["fra"]}}], True),
        ([_performance("eng", instrumental=True)], False),
        ([_performance("zxx", credit="lyricist")], False),
        ([_performance("eng"), _performance("zxx")], False),
        ([_performance("und", credit="writer")], False),
        ([], False),
    ],
)
def test_only_positive_work_evidence_suggests_a_gap(tmp_path, relations, expected):
    _album(tmp_path)
    album = scanner.scan(tmp_path)[0]
    release = _release()
    release["medium-list"][0]["track-list"][0]["recording"]["work-relation-list"] = relations
    observed = contributions.observe(album, release, None)
    assert _findings(observed) == ({"likely-missing-lyrics"} if expected else set())


def test_cached_gap_needs_the_same_unique_release_track_and_recording(tmp_path):
    path = _album(tmp_path)
    album = scanner.scan(tmp_path)[0]
    release = _release()
    tracks = release["medium-list"][0]["track-list"]
    tracks[0]["recording"]["work-relation-list"] = [_performance("eng")]

    def check():
        return _findings(contributions.observe(album, release, None))

    assert check() == {"likely-missing-lyrics"}
    tracks.append(tracks[0])
    assert not check()
    tracks.pop()
    tracks[0]["recording"]["id"] = "another"
    assert not check()
    tracks[0]["recording"]["id"] = "rec-001"
    release["id"] = "another"
    assert not check()
    release["id"] = "rel-aaa"
    shutil.copyfile(path, path.with_name("duplicate.m4a"))
    album = scanner.scan(tmp_path)[0]
    assert not check()


@pytest.mark.parametrize("extension,fixture", FIXTURES)
def test_scan_reads_local_lyrics_in_each_container(tmp_path, extension, fixture):
    path = _album(tmp_path, fixture=fixture)
    audio = File(path)
    if extension == ".mp3":
        audio.tags.add(USLT(encoding=3, lang="eng", desc="", text=LRC))
    else:
        audio["©lyr" if extension == ".m4a" else "UNSYNCEDLYRICS"] = [LRC]
    audio.save()
    album = scanner.scan(tmp_path)[0]
    assert _findings(album) == {"has-lyrics", "can-upgrade-lyrics"}
    assert "Private words" not in repr(album.scanned_audio)
    if extension == ".mp3":
        audio.tags.add(USLT(encoding=3, lang="fra", desc="", text="Another version"))
        audio.save()
        assert _findings(scanner.scan(tmp_path)[0]) == {"has-lyrics"}


def test_adjacent_lyrics_refresh_independently_of_audio(tmp_path, monkeypatch):
    path = _album(tmp_path)
    release = _release()
    release["medium-list"][0]["track-list"][0]["recording"]["work-relation-list"] = [
        _performance("eng")
    ]
    activity_store.store_release(release["id"], mb_cache._key(mb_lookup.RELEASE_INCLUDES), release)
    cache: scanner.AlbumCache = {}

    def scan():
        return _findings(scanner.scan(tmp_path, album_cache=cache)[0])

    assert scan() == {"likely-missing-lyrics"}
    monkeypatch.setattr(formats, "read_scan_fields", lambda _: pytest.fail("reopened audio"))
    external = path.with_suffix(".LRC")
    external.write_text(LRC)
    assert scan() == {"has-lyrics", "can-upgrade-lyrics"}
    external.write_text(ELRC)
    assert scan() == {"has-lyrics"}
    external.write_text("[Instrumental]")
    assert not scan()
    external.write_bytes(b"\x80")
    assert not scan()
    external.unlink()
    assert scan() == {"likely-missing-lyrics"}


def test_library_menu_counts_and_selects_without_lookups(client, cfg, monkeypatch):  # noqa: F811
    calls = []
    monkeypatch.setattr(mb_lookup, "fetch_release", lambda mbid: calls.append(mbid))
    for name, text in [("Plain", "One line"), ("Timed", ELRC), ("Empty", ""), ("Unknown", "")]:
        folder = _make_tagged_album(
            cfg, name, mbid=name, tagged_at=datetime.now(UTC), release_track_id="rt-001"
        )
        audio = MP4(folder / "01 Track.m4a")
        audio["©ART"], audio["©nam"], audio["©lyr"] = ["Artist"], [name], [text]
        audio.save()
    release = _release(mbid="Empty")
    release["medium-list"][0]["track-list"][0]["recording"]["work-relation-list"] = [
        _performance("eng")
    ]
    activity_store.store_release("Empty", mb_cache._key(mb_lookup.RELEASE_INCLUDES), release)
    for slug, names in [
        ("has-lyrics", {"Plain", "Timed"}),
        ("can-upgrade-lyrics", {"Plain"}),
        ("likely-missing-lyrics", {"Empty"}),
    ]:
        page = BeautifulSoup(client.get("/library?filter=" + slug).text, "html.parser")
        assert {el["id"] for el in page.select('[id^="lib-"]')} == {"lib-" + n for n in names}
        assert [
            el.text.strip() for el in page.select("#library-lyrics-menu .library-update-count")
        ] == ["2", "1", "1"]
    assert not calls
