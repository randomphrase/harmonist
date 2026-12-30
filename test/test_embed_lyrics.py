"""Embedded lyrics have their own reviewed write and file-scoped Undo."""

import hashlib
import json
import shutil
from dataclasses import replace

import httpx
import pytest
from mutagen import File
from mutagen.id3 import SYLT, TLAN, USLT
from mutagen.mp4 import MP4, AtomDataType, MP4FreeForm

from harmonist import activity, activity_store, formats, sidecar
from harmonist.formats.lyrics import Local
from harmonist.formats.m4a import ATOM_MB_RELEASE_TRACK_ID
from harmonist.models import LyricSource, LyricVersion, TrackLyrics
from test.helpers import finish_writes, finished_message
from test.test_formats import FIXTURES_DIR, _tagset
from test.test_lrclib import _album, _apply, _html, _keys, _provider
from test.test_web import cfg, client  # noqa: F401

TIMED = "[offset:-100]\n[00:01.00]<00:01.00>Rain <00:01.40>falls"
PLAIN = "À la fenêtre\nAnother line"
LANGUAGE = "----:com.apple.iTunes:LANGUAGE"
LYRICSFILE = """version: '1.0'
lines:
  - start_ms: 67234
    end_ms: 69000
    text: Go on
    words:
      - {start_ms: 67234, text: 'Go '}
      - {start_ms: 68009, text: on}
  - {start_ms: 70520, text: Encore!}
"""
ENHANCED = "[01:07.234]<01:07.234>Go <01:08.009>on<01:09.000>\n[01:10.520]Encore!"


def _choices(browser, config, texts=(TIMED, PLAIN), *, record_ids=(7, 8)):
    folder, url = _album(config)
    replies = dict(zip(record_ids, texts, strict=True))
    calls = []

    def respond(request):
        record = int(request.url.path.rsplit("/", 1)[-1])
        calls.append(record)
        return httpx.Response(
            200,
            json={
                "id": record,
                "instrumental": False,
                "syncedLyrics": replies[record] if record == 7 else None,
                "plainLyrics": "Without timestamps" if record == 7 else replies[record],
            },
        )

    _provider(browser, respond)
    keys = _keys(browser, url)[:2]
    changes = [
        {
            "track": key,
            "pick": record,
            "seen": {str(record): hashlib.sha256(text.encode()).hexdigest()},
        }
        for key, record, text in zip(keys, record_ids, texts, strict=True)
    ]
    return folder, url, {"changes": json.dumps(changes)}, calls, replies


def _post(browser, url, data):
    response = browser.post(url, data=data)
    assert response.status_code == 200
    finish_writes(browser.app)
    return response


def _undo(page):
    button = page.select_one('.album-history button[aria-label="Undo this lyrics change"]')
    assert button is not None
    assert not page.select_one('.album-history button[hx-post^="/tags/restore/"]')
    return button["hx-post"], json.loads(button["hx-vals"])


def test_word_sync_preview_apply_and_undo_share_one_version(client, cfg):  # noqa: F811
    folder, url = _album(cfg)
    second = folder / "02 Track.m4a"
    # The provider's two transcriptions can even break the lines differently.
    record = {
        "id": 7,
        "instrumental": False,
        "hasWordSync": True,
        "lyricsfile": LYRICSFILE,
        "syncedLyrics": "[01:07.23]Go on, encore!",
        "plainLyrics": "Go on, encore!",
    }
    _provider(client, lambda request: httpx.Response(200, json=record))
    key = _keys(client, url)[1]
    preview = _html(client.post(url + "/7", data={"track": key}))
    assert preview.select_one("[data-full]").text == "Go on\nEncore!"
    seen = preview.select_one("[data-digest]")["data-digest"]
    assert seen == hashlib.sha256(ENHANCED.encode()).hexdigest()
    apply = {"changes": json.dumps([{"track": key, "pick": 7, "seen": {"7": seen}}])}
    record["lyricsfile"] = LYRICSFILE.replace("68009", "68010")
    assert "changed since the preview" in _post(client, url + "/apply", apply).text
    assert MP4(second)["©lyr"] == ["My private words"]
    record["lyricsfile"] = LYRICSFILE
    _post(client, url + "/apply", apply)
    assert MP4(second)["©lyr"] == [ENHANCED]
    assert formats.read_tags(second).lyrics[0].timing == "Word-synced"
    history = _html(client.get(url.removesuffix("/lyrics")))
    assert history.select_one(".album-history .tag-changes__after").text == "Word-synced"
    _post(client, *_undo(history))
    assert MP4(second)["©lyr"] == ["My private words"]


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "version: [private",
        "version: '1.0'\nlines: &lines [*lines]",
        "version: '1.0'\nlines: " + "[" * 1000 + "]" * 1000,
        LYRICSFILE.replace("68009", "-1"),
        LYRICSFILE.replace("Go on", "private"),
        LYRICSFILE.replace("1.0", "9.0"),
    ],
)
def test_bad_word_timings_show_the_actual_fallback(client, cfg, bad, caplog):  # noqa: F811
    _, url = _album(cfg)
    record = {
        "id": 7,
        "instrumental": False,
        "hasWordSync": True,
        "lyricsfile": bad,
        "syncedLyrics": "[00:01]Line fallback",
        "plainLyrics": "Other",
    }
    _provider(client, lambda request: httpx.Response(200, json=record))
    preview = _html(client.post(url + "/7", data={"track": _keys(client, url)[0]}))
    assert preview.select_one("[data-full]").text == "Line fallback"
    assert preview.select_one("[data-digest]")["data-preview-timing"] == "Line-synced"
    assert "LRCLIB #7" in caplog.text
    assert "private" not in caplog.text


def test_lyrics_history_groups_uniform_changes_and_folds_mixed_ones(client, cfg):  # noqa: F811
    folder, url, _, _, _ = _choices(client, cfg)
    for number in range(1, 7):
        path = folder / f"0{number} Track.m4a"
        if not path.exists():
            shutil.copyfile(folder / "01 Track.m4a", path)
        audio = MP4(path)
        audio["trkn"] = [(number, 6)]
        audio["©nam"] = [f"Track {number}"]
        audio[ATOM_MB_RELEASE_TRACK_ID] = [f"rt-{number}".encode()]
        audio.save()

    def update(record):
        picks = [{"track": key, "pick": record} for key in _keys(client, url)]
        assert len(picks) == 6
        _post(client, url + "/apply", {"changes": json.dumps(picks)})
        return _html(client.get(url.removesuffix("/lyrics"))).select_one(
            ".album-history .tag-changes"
        )

    mixed = update(7)
    assert mixed.select_one("dt").text == "Lyrics"
    assert [n.text for n in mixed.select(".tag-changes__num")] == list("123456")
    assert mixed.select_one(".tag-changes__num")["title"] == "01 Track.m4a"
    assert mixed.select(".tag-changes__before")[1].text == "Plain text"
    assert mixed.select_one("summary").text == "and 3 more tracks"
    assert len(mixed.select(".tag-changes__more .tag-changes__line")) == 3
    uniform = update(8)
    assert [n.text for n in uniform.select(".tag-changes__before")] == ["Word-synced"]
    assert [n.text for n in uniform.select(".tag-changes__after")] == ["Plain text"]
    assert uniform.select_one(".tag-changes__reach").text == "6 tracks"


