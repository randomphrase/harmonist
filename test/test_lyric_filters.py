"""Library lyrics findings come from the scan and a stored release (#1301)."""

import shutil
from datetime import UTC, datetime

import httpx
import pytest
from bs4 import BeautifulSoup
from mutagen import File
from mutagen.id3 import USLT
from mutagen.mp4 import MP4

from harmonist import (
    activity_store,
    contributions,
    formats,
    lyrics,
    mb_cache,
    mb_lookup,
    scanner,
    sidecar,
)
from harmonist.formats.m4a import ATOM_MB_TRACK_ID
from harmonist.models import Sidecar
from harmonist.web.main import _library_filters
from test.test_formats import FIXTURES, FIXTURES_DIR, _tagset
from test.test_gardener import _release
from test.test_lrclib import _html, _provider, _record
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
    "relations,expected,no_lyrics",
    [
        ([_performance("eng")], True, None),
        ([_performance(credit="lyricist")], True, None),
        ([_performance(credit="librettist")], True, None),
        ([{"type": "performance", "work": {"id": "w", "languages": ["fra"]}}], True, None),
        ([_performance("zxx")], False, "work"),
        ([{"type": "performance", "work": {"id": "w", "languages": ["zxx"]}}], False, "w"),
        ([{"type": "performance", "work": {"id": "w", "languages": ["zxx", "eng"]}}], False, None),
        ([_performance("eng", instrumental=True)], False, None),
        ([_performance("zxx", credit="lyricist")], False, None),
        ([_performance("eng"), _performance("zxx")], False, None),
        ([_performance("und", credit="writer")], False, None),
        ([], False, None),
    ],
)
def test_work_evidence_distinguishes_a_likely_gap_from_no_lyrics(
    tmp_path, relations, expected, no_lyrics
):
    _album(tmp_path)
    album = scanner.scan(tmp_path)[0]
    release = _release()
    release["medium-list"][0]["track-list"][0]["recording"]["work-relation-list"] = relations
    observed = contributions.observe(album, release, None)
    assert _findings(observed) == ({"likely-missing-lyrics"} if expected else set())
    assert lyrics.read_album(observed)[0].no_lyrics_work == no_lyrics


@pytest.mark.parametrize(
    "relations,expected",
    [
        ([_performance("eng")], ("eng",)),
        ([{"type": "performance", "work": {"id": "w", "languages": ["jpn"]}}], ("jpn",)),
        (
            [{"type": "performance", "work": {"id": "w", "language": "fra", "languages": ["eng"]}}],
            ("und",),
        ),
        (
            [{"type": "performance", "work": {"id": "w", "languages": ["fra", "eng"]}}],
            ("eng", "fra"),
        ),
        ([_performance("eng"), _performance("fra")], ("und",)),
        ([_performance("eng", instrumental=True)], ("und",)),
        ([_performance(credit="lyricist")], ("und",)),
        ([_performance("zxx")], ("und",)),
        ([_performance("qaa")], ("art",)),
        ([_performance("mul")], ("mul",)),
        ([{"type": "performance", "work": {"id": "w", "languages": ["mul"]}}], ("mul",)),
    ],
)
def test_next_languages_need_one_unambiguous_work(tmp_path, relations, expected):
    _album(tmp_path)
    album = scanner.scan(tmp_path)[0]
    release = _release()
    recording = release["medium-list"][0]["track-list"][0]["recording"]
    recording["work-relation-list"] = relations

    def default():
        return lyrics.read_album(contributions.observe(album, release, None))[0].next_languages

    assert default() == expected
    recording["id"] = "other"
    assert default() == ("und",)