def test_mark_no_lyrics_then_override_and_undo_both(client, cfg):  # noqa: F811
    folder, url, _, calls, _ = _choices(client, cfg)
    first = folder / "01 Track.m4a"
    original = sidecar.sidecar_path(folder).read_bytes()
    album = url.removesuffix("/lyrics")

    def pick(value):
        return {"changes": json.dumps([{"track": _keys(client, url)[0], "pick": value}])}

    mark = pick("no-lyrics")
    _post(client, url + "/apply", mark)
    assert MP4(first)[LANGUAGE] == [b"zxx"]
    assert "©lyr" not in MP4(first)
    assert not calls
    assert sidecar.sidecar_path(folder).read_bytes() == original
    current = _html(client.get(url)).select_one("[data-current]")
    assert "No lyrics" in current.text and "Embedded" in current.text
    assert "No linguistic content" in current.text and "zxx" not in current.text
    assert not current.select("[data-read]")
    history = _html(client.get(album))
    assert "No lyrics" in history.select_one(".album-history").text
    undo_marker = _undo(history)
    stale = _post(client, url + "/apply", mark)
    assert "album-write-accepted" not in stale.headers.get("HX-Trigger", "")
    _post(client, url + "/apply", pick(7))
    assert MP4(first)["©lyr"] == [TIMED] and LANGUAGE not in MP4(first)
    _post(client, *_undo(_html(client.get(album))))
    assert MP4(first)[LANGUAGE] == [b"zxx"] and "©lyr" not in MP4(first)
    _post(client, *undo_marker)
    assert LANGUAGE not in MP4(first) and "©lyr" not in MP4(first)
    assert calls == [7]


def test_manual_no_lyrics_replaces_reviewed_tags_and_undo_restores_them(client, cfg):  # noqa: F811
    folder, url, _, calls, _ = _choices(client, cfg)
    first, second, third, _ = sorted(folder.glob("*.m4a"))
    audio = MP4(first)
    audio[LANGUAGE] = [MP4FreeForm(b"fra", dataformat=AtomDataType.IMPLICIT), b"eng"]
    audio["©lyr"] = [TIMED]
    audio.save()
    original = MP4(first)[LANGUAGE]
    adjacent = third.with_suffix(".lrc")
    words = adjacent.read_bytes()
    album = url.removesuffix("/lyrics")

    def mark():
        edits = [{"track": key, "pick": "no-lyrics"} for key in _keys(client, url)]
        _post(client, url + "/apply", {"changes": json.dumps(edits)})

    mark()
    for path in (first, second, third):
        assert MP4(path)[LANGUAGE] == [b"zxx"]
        assert "©lyr" not in MP4(path)
    current = _html(client.get(url)).select("[data-current]")
    assert all("No linguistic content" in row.text for row in current[:3])
    assert current[2].select_one("[data-read]")  # Neighbouring words remain available.
    assert adjacent.read_bytes() == words
    events = activity_store.album_history("rel-lyrics")
    mark()
    assert activity_store.album_history("rel-lyrics") == events
    _post(client, *_undo(_html(client.get(album))))
    assert MP4(first)[LANGUAGE] == original
    assert MP4(first)["©lyr"] == [TIMED]
    assert MP4(second)["©lyr"] == ["My private words"] and LANGUAGE not in MP4(second)
    assert LANGUAGE not in MP4(third) and adjacent.read_bytes() == words
    _post(client, *_undo(_html(client.get(album))))
    assert MP4(first)[LANGUAGE] == [b"zxx"] and "©lyr" not in MP4(first)
    assert not calls


def test_no_lyrics_rechecks_the_reviewed_language_and_words(client, cfg):  # noqa: F811
    folder, url, _, calls, _ = _choices(client, cfg)
    first = folder / "01 Track.m4a"
    audio = MP4(first)
    audio[LANGUAGE] = [b"fra"]
    audio["©lyr"] = [TIMED]
    audio.save()
    for tag, new in [(LANGUAGE, [b"fra", b"eng"]), ("©lyr", [TIMED.replace("01.40", "01.50")])]:
        key = _keys(client, url)[0]
        audio[tag] = new
        audio.save()
        before = first.read_bytes()
        data = {"changes": json.dumps([{"track": key, "pick": "no-lyrics"}])}
        refused = _post(client, url + "/apply", data)
        assert refused.headers["HX-Retarget"] == "#lyrics-apply-error"
        assert first.read_bytes() == before
    assert not calls
    key = _keys(client, url)[0]
    _post(client, url + "/apply", {"changes": json.dumps([{"track": key, "pick": 7}])})
    assert MP4(first)[LANGUAGE] == [b"fra", b"eng"]


def test_undo_never_replaces_a_later_language_with_zxx(client, cfg):  # noqa: F811
    folder, url, data, _, _ = _choices(client, cfg)
    first, second, *_ = sorted(folder.glob("*.m4a"))
    audio = MP4(first)
    audio[LANGUAGE] = [b"zxx"]
    audio.save()
    edits = json.loads(data["changes"])
    edits[0]["track"] = _keys(client, url)[0]
    _post(client, url + "/apply", {"changes": json.dumps(edits)})
    assert LANGUAGE not in MP4(first)
    undo = _undo(_html(client.get(url.removesuffix("/lyrics"))))
    for path in (first, second):
        audio = MP4(path)
        audio[LANGUAGE] = [b"fra"]
        audio.save()
    _post(client, *undo)
    # Restoring the marker would overwrite the later edit. Ordinary lyrics
    # Undo has no claim on a language tag, so it should still work.
    assert MP4(first)["©lyr"] == [TIMED]
    assert MP4(second)["©lyr"] == ["My private words"]
    assert MP4(first)[LANGUAGE] == MP4(second)[LANGUAGE] == [b"fra"]


@pytest.mark.parametrize(
    "fixture", ["sine.flac", "sine.opus", "sine.m4a", "sine-aac.m4a", "sine.mp3"]
)
def test_no_lyrics_replacement_round_trips_the_original_fields(tmp_path, fixture):
    path = tmp_path / fixture
    shutil.copyfile(FIXTURES_DIR / fixture, path)
    formats.write_tags(path, _tagset(), None)
    audio = File(path)
    if path.suffix == ".mp3":
        audio.tags.add(USLT(encoding=1, lang="fra", desc="Notes", text=PLAIN))
        audio.tags.add(TLAN(encoding=1, text=["fra", "eng"]))
    elif path.suffix == ".m4a":
        audio["©lyr"] = ["Instrumental"]
        audio[LANGUAGE] = [b"fra", b"eng"]
    else:
        audio["UNSYNCEDLYRICS"] = ["Arbitrary placeholder"]
        audio["LANGUAGE"] = ["fra", "eng"]
    audio.save()
    old = formats.read_tags(path).lyric_field
    assert old is not None
    marked = old.with_no_lyrics()
    formats.write_lyrics(path, old, marked)
    current = formats.read_tags(path).lyric_field
    assert current == marked and current.text is None and current.track_language == "zxx"
    assert not formats.read_tags(path).lyrics
    formats.write_lyrics(path, marked, old)
    assert formats.read_tags(path).lyric_field == old
    restored = File(path)
    if path.suffix == ".mp3":
        assert restored["TLAN"].text == ["fra", "eng"] and restored["TLAN"].encoding == 1
    elif path.suffix == ".m4a":
        assert restored[LANGUAGE] == [b"fra", b"eng"]
    else:
        assert restored["LANGUAGE"] == ["fra", "eng"]


@pytest.mark.parametrize(
    "fixture", ["sine.flac", "sine.opus", "sine.m4a", "sine-aac.m4a", "sine.mp3"]
)
def test_no_lyrics_is_a_language_tag_only(tmp_path, fixture):
    path = tmp_path / fixture
    shutil.copyfile(FIXTURES_DIR / fixture, path)
    formats.write_tags(path, _tagset(), None)
    empty = formats.read_tags(path).lyric_field
    assert empty is not None
    marked = empty.with_no_lyrics()
    formats.write_lyrics(path, empty, marked)
    audio = File(path)
    if path.suffix == ".mp3":
        assert audio["TLAN"].text == ["zxx"]
        assert not audio.tags.getall("USLT")
    elif path.suffix == ".m4a":
        assert audio[LANGUAGE] == [b"zxx"] and "©lyr" not in audio
    else:
        assert audio["LANGUAGE"] == ["zxx"] and "LYRICS" not in audio
    assert formats.read_scan_fields(path).lyrics == Local.LABEL
    formats.write_owned(path, formats.read_owned(path))
    assert formats.read_tags(path).lyric_field == marked
    formats.write_lyrics(path, marked, empty)
    assert formats.read_tags(path).lyric_field == empty
    assert formats.read_scan_fields(path).lyrics == Local.EMPTY


def test_embed_and_undo_follow_release_tracks_and_keep_other_edits(client, cfg):  # noqa: F811
    folder, url, data, calls, _ = _choices(client, cfg)
    first, second, third, _ = sorted(folder.glob("*.m4a"))
    original = sidecar.sidecar_path(folder).read_bytes()
    other = third.with_suffix(".lrc").read_bytes()
    assert not calls
    response = _post(client, url + "/apply", data)
    assert "album-write-accepted" in response.headers["HX-Trigger"]
    assert calls == [7, 8]
    assert MP4(first)["©lyr"] == [TIMED]
    assert MP4(second)["©lyr"] == [PLAIN]
    assert formats.read_tags(first).lyrics[0].timing == "Word-synced"
    sources = json.loads(sidecar.sidecar_path(folder).read_text())["lrclib"]
    assert sources == {
        track: {
            "source": {
                "record_id": record,
                "digest": hashlib.sha256(text.encode()).hexdigest(),
                "release": "rel-lyrics",
            }
        }
        for track, record, text in [("rt-1", 7, TIMED), ("rt-2", 8, PLAIN)]
    }
    assert third.with_suffix(".lrc").read_bytes() == other
    history = _html(client.get(url.removesuffix("/lyrics")))
    assert "My private words" not in history.select_one(".album-history").text
    assert "Word-synced" in _html(client.get(url)).select_one("[data-current]").text
    undo, form = _undo(history)
    events = activity_store.album_history("rel-lyrics")
    writes = [e for e in events if e.message.startswith("lyrics.track ")]
    assert len(writes) == 2
    assert writes[0].action_id and all(e.action_id == writes[0].action_id for e in writes)
    assert any("lrclib=7" in e.message for e in writes)
    assert not any("Rain" in e.message or "private words" in e.message for e in events)
    # A replay cannot re-embed a version or create more change history.
    _post(client, url + "/apply", data)
    assert calls == [7, 8]
    first = first.rename(folder / "renamed.m4a")
    audio = MP4(second)
    audio["©cmt"] = ["Independent edit"]
    audio.save()
    _post(client, undo, form)
    assert "©lyr" not in MP4(first)
    assert MP4(second)["©lyr"] == ["My private words"]
    assert MP4(second)["©cmt"] == ["Independent edit"]
    assert sidecar.sidecar_path(folder).read_bytes() == original
    assert not _html(client.get(url)).select("[data-current] a")
    _post(client, undo, form)
    events = activity_store.album_history("rel-lyrics")
    assert sum(e.message.startswith("lyrics.track ") for e in events) == 4
    assert calls == [7, 8]
    # Undoing Undo is local too, including the version removed from the renamed file.
    _post(client, *_undo(_html(client.get(url.removesuffix("/lyrics")))))
    assert MP4(first)["©lyr"] == [TIMED]
    assert MP4(second)["©lyr"] == [PLAIN]
    assert {a["href"] for a in _html(client.get(url)).select("[data-current] a")} == {
        "https://lrclib.net/tracks/7",
        "https://lrclib.net/tracks/8",
    }


def test_current_links_require_the_written_track_and_exact_embedded_field(client, cfg):  # noqa: F811
    folder, url, data, calls, _ = _choices(client, cfg)
    _post(client, url + "/apply", data)
    first, second, third, _ = sorted(folder.glob("*.m4a"))
    # Neither another track nor a neighbouring LRC inherits an embedded credit.
    audio = MP4(third)
    audio["©lyr"] = [TIMED]
    audio.save()
    first.with_suffix(".lrc").write_text(TIMED)
    # Only the timing changed, so the visible words still agree.
    audio = MP4(second)
    audio["©lyr"] = ["[00:01]" + PLAIN]
    audio.save()
    page = _html(client.get(url))
    copies = page.select("[data-current]")[0].select("[data-copy]")
    assert len(copies) == 2
    assert copies[0].select_one("a")["href"] == "https://lrclib.net/tracks/7"
    assert not copies[1].select("a")
    assert len(page.select("[data-current] a")) == 1
    assert calls == [7, 8]


def test_source_follows_sidecar_without_history_or_other_tag_dependencies(client, cfg):  # noqa: F811
    folder, url, _, calls, _ = _choices(client, cfg)
    path = folder / "01 Track.m4a"
    audio = MP4(path)
    audio["©lyr"] = [TIMED]
    audio.save()
    sc = sidecar.sidecar_path(folder)
    raw = json.loads(sc.read_text())
    source = {
        "record_id": 42,
        "release": "rel-lyrics",
        "digest": hashlib.sha256(TIMED.encode()).hexdigest(),
    }
    raw["lrclib"] = {"rt-1": {"source": source}}
    sc.write_text(json.dumps(raw))
    original = sc.read_bytes()
    for line_end in ("\n", "\r\n"):
        audio["©lyr"] = [TIMED.replace("\n", line_end)]
        audio["©cmt"] = ["Unrelated edit"]
        audio[LANGUAGE] = [b"fra"]
        audio.save()
        page = _html(client.get(url))
        assert page.select_one("[data-current] a")["href"] == "https://lrclib.net/tracks/42"
    assert sc.read_bytes() == original
    audio["©lyr"] = [TIMED.replace("01.40", "01.75")]
    audio.save()
    assert not _html(client.get(url)).select("[data-current] a")
    audio["©lyr"] = [TIMED]
    audio.save()
    source["release"] = "different-release"
    sc.write_text(json.dumps(raw))
    assert not _html(client.get(url)).select("[data-current] a")
    assert not calls


def test_existing_history_never_backfills_a_missing_source(client, cfg):  # noqa: F811
    folder, url, data, calls, _ = _choices(client, cfg)
    original = sidecar.sidecar_path(folder).read_bytes()
    _post(client, url + "/apply", data)
    sidecar.sidecar_path(folder).write_bytes(original)
    page = _html(client.get(url))
    assert "Rain falls" in page.select_one("[data-current]").text
    assert not page.select("[data-current] a")
    assert sidecar.sidecar_path(folder).read_bytes() == original
    assert calls == [7, 8]


def test_replacement_and_no_lyrics_undo_restore_only_the_previous_source(client, cfg):  # noqa: F811
    folder, url, _, calls, _ = _choices(client, cfg)
    album = url.removesuffix("/lyrics")

    def pick(value):
        edit = {"track": _keys(client, url)[0], "pick": value}
        _post(client, url + "/apply", {"changes": json.dumps([edit])})

    def source():
        stored = json.loads(sidecar.sidecar_path(folder).read_text())
        return stored.get("lrclib", {}).get("rt-1", {}).get("source", {}).get("record_id")

    pick(7)
    assert source() == 7
    pick(8)
    assert source() == 8
    undo = _undo(_html(client.get(album)))
    pick("no-lyrics")
    assert source() is None
    _post(client, *_undo(_html(client.get(album))))
    assert source() == 8
    _post(client, *undo)
    assert source() == 7
    assert calls == [7, 8]