@pytest.mark.parametrize(
    "tag,work,expected",
    [
        ("fra", ["eng", "jpn"], ["fra"]),
        ("FRE", ["eng", "jpn"], ["fra"]),
        ("XXX", ["fra", "eng"], ["eng", "fra"]),
        ("und", ["eng", "zxx"], ["und"]),
        ("und", ["eng", "qaa"], ["art", "eng"]),
        ("und", ["eng", "qab"], ["und"]),
        ("und", ["mul"], ["mul"]),
        ("und", ["eng"], ["und"]),
        ("art", ["eng", "jpn"], ["art"]),
        ("mul", ["mul"], ["mul"]),
        ("mul", ["fra", "eng"], ["eng", "fra"]),
    ],
)
def test_next_language_prefers_embedded_words_to_cached_work(
    client,  # noqa: F811
    cfg,  # noqa: F811
    monkeypatch,
    tag,
    work,
    expected,
):
    path = _album(cfg.paths.music_dir, fixture="sine.mp3")
    audio = File(path)
    audio.tags.add(USLT(encoding=3, lang=tag, desc="Translation", text="Local text"))
    audio.save()
    release = _release()
    recording = release["medium-list"][0]["track-list"][0]["recording"]
    recording["work-relation-list"] = [_performance("mul")]
    recording["work-relation-list"][0]["work"]["languages"] = work
    activity_store.store_release(release["id"], mb_cache._key(mb_lookup.RELEASE_INCLUDES), release)
    monkeypatch.setattr(mb_lookup, "fetch_release", lambda _: pytest.fail("unexpected MB lookup"))
    _provider(client, lambda _: httpx.Response(200, json=[_record(9, timed=True)]))
    url = "/album/rel-aaa/lyrics"
    key = _html(client.get(url)).select_one('input[name="track"]')["value"]
    page = _html(client.post(url, data={"track": key}))
    pills = page.select("[data-next] [data-lyric-language] [data-code]")
    assert [pill["data-code"] for pill in pills] == expected
    assert not page.select("[data-lyric-panel] [data-lyric-language]")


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


def test_only_no_lyrics_works_without_local_lyrics_skip_search(client, cfg, monkeypatch):  # noqa: F811
    path = _album(cfg.paths.music_dir)
    release = _release()
    recording = release["medium-list"][0]["track-list"][0]["recording"]
    recording["work-relation-list"] = [_performance("zxx")]
    activity_store.store_release(release["id"], mb_cache._key(mb_lookup.RELEASE_INCLUDES), release)
    monkeypatch.setattr(mb_lookup, "fetch_release", lambda _: pytest.fail("unexpected MB lookup"))
    _provider(client, lambda _: pytest.fail("unexpected lyrics search"))

    def compare():
        return _html(client.get("/library/rel-aaa/compare"))

    summary = compare()
    assert (
        summary.select_one("#lyrics-digest").get_text(strip=True) == "All tracks marked “No lyrics”"
    )
    assert summary.select_one("#lyrics-local a.mbid")["href"] == "https://musicbrainz.org/work/work"
    assert not summary.select("#lyrics-local form")
    assert not _html(client.get("/album/rel-aaa/lyrics")).select("form")

    adjacent = path.with_suffix(".lrc")
    adjacent.write_text(LRC)
    assert "1 track · 1 synced" in compare().select_one("#lyrics-digest").text
    adjacent.write_bytes(b"\xff")
    assert "couldn’t be read" in compare().select_one("#lyrics-digest[data-finding]").text
    adjacent.unlink()
    audio = MP4(path)
    audio["----:com.apple.iTunes:LANGUAGE"] = [b"eng"]
    audio.save()
    assert "Find lyrics" in compare().select_one("#lyrics-local").text
    audio["----:com.apple.iTunes:LANGUAGE"] = [b"zxx"]
    audio.save()
    assert not compare().select("#lyrics-local form")
    audio["©lyr"] = ["Local words"]
    audio.save()
    local = compare()
    assert local.select_one("#lyrics-digest").get_text(strip=True) == "1 track"
    assert "Find lyrics" in local.select_one("#lyrics-local").text