def test_rechecked_once_and_undo_skips_even_a_timing_only_edit(client, cfg):  # noqa: F811
    folder, url, data, calls, _ = _choices(client, cfg, (TIMED, TIMED), record_ids=(7, 7))
    _post(client, url + "/apply", data)
    assert calls == [7]
    first, second, *_ = sorted(folder.glob("*.m4a"))
    edit = TIMED.replace("01.40", "01.50")
    audio = MP4(first)
    audio["©lyr"] = [edit]
    audio.save()
    undo, form = _undo(_html(client.get(url.removesuffix("/lyrics"))))
    assert client.post(undo, data={"event_id": -1}).status_code == 404
    _post(client, undo, form)
    assert first.name in finished_message()
    assert MP4(first)["©lyr"] == [edit]
    assert MP4(second)["©lyr"] == ["My private words"]


@pytest.mark.parametrize(
    "change", ["provider", "local", "duplicate", "unavailable", "rejected", "source"]
)
def test_stale_or_unavailable_batch_changes_no_files(client, cfg, change):  # noqa: F811
    folder, url, data, calls, replies = _choices(client, cfg)
    first, second, *_ = sorted(folder.glob("*.m4a"))
    if change == "provider":
        replies[8] += " correction"
    elif change == "unavailable":
        _provider(client, lambda request: httpx.Response(429))
    elif change == "local":
        audio = MP4(second)
        audio["©lyr"] = ["Changed since opening"]
        audio.save()
    elif change == "duplicate":
        shutil.copy(first, folder / "Another.m4a")
    else:
        saved = sidecar.read(folder)
        assert saved is not None
        choices = (
            TrackLyrics(source=LyricSource(7, "a" * 64, "rel-lyrics"))
            if change == "source"
            else TrackLyrics(rejected=(LyricVersion(7, "a" * 64),))
        )
        sidecar.write(folder, replace(saved, lrclib={"rt-1": choices}))
    before = [p.read_bytes() for p in (first, second)]
    response = _post(client, url + "/apply", data)
    assert "album-write-accepted" not in response.headers.get("HX-Trigger", "")
    assert response.headers["HX-Retarget"] == "#lyrics-apply-error"
    assert [p.read_bytes() for p in (first, second)] == before
    if change in ("local", "duplicate", "rejected", "source"):
        assert not calls


@pytest.mark.parametrize(
    "fixture", ["sine.flac", "sine.opus", "sine.m4a", "sine-aac.m4a", "sine.mp3"]
)
def test_independent_lyric_writer_round_trips_raw_text(tmp_path, fixture):
    path = tmp_path / fixture
    shutil.copyfile(FIXTURES_DIR / fixture, path)
    formats.write_tags(path, _tagset(), None)
    owned = formats.read_owned(path)
    empty = formats.read_tags(path).lyric_field
    assert empty is not None and empty.text is None
    timed = empty.with_text(TIMED)
    formats.write_lyrics(path, empty, timed)
    assert formats.read_tags(path).lyric_field == timed
    assert formats.read_tags(path).lyrics[0].timing == "Word-synced"
    formats.write_owned(path, owned)
    assert formats.read_tags(path).lyric_field == timed
    formats.write_lyrics(path, timed, empty)
    assert formats.read_tags(path).lyric_field == empty
    assert formats.read_owned(path) == owned


def test_id3_stays_in_its_language_and_refuses_ambiguous_targets(tmp_path):
    path = tmp_path / "test.mp3"
    shutil.copyfile(FIXTURES_DIR / "sine.mp3", path)
    audio = File(path)
    audio.tags.add(USLT(encoding=1, lang="fra", desc="Chanson", text=PLAIN))
    audio.save()
    old = formats.read_tags(path).lyric_field
    assert old is not None
    new = old.with_text(TIMED)
    formats.write_lyrics(path, old, new)
    assert File(path).tags["USLT:Chanson:fra"].text == TIMED
    formats.write_lyrics(path, new, old)
    assert File(path).tags["USLT:Chanson:fra"].text == PLAIN
    audio = File(path)
    audio.tags.add(USLT(encoding=3, lang="eng", desc="", text="Another language"))
    audio.save()
    assert len(formats.read_tags(path).lyric_field.copies) == 2
    with pytest.raises(ValueError):
        formats.write_lyrics(path, old, new)
    assert len(File(path).tags.getall("USLT")) == 2


def _mp3_copies(config, *, second=TIMED, description="", language="XXX"):
    folder, url = _album(config)
    path = folder / "05 Copies.mp3"
    shutil.copyfile(FIXTURES_DIR / "sine.mp3", path)
    formats.write_tags(
        path, _tagset(mb_album_id="rel-lyrics", mb_release_track_id="rt-5", track_num=5), None
    )
    audio = File(path)
    audio.tags.add(USLT(encoding=1, lang="eng", desc="", text=TIMED))
    audio.tags.add(USLT(encoding=3, lang=language, desc=description, text=second))
    audio.tags.add(TLAN(encoding=1, text=["eng", "fra"]))
    audio.save()
    return path, url


@pytest.mark.parametrize(
    "code,label",
    [("jpn", "Japanese"), ("art", "Artificial (Other)"), ("mul", "Multiple languages")],
)
def test_language_only_change_preserves_mp3_description_and_track_language(
    client,  # noqa: F811
    cfg,  # noqa: F811
    code,
    label,
):
    path, url = _mp3_copies(cfg, description="Translation", language="fra")
    audio = File(path)
    del audio.tags["USLT::eng"]
    audio.save()
    before = formats.read_tags(path).lyric_field
    _provider(
        client,
        lambda _: httpx.Response(
            200, json={"id": 7, "instrumental": False, "syncedLyrics": TIMED, "plainLyrics": None}
        ),
    )
    key = _keys(client, url)[-1]
    result = _apply(client, url, key, pick=7, languages=[code])
    assert "album-write-accepted" in result.headers["HX-Trigger"]
    audio = File(path)
    [frame] = audio.tags.getall("USLT")
    assert (frame.lang, frame.desc, frame.text) == (code, "Translation", TIMED)
    assert audio.tags["TLAN"].text == ["eng", "fra"]
    assert (
        "languages"
        not in json.loads(sidecar.sidecar_path(path.parent).read_text())["lrclib"]["rt-5"]["source"]
    )
    assert label in _html(client.get(url)).select("[data-current]")[-1].text
    _post(client, *_undo(_html(client.get(url.removesuffix("/lyrics")))))
    assert formats.read_tags(path).lyric_field == before


def test_multilingual_mp3_preserves_the_frame_and_protects_later_edits(client, cfg):  # noqa: F811
    path, url = _mp3_copies(cfg, description="Original", language="fre")
    audio = File(path)
    del audio.tags["USLT::eng"]
    audio.save()
    original = formats.read_tags(path).lyric_field
    _provider(
        client,
        lambda _: httpx.Response(
            200, json={"id": 7, "instrumental": False, "syncedLyrics": TIMED, "plainLyrics": None}
        ),
    )

    def choose(*codes):
        _apply(client, url, _keys(client, url)[-1], pick=7, languages=codes)

    def stored():
        return sidecar.read(path.parent).lrclib["rt-5"].source.languages

    def history():
        return _html(client.get(url.removesuffix("/lyrics")))

    # The picker offers French as fra. Accepting the same language should
    # leave the original ID3 code alone.
    choose("fra")
    assert formats.read_tags(path).lyric_field == original
    choose("fra", "eng")
    [frame] = File(path).tags.getall("USLT")
    assert (frame.lang, frame.desc, frame.text) == ("mul", "Original", TIMED)
    assert File(path).tags["TLAN"].text == ["eng", "fra"]
    assert stored() == ("eng", "fra")
    current = _html(client.get(url)).select("[data-current]")[-1].text
    assert "English" in current and "French" in current
    first = _undo(history())
    stamp = path.stat().st_mtime_ns
    source_stamp = sidecar.sidecar_path(path.parent).stat().st_mtime_ns
    choose("eng", "fra")
    assert sidecar.sidecar_path(path.parent).stat().st_mtime_ns == source_stamp
    assert _undo(history()) == first
    choose("eng", "jpn")
    assert path.stat().st_mtime_ns == stamp
    assert stored() == ("eng", "jpn")
    second = _undo(history())
    assert first != second
    assert "Japanese" in history().select_one(".album-history").text
    _post(client, *first)
    assert stored() == ("eng", "jpn")
    _post(client, *second)
    assert stored() == ("eng", "fra")
    _post(client, *first)
    assert formats.read_tags(path).lyric_field == original
    assert "rt-5" not in sidecar.read(path.parent).lrclib


def test_lyric_language_follows_only_the_matching_source_and_undo(client, cfg):  # noqa: F811
    folder, url, _, _, _ = _choices(client, cfg)
    first = folder / "01 Track.m4a"
    album = url.removesuffix("/lyrics")

    def choose(*codes):
        _apply(client, url, _keys(client, url)[0], pick=7, languages=codes)
        assert sidecar.read(folder).lrclib["rt-1"].source.languages == codes
        assert LANGUAGE not in MP4(first)

    choose("eng", "fra")
    assert "French" in _html(client.get(url)).select_one("[data-current]").text
    undo_first = _undo(_html(client.get(album)))
    before = first.read_bytes()
    choose("jpn")
    assert first.read_bytes() == before
    undo_second = _undo(_html(client.get(album)))
    _post(client, *undo_first)
    assert "Japanese" in _html(client.get(url)).select_one("[data-current]").text
    _post(client, *undo_second)
    assert sidecar.read(folder).lrclib["rt-1"].source.languages == ("eng", "fra")
    audio = MP4(first)
    audio["©lyr"] = ["Changed outside Harmonist"]
    audio.save()
    assert "French" not in _html(client.get(url)).select_one("[data-current]").text


def test_multiple_languages_and_named_set_are_distinct_on_m4a(client, cfg):  # noqa: F811
    folder, url, _, _, _ = _choices(client, cfg)
    path = folder / "01 Track.m4a"

    def choose(*codes):
        _apply(client, url, _keys(client, url)[0], pick=7, languages=codes)

    def languages():
        current = _html(client.get(url)).select_one("[data-current]")
        return [pill.text for pill in current.select("[data-code]")]

    choose("eng", "art")
    assert languages() == ["Artificial (Other)", "English"]
    stamp = path.stat().st_mtime_ns
    choose("mul")
    assert languages() == ["Multiple languages"]
    assert sidecar.read(folder).lrclib["rt-1"].source.languages == ("mul",)
    undo = _undo(_html(client.get(url.removesuffix("/lyrics"))))
    choose("mul")
    assert _undo(_html(client.get(url.removesuffix("/lyrics")))) == undo
    _post(client, *undo)
    assert languages() == ["Artificial (Other)", "English"]
    assert path.stat().st_mtime_ns == stamp


def test_undo_respects_clearing_the_lyric_languages(client, cfg):  # noqa: F811
    folder, url, _, _, _ = _choices(client, cfg)
    _apply(client, url, _keys(client, url)[0], pick=7, languages=["fra"])
    undo = _undo(_html(client.get(url.removesuffix("/lyrics"))))
    _apply(client, url, _keys(client, url)[0], pick=7, languages=["und"])
    _post(client, *undo)
    assert MP4(folder / "01 Track.m4a")["©lyr"] == [TIMED]
    assert not sidecar.read(folder).lrclib["rt-1"].source.languages