def test_no_lyrics_work_in_summary_search_and_cancel(client, cfg, monkeypatch):  # noqa: F811
    path = _album(cfg.paths.music_dir)
    # A second track without a known work keeps the whole album searchable.
    second = path.with_name("two.m4a")
    shutil.copyfile(path, second)
    formats.write_tags(
        second,
        _tagset(mb_album_id="rel-aaa", mb_release_track_id="rt-002", mb_track_id="rec-002"),
        None,
    )
    release = _release(tracks=2)
    recording = release["medium-list"][0]["track-list"][0]["recording"]
    recording["work-relation-list"] = [_performance("zxx")]
    activity_store.store_release(release["id"], mb_cache._key(mb_lookup.RELEASE_INCLUDES), release)
    monkeypatch.setattr(mb_lookup, "fetch_release", lambda _: pytest.fail("unexpected MB lookup"))
    candidate = _record(9, timed=True) | {
        "trackName": "Title",
        "artistName": "Artist",
        "duration": 1,
    }
    _provider(client, lambda _: httpx.Response(200, json=[candidate]))
    url = "/album/rel-aaa/lyrics"
    before = path.read_bytes()

    def check(section):
        current = section.select_one("[data-current]")
        assert current is not None
        assert "No local lyrics" not in current.text
        link = current.select_one("a.mbid")
        assert link.get_text(strip=True) == "No lyrics ↗"
        assert "MusicBrainz" in link["aria-label"]
        assert link["href"] == "https://musicbrainz.org/work/work"
        assert not current.select("[data-read]")
        assert not current.select(".art-row__art--none")

    summary = _html(client.get("/library/rel-aaa/compare")).select_one("#lyrics-local")
    check(summary)
    assert len(summary.select('input[name="track"]')) == 2
    key = summary.select_one('input[name="track"]')["value"]
    editor = _html(client.post(url, data={"track": key}))
    check(editor.select_one("#lyrics-pick"))
    assert editor.select_one('li[data-mark] + li[data-version="9"][inert]')
    assert editor.select_one('button[data-step="1"]')  # One result plus No lyrics.
    assert editor.select_one("[data-choose]:not([disabled])")
    assert editor.select_one("li[data-mark][data-picked][data-suggested]:not([inert])")
    assert not editor.select("[data-version][data-picked]")
    _provider(client, lambda _: httpx.Response(200, json=[]))
    assert _html(client.post(url, data={"track": key})).select_one("[data-mark][data-suggested]")
    check(_html(client.get(url)))
    assert path.read_bytes() == before

    # Local words and read errors remain visible even when the work disagrees.
    adjacent = path.with_suffix(".lrc")
    adjacent.write_text(LRC)
    local = _html(client.get(url))
    assert "Private words" in local.text and not local.select("[data-current] a.mbid")
    editor = _html(client.post(url, data={"track": key}))
    assert editor.select_one("[data-mark]:not([inert])")
    assert not editor.select("[data-picked]")
    adjacent.write_bytes(b"\xff")
    error = _html(client.get(url))
    assert "Couldn’t read" in error.text and not error.select("[data-current] a.mbid")
    adjacent.unlink()
    # Even an unambiguous wordless work can't queue removal of local tags.
    for tag, value in [("©lyr", "Instrumental"), ("----:com.apple.iTunes:LANGUAGE", b"eng")]:
        audio = MP4(path)
        audio[tag] = [value]
        audio.save()
        current_key = _html(client.get(url)).select_one('input[name="track"]')["value"]
        _provider(client, lambda _: httpx.Response(200, json=[candidate]))
        editor = _html(client.post(url, data={"track": current_key}))
        assert editor.select_one("[data-mark][inert]")
        assert not editor.select("[data-picked]")
        del audio[tag]
        audio.save()
    audio = MP4(path)
    audio[ATOM_MB_TRACK_ID] = [b"another-recording"]
    audio.save()
    assert not _html(client.get(url)).select("[data-current] a.mbid")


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
        ] == ["2", "1", "1", "0"]
    assert not calls