def test_undo_from_before_language_support_protects_a_later_choice(
    client,  # noqa: F811
    cfg,  # noqa: F811
    monkeypatch,
):
    folder, url, _, _, _ = _choices(client, cfg)
    record = activity_store.record_tag_changes

    def old_format(event, **kwargs):
        detail = kwargs["changes"]
        source = detail.pop("lyric_source", {})
        detail["lyric_record"] = source.get("record_id")
        detail["lyric_digest"] = source.get("digest")
        detail.get("lyrics", {}).pop("source_languages", None)
        detail.get("lyrics", {}).pop("frame_language", None)
        return record(event, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(activity_store, "record_tag_changes", old_format)
        _apply(client, url, _keys(client, url)[0], pick=7)
    undo = _undo(_html(client.get(url.removesuffix("/lyrics"))))
    _apply(client, url, _keys(client, url)[0], pick=7, languages=["eng", "fra"])
    _post(client, *undo)
    assert MP4(folder / "01 Track.m4a")["©lyr"] == [TIMED]
    assert sidecar.read(folder).lrclib["rt-1"].source.languages == ("eng", "fra")


@pytest.mark.parametrize(
    "pick,languages",
    [
        (7, ["zxx"]),
        (7, ["XXX"]),
        (7, ["zzz"]),
        (7, []),
        (7, ["qaa"]),
        (7, ["art", "mul"]),
        (7, ["eng", "und"]),
        (7, ["eng", "mul"]),
        (7, ["fra", "fre"]),
        (7, ["eng", "eng"]),
        ("no-lyrics", ["fra"]),
        (None, ["fra"]),
    ],
)
def test_invalid_lyric_language_refused_before_lookup(client, cfg, pick, languages):  # noqa: F811
    _, url, _, calls, _ = _choices(client, cfg)
    response = _apply(client, url, _keys(client, url)[0], pick=pick, languages=languages)
    assert response.status_code == 422 or response.headers["HX-Retarget"] == "#lyrics-apply-error"
    assert not calls


def test_replace_one_copy_keep_translation_and_remove_duplicate(client, cfg):  # noqa: F811
    path, url = _mp3_copies(cfg)
    audio = File(path)
    audio.tags.add(USLT(encoding=1, lang="fra", desc="Translation", text=PLAIN))
    audio.save()
    original = formats.read_tags(path).lyric_field
    calls = []

    def respond(request):
        calls.append(request.url.path)
        return httpx.Response(
            200,
            json={"id": 7, "instrumental": False, "syncedLyrics": ENHANCED, "plainLyrics": None},
        )

    _provider(client, respond)
    key = _keys(client, url)[-1]
    replacement = [{"copy": 1, "pick": 7, "languages": ["jpn"]}]
    result = _apply(client, url, key, replacements=replacement, remove=[3], reject=[7])
    assert "album-write-accepted" in result.headers.get("HX-Trigger", "")
    assert len(calls) == 1
    after = formats.read_tags(path).lyric_field
    assert after.copies[0] == original.copies[1]
    assert (after.copies[1].language, after.copies[1].text) == ("jpn", ENHANCED)
    assert original.track_language == after.track_language
    assert sidecar.read(path.parent).lrclib["rt-5"].rejected[0].record_id == 7
    copies = _html(client.get(url)).select("[data-current]")[-1].select("[data-copy]")
    assert not copies[0].select("a")
    assert copies[1].select_one("a")["href"].endswith("/7")
    assert "Japanese" in copies[1].text
    history = _html(client.get(url.removesuffix("/lyrics")))
    assert "Japanese" in history.select_one(".album-history").text
    _post(client, *_undo(history))
    assert formats.read_tags(path).lyric_field == original
    assert not _html(client.get(url)).select("[data-current] a")
    _post(client, *_undo(_html(client.get(url.removesuffix("/lyrics")))))
    assert formats.read_tags(path).lyric_field == after
    assert (
        _html(client.get(url)).select("[data-current]")[-1].select_one("a")["href"].endswith("/7")
    )


def test_timing_suggestion_rechecks_the_target_and_preserves_its_tags(client, cfg):  # noqa: F811
    path, url = _mp3_copies(cfg, second="Rain\nfalls", description="Original", language="fre")
    audio = File(path)
    audio.tags["USLT::eng"].text = "Different words"
    audio.save()
    original = formats.read_tags(path).lyric_field
    key = _keys(client, url)[-1]
    record = {"id": 7, "instrumental": False, "plainLyrics": None, "syncedLyrics": TIMED}
    _provider(client, lambda request: httpx.Response(200, json=record))
    digest = hashlib.sha256(TIMED.encode()).hexdigest()

    def apply(position, seen=digest):
        choice = {"copy": position, "pick": 7, "timing_upgrade": True}
        return _apply(client, url, key, replacements=[choice], seen={"7": seen} if seen else {})

    assert "HX-Retarget" in apply(1).headers
    assert "HX-Retarget" in apply(2, None).headers
    record["syncedLyrics"] = TIMED + " again"
    assert "HX-Retarget" in apply(2).headers
    record["syncedLyrics"] = TIMED
    neighbour = path.with_suffix(".lrc")
    neighbour.write_text("Added after preview")
    assert "HX-Retarget" in apply(2).headers
    neighbour.unlink()
    assert formats.read_tags(path).lyric_field == original
    assert "album-write-accepted" in apply(2).headers["HX-Trigger"]
    after = formats.read_tags(path).lyric_field
    assert after.copies[0] == original.copies[0]
    upgraded = after.copies[1]
    assert (upgraded.text, upgraded.description, upgraded.language) == (TIMED, "Original", "fre")
    assert after.track_language == original.track_language
    _post(client, *_undo(_html(client.get(url.removesuffix("/lyrics")))))
    assert formats.read_tags(path).lyric_field == original


def test_per_copy_languages_credits_and_undo_follow_positions(client, cfg):  # noqa: F811
    folder, url, _, _, _ = _choices(client, cfg, texts=(TIMED, TIMED))
    path = folder / "02 Track.m4a"
    audio = MP4(path)
    audio["©lyr"] = ["One", "Two", "Other"]
    audio.save()

    def apply(**changes):
        return _apply(client, url, _keys(client, url)[1], **changes)

    def credits():
        copies = _html(client.get(url)).select("[data-current]")[1].select("[data-copy]")
        return [
            (
                a["href"].split("/")[-1] if (a := copy.select_one("a")) else None,
                [p["data-code"] for p in copy.select("[data-code]")],
            )
            for copy in copies
        ]

    choices = [
        {"copy": 1, "pick": 7, "languages": ["fra"]},
        {"copy": 2, "pick": 8, "languages": ["eng", "jpn"]},
    ]
    apply(replacements=choices)
    assert MP4(path)["©lyr"] == [TIMED, TIMED, "Other"]
    expected = [("7", ["fra"]), ("8", ["eng", "jpn"]), (None, [])]
    assert credits() == expected
    stamp = path.stat().st_mtime_ns
    saved = sidecar.sidecar_path(folder).stat().st_mtime_ns
    apply(replacements=choices)
    assert (path.stat().st_mtime_ns, sidecar.sidecar_path(folder).stat().st_mtime_ns) == (
        stamp,
        saved,
    )
    undo = _undo(_html(client.get(url.removesuffix("/lyrics"))))
    apply(replacements=[{"copy": 2, "pick": 8, "languages": ["spa"]}])
    assert path.stat().st_mtime_ns == stamp
    _post(client, *undo)
    assert credits() == [expected[0], ("8", ["spa"]), expected[2]]
    _post(client, *_undo(_html(client.get(url.removesuffix("/lyrics")))))
    assert credits() == expected
    apply(remove=[1])
    assert credits() == expected[1:]
    _post(client, *_undo(_html(client.get(url.removesuffix("/lyrics")))))
    assert credits() == expected
    _post(client, *undo)
    assert MP4(path)["©lyr"] == ["One", "Two", "Other"]
    assert "rt-2" not in sidecar.read(folder).lrclib


def test_copy_replacement_requires_the_reviewed_set_and_version(client, cfg):  # noqa: F811
    folder, url, _, calls, _ = _choices(client, cfg)
    path = folder / "02 Track.m4a"
    audio = MP4(path)
    audio["©lyr"] = ["One", "Two"]
    audio.save()
    key = _keys(client, url)[1]
    choices = [{"copy": 1, "pick": 7}]
    stale = _apply(client, url, key, replacements=choices, seen={"7": "0" * 64})
    assert "changed since the preview" in stale.text
    assert MP4(path)["©lyr"] == ["One", "Two"]
    audio["©lyr"] = ["One", "Two changed"]
    audio.save()
    stale = _apply(client, url, key, replacements=choices)
    assert stale.headers.get("HX-Retarget") == "#lyrics-apply-error"
    assert MP4(path)["©lyr"] == ["One", "Two changed"]
    assert calls == [7]
    assert not sidecar.read(folder).lrclib


def test_copy_replacement_can_be_undone_after_sidecar_failure(client, cfg, monkeypatch):  # noqa: F811
    folder, url, _, _, _ = _choices(client, cfg)
    path = folder / "02 Track.m4a"
    audio = MP4(path)
    audio["©lyr"] = ["One", "Two"]
    audio.save()
    key = _keys(client, url)[1]

    def fail_save(*args):
        raise OSError("Sidecar unavailable")

    with monkeypatch.context() as m:
        m.setattr(sidecar, "write", fail_save)
        _apply(client, url, key, replacements=[{"copy": 1, "pick": 7}])
    assert MP4(path)["©lyr"] == [TIMED, "Two"]
    assert not sidecar.read(folder).lrclib
    _post(client, *_undo(_html(client.get(url.removesuffix("/lyrics")))))
    assert MP4(path)["©lyr"] == ["One", "Two"]


def test_copy_replacement_rejects_conflicts_before_lookup(client, cfg):  # noqa: F811
    path, url = _mp3_copies(cfg, language="fra")
    before = path.read_bytes()
    _provider(client, lambda _: pytest.fail("Conflicting copies need no provider request"))
    key = _keys(client, url)[-1]
    choice = {"copy": 1, "pick": 7, "languages": ["eng"]}
    invalid: list[dict[str, object]] = [
        {"replacements": [choice, choice]},
        {"replacements": [choice], "remove": [1]},
        {"replacements": [choice], "pick": 7},
        {"replacements": [choice | {"copy": 3}]},
        {"replacements": [choice | {"languages": ["und", "fra"]}]},
        {"replacements": [choice | {"languages": ["fra"]}]},
    ]
    for edit in invalid:
        result = _apply(client, url, key, **edit)
        assert result.headers.get("HX-Retarget") == "#lyrics-apply-error"
    assert path.read_bytes() == before


@pytest.mark.parametrize("fixture", ["sine.flac", "sine.opus"])
def test_upgrade_one_unsynced_copy_preserves_vorbis_order_and_undo(client, cfg, fixture):  # noqa: F811
    folder, url, _, _, _ = _choices(client, cfg)
    path = folder / fixture
    shutil.copyfile(FIXTURES_DIR / fixture, path)
    formats.write_tags(
        path, _tagset(mb_album_id="rel-lyrics", mb_release_track_id="rt-5", track_num=5), None
    )
    audio = File(path)
    audio["LYRICS"] = ["Other"]
    audio["UNSYNCEDLYRICS"] = ["Keep me", "Upgrade me"]
    audio.save()
    original = formats.read_tags(path).lyric_field
    _apply(
        client,
        url,
        _keys(client, url)[-1],
        replacements=[{"copy": 3, "pick": 7, "languages": ["ita"]}],
    )
    assert File(path)["LYRICS"] == ["Other", TIMED]
    assert File(path)["UNSYNCEDLYRICS"] == ["Keep me"]
    _post(client, *_undo(_html(client.get(url.removesuffix("/lyrics")))))
    assert formats.read_tags(path).lyric_field == original


def test_identical_xxx_is_suggested_even_without_lrclib_results(client, cfg):  # noqa: F811
    path, url = _mp3_copies(cfg)
    before = formats.read_tags(path).lyric_field
    _provider(client, lambda request: httpx.Response(200, json=[]))
    key = _keys(client, url)[-1]
    editor = _html(client.post(url, data={"track": key}))
    assert len(editor.select("[data-remove-copy]")) == 2
    [suggestion] = editor.select("[data-remove-copy][data-suggested]")
    assert "XXX" in suggestion["aria-label"]
    assert "Duplicate" in editor.text
    assert formats.read_tags(path).lyric_field == before
    _provider(client, lambda _: pytest.fail("Removing a copy must stay local"))
    removed = int(suggestion["data-remove-copy"])
    response = _apply(client, url, key, remove=[removed])
    assert "album-write-accepted" in response.headers["HX-Trigger"]
    audio = File(path)
    [left] = audio.tags.getall("USLT")
    assert (left.lang, left.text, left.encoding) == ("eng", TIMED, 1)
    assert audio.tags["TLAN"].text == ["eng", "fra"]
    assert "HX-Retarget" in _apply(client, url, key, remove=[removed]).headers
    events = activity_store.album_history("rel-lyrics")
    [removal] = [e for e in events if e.message.startswith("lyrics.remove ")]
    assert f"copies={removed}" in removal.message
    assert not any("Rain" in e.message for e in events)
    history = _html(client.get(url.removesuffix("/lyrics")))
    assert "2 copies" in history.select_one(".album-history").text
    _post(client, *_undo(history))
    assert formats.read_tags(path).lyric_field == before


@pytest.mark.parametrize("remove", [1, 2])
def test_removing_a_copy_keeps_the_credit_with_its_words(client, cfg, remove):  # noqa: F811
    folder, url = _album(cfg)
    path = folder / "02 Track.m4a"
    audio = MP4(path)
    audio["©lyr"] = [PLAIN, TIMED]
    audio.save()
    source = LyricSource(7, hashlib.sha256(TIMED.encode()).hexdigest(), "rel-lyrics")
    sc = sidecar.read(folder)
    assert sc is not None
    sidecar.write(folder, replace(sc, lrclib={"rt-2": TrackLyrics(source=source)}))
    _provider(client, lambda _: pytest.fail("Checking provenance must stay local"))

    def credits():
        copies = _html(client.get(url)).select("[data-current]")[1].select("[data-copy]")
        return [bool(copy.select_one('a[href="https://lrclib.net/tracks/7"]')) for copy in copies]

    assert credits() == [False, True]
    _apply(client, url, _keys(client, url)[1], remove=[remove])
    assert credits() == [remove == 1]
    assert sidecar.read(folder).lrclib.get("rt-2", TrackLyrics()).source == (
        source if remove == 1 else None
    )
    _post(client, *_undo(_html(client.get(url.removesuffix("/lyrics")))))
    assert MP4(path)["©lyr"] == [PLAIN, TIMED]
    assert credits() == [False, True]
    assert sidecar.read(folder).lrclib["rt-2"].source == source


@pytest.mark.parametrize(
    "changes",
    [
        {"second": TIMED.replace("01.40", "01.41")},
        {"second": TIMED + "\nExtra verse"},
        {"description": "Translation"},
        {"language": "fra"},
    ],
)
def test_distinct_id3_copies_require_manual_removal(client, cfg, changes):  # noqa: F811
    path, url = _mp3_copies(cfg, **changes)
    _provider(client, lambda _: httpx.Response(200, json=[]))
    key = _keys(client, url)[-1]
    editor = _html(client.post(url, data={"track": key}))
    assert len(editor.select("[data-remove-copy]")) == 2
    assert not editor.select("[data-suggested]")
    audio = File(path)
    audio.tags.add(SYLT(encoding=3, lang="eng", desc="", format=2, type=1, text=[("A", 0)]))
    audio.save()
    assert "HX-Retarget" in _apply(client, url, key, remove=[1]).headers
    assert "HX-Retarget" in _apply(client, url, _keys(client, url)[-1], remove=[1]).headers
    assert len(File(path).tags.getall("USLT")) == 2


@pytest.mark.parametrize("fixture", ["sine.m4a", "sine.flac", "sine.opus"])
def test_remove_individual_values_preserves_other_lyrics_and_undo(tmp_path, fixture):
    path = tmp_path / fixture
    shutil.copyfile(FIXTURES_DIR / fixture, path)
    audio = File(path)
    tag = "©lyr" if path.suffix == ".m4a" else "LYRICS"
    audio[tag] = [PLAIN, TIMED, PLAIN]
    if tag == "LYRICS":
        audio["UNSYNCEDLYRICS"] = ["Translation"]
    audio.save()
    before = formats.read_tags(path).lyric_field
    assert before is not None
    after = before.without({1, 3})
    formats.write_lyrics(path, before, after)
    audio = File(path)
    assert audio[tag] == [TIMED]
    if tag == "LYRICS":
        assert audio["UNSYNCEDLYRICS"] == ["Translation"]
    assert formats.read_tags(path).lyric_field == after
    formats.write_lyrics(path, after, before)
    assert formats.read_tags(path).lyric_field == before


def test_manual_removal_rechecks_all_copies_and_undo_protects_later_edits(client, cfg):  # noqa: F811
    folder, url = _album(cfg)
    path = folder / "02 Track.m4a"
    audio = MP4(path)
    audio["©lyr"] = [TIMED, PLAIN, "Third"]
    audio.save()
    _provider(client, lambda _: pytest.fail("No lookup for local copies"))
    key = _keys(client, url)[1]
    for invalid in ([1, 1], [4], [1, 2, 3]):
        assert "HX-Retarget" in _apply(client, url, key, remove=invalid).headers
    assert "HX-Retarget" in _apply(client, url, key, pick=7, remove=[1]).headers
    changed = TIMED.replace("01.40", "01.41")
    audio["©lyr"] = [changed, PLAIN, "Third"]
    audio.save()
    assert "HX-Retarget" in _apply(client, url, key, remove=[2]).headers
    assert MP4(path)["©lyr"] == [changed, PLAIN, "Third"]
    _apply(client, url, _keys(client, url)[1], remove=[2])
    assert MP4(path)["©lyr"] == [changed, "Third"]
    undo = _undo(_html(client.get(url.removesuffix("/lyrics"))))
    audio = MP4(path)
    audio["©lyr"] = [changed, "Later"]
    audio.save()
    _post(client, *undo)
    assert MP4(path)["©lyr"] == [changed, "Later"]


def test_history_page_keeps_the_whole_lyrics_action(client, cfg):  # noqa: F811
    folder, url, data, _, _ = _choices(client, cfg)
    _post(client, url + "/apply", data)
    # The 200-row history window would cut off both backups.
    for i in range(197):
        activity.record(f"Later {i}", album_id="rel-lyrics")
    undo, form = _undo(_html(client.get(url.removesuffix("/lyrics"))))
    _post(client, undo, form)
    first, second, *_ = sorted(folder.glob("*.m4a"))
    assert "©lyr" not in MP4(first)
    assert MP4(second)["©lyr"] == ["My private words"]


def test_a_failed_backup_stops_the_whole_batch(client, cfg, monkeypatch):  # noqa: F811
    folder, url, data, _, _ = _choices(client, cfg)
    record = activity_store.record_tag_changes

    def fail_second(event, **kwargs):
        if kwargs["track_ref"] == "rt-2":
            return False
        return record(event, **kwargs)

    monkeypatch.setattr(activity_store, "record_tag_changes", fail_second)
    changes = json.loads(data["changes"])
    changes[0]["reject"] = [7]
    data["changes"] = json.dumps(changes)
    before = {p: p.read_bytes() for p in folder.glob("*.m4a")}
    _post(client, url + "/apply", data)
    assert "No files changed" in finished_message()
    assert not sidecar.read(folder).lrclib
    assert all(p.read_bytes() == original for p, original in before.items())
    events = activity_store.album_history("rel-lyrics")
    assert any(e.message.startswith("lyrics.embed ") for e in events)
    assert not any(e.message.startswith("lyrics.track ") for e in events)


def test_album_edited_during_verification_is_rechecked(client, cfg):  # noqa: F811
    folder, url, data, _, _ = _choices(client, cfg, (TIMED, TIMED), record_ids=(7, 7))
    first, second, *_ = sorted(folder.glob("*.m4a"))

    def editor(request):
        audio = MP4(second)
        audio["©lyr"] = ["Edited while waiting"]
        audio.save()
        return httpx.Response(
            200, json={"id": 7, "instrumental": False, "syncedLyrics": TIMED, "plainLyrics": None}
        )

    _provider(client, editor)
    _post(client, url + "/apply", data)
    assert "lyrics or preferences changed" in finished_message()
    assert "©lyr" not in MP4(first)
    assert MP4(second)["©lyr"] == ["Edited while waiting"]


def test_another_file_at_the_same_path_during_backup_is_left_alone(client, cfg, monkeypatch):  # noqa: F811
    folder, url, data, _, _ = _choices(client, cfg, (TIMED, TIMED), record_ids=(7, 7))
    first, second, *_ = sorted(folder.glob("*.m4a"))
    record = activity_store.record_tag_changes

    def swap_track(event, **kwargs):
        if kwargs["track_ref"] == "rt-2" and "lyric_backup" in kwargs["changes"]:
            # Different file, identical absence of lyrics. A lyrics comparison alone passes.
            shutil.copyfile(FIXTURES_DIR / "sine-aac.m4a", first)
        return record(event, **kwargs)

    monkeypatch.setattr(activity_store, "record_tag_changes", swap_track)
    _post(client, url + "/apply", data)
    assert first.read_bytes() == (FIXTURES_DIR / "sine-aac.m4a").read_bytes()
    assert MP4(second)["©lyr"] == ["My private words"]


@pytest.mark.parametrize("sidecar_error", [False, True])
def test_partial_write_and_undo(client, cfg, monkeypatch, caplog, sidecar_error):  # noqa: F811
    folder, url, data, _, _ = _choices(client, cfg, (TIMED, TIMED), record_ids=(7, 7))
    first, second, *_ = sorted(folder.glob("*.m4a"))
    write = formats.write_lyrics

    def fail_second(path, before, after):
        if path == second:
            raise OSError("Read-only file")
        write(path, before, after)

    monkeypatch.setattr(formats, "write_lyrics", fail_second)
    if sidecar_error:

        def fail_save(*args):
            raise OSError("Sidecar unavailable")

        monkeypatch.setattr(sidecar, "write", fail_save)
    edits = json.loads(data["changes"])
    edits[0]["reject"] = [7]
    _post(client, url + "/apply", {"changes": json.dumps(edits)})
    assert "Read-only file" in finished_message()
    assert MP4(first)["©lyr"] == [TIMED]
    assert MP4(second)["©lyr"] == ["My private words"]
    stored = sidecar.read(folder).lrclib
    if sidecar_error:
        assert not stored
        assert "Sidecar unavailable" in caplog.text
    else:
        assert list(stored) == ["rt-1"]
        assert stored["rt-1"].source.record_id == 7
        assert not stored["rt-1"].rejected
    undo, form = _undo(_html(client.get(url.removesuffix("/lyrics"))))
    _post(client, undo, form)
    assert "©lyr" not in MP4(first)
    assert not sidecar.read(folder).lrclib
    assert MP4(second)["©lyr"] == ["My private words"]


def test_apply_saves_flags_even_when_the_same_lyrics_are_already_embedded(client, cfg):  # noqa: F811
    folder, url, data, calls, _ = _choices(client, cfg)
    edits = json.loads(data["changes"])
    edits[0]["reject"] = [7]
    _post(client, url + "/apply", {"changes": json.dumps(edits)})
    assert calls == [7, 8]
    saved = sidecar.read(folder)
    assert saved.lrclib["rt-1"].rejected == (LyricVersion(7, edits[0]["seen"]["7"]),)
    assert saved.lrclib["rt-1"].source.record_id == 7
    undo, form = _undo(_html(client.get(url.removesuffix("/lyrics"))))
    first = folder / "01 Track.m4a"
    before = first.read_bytes()
    key = _keys(client, url)[0]
    _post(
        client, url + "/apply", {"changes": json.dumps([{"track": key, "pick": 7, "reject": [8]}])}
    )
    assert len(sidecar.read(folder).lrclib["rt-1"].rejected) == 2
    assert sidecar.read(folder).lrclib["rt-1"].source == saved.lrclib["rt-1"].source
    assert first.read_bytes() == before
    assert (
        sum(
            e.message.startswith("lyrics.track ")
            for e in activity_store.album_history("rel-lyrics")
        )
        == 2
    )
    _post(client, undo, form)
    assert "©lyr" not in MP4(first)
    assert len(sidecar.read(folder).lrclib["rt-1"].rejected) == 2
    assert sidecar.read(folder).lrclib["rt-1"].source is None


def test_failed_preferences_report_completed_embeds_and_leave_undo(client, cfg, monkeypatch):  # noqa: F811
    folder, url, data, _, _ = _choices(client, cfg)
    edits = json.loads(data["changes"])
    edits[0]["reject"] = [7]

    def fail_write(*args):
        raise OSError("Read-only sidecar")

    monkeypatch.setattr(sidecar, "write", fail_write)
    _post(client, url + "/apply", {"changes": json.dumps(edits)})
    assert "Embedded lyrics in 2 tracks" in finished_message()
    assert "preferences" in finished_message()
    assert not sidecar.read(folder).lrclib
    assert MP4(folder / "01 Track.m4a")["©lyr"] == [TIMED]
    _post(client, *_undo(_html(client.get(url.removesuffix("/lyrics")))))
    assert "©lyr" not in MP4(folder / "01 Track.m4a")
    assert MP4(folder / "02 Track.m4a")["©lyr"] == ["My private words"]
