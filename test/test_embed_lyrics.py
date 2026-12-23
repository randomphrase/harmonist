"""Embedded lyrics have their own reviewed write and file-scoped Undo."""

import hashlib
import json
import shutil
from dataclasses import replace

import httpx
import pytest
from mutagen import File
from mutagen.id3 import USLT
from mutagen.mp4 import MP4

from harmonist import activity_store, formats, sidecar
from harmonist.formats.lyrics import Local
from harmonist.models import LyricVersion
from test.helpers import finish_writes, finished_message
from test.test_formats import FIXTURES_DIR, _tagset
from test.test_lrclib import _album, _html, _keys, _provider
from test.test_web import cfg, client  # noqa: F401

TIMED = "[offset:-100]\n[00:01.00]<00:01.00>Rain <00:01.40>falls"
PLAIN = "À la fenêtre\nAnother line"
LANGUAGE = "----:com.apple.iTunes:LANGUAGE"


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
    assert "No lyrics" in current.text and "Embedded · zxx" in current.text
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


def test_no_lyrics_protects_existing_text_and_language(client, cfg):  # noqa: F811
    folder, url, _, calls, _ = _choices(client, cfg)
    first = folder / "01 Track.m4a"
    audio = MP4(first)
    audio[LANGUAGE] = [b"fra", b"eng"]
    audio.save()
    before = [p.read_bytes() for p in sorted(folder.glob("*.m4a"))]
    # Other languages, embedded words and neighbouring words all take priority.
    for key in _keys(client, url):
        data = {"changes": json.dumps([{"track": key, "pick": "no-lyrics"}])}
        refused = _post(client, url + "/apply", data)
        assert refused.headers["HX-Retarget"] == "#lyrics-apply-error"
    assert [p.read_bytes() for p in sorted(folder.glob("*.m4a"))] == before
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
    assert sidecar.sidecar_path(folder).read_bytes() == original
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
    _post(client, undo, form)
    events = activity_store.album_history("rel-lyrics")
    assert sum(e.message.startswith("lyrics.track ") for e in events) == 4
    assert calls == [7, 8]
    # Undoing Undo is local too, including the version removed from the renamed file.
    _post(client, *_undo(_html(client.get(url.removesuffix("/lyrics")))))
    assert MP4(first)["©lyr"] == [TIMED]
    assert MP4(second)["©lyr"] == [PLAIN]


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


@pytest.mark.parametrize("change", ["provider", "local", "duplicate", "unavailable", "rejected"])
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
        pick = LyricVersion(7, "a" * 64)
        sidecar.write(
            folder,
            replace(saved, lrclib={"rt-1": (pick,)}),
        )
    before = [p.read_bytes() for p in (first, second)]
    response = _post(client, url + "/apply", data)
    assert "album-write-accepted" not in response.headers.get("HX-Trigger", "")
    assert response.headers["HX-Retarget"] == "#lyrics-apply-error"
    assert [p.read_bytes() for p in (first, second)] == before
    if change in ("local", "duplicate", "rejected"):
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
    assert formats.read_tags(path).lyric_field is None
    with pytest.raises(ValueError):
        formats.write_lyrics(path, old, new)
    assert len(File(path).tags.getall("USLT")) == 2


def test_history_page_keeps_the_whole_lyrics_action(client, cfg):  # noqa: F811
    from harmonist import activity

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


def test_undo_after_partial_write_restores_only_the_completed_file(client, cfg, monkeypatch):  # noqa: F811
    folder, url, data, _, _ = _choices(client, cfg, (TIMED, TIMED), record_ids=(7, 7))
    first, second, *_ = sorted(folder.glob("*.m4a"))
    write = formats.write_lyrics

    def fail_second(path, before, after):
        if path == second:
            raise OSError("Read-only file")
        write(path, before, after)

    monkeypatch.setattr(formats, "write_lyrics", fail_second)
    _post(client, url + "/apply", data)
    assert "Read-only file" in finished_message()
    assert MP4(first)["©lyr"] == [TIMED]
    assert MP4(second)["©lyr"] == ["My private words"]
    undo, form = _undo(_html(client.get(url.removesuffix("/lyrics"))))
    _post(client, undo, form)
    assert "©lyr" not in MP4(first)
    assert MP4(second)["©lyr"] == ["My private words"]


def test_apply_saves_flags_even_when_the_same_lyrics_are_already_embedded(client, cfg):  # noqa: F811
    folder, url, data, calls, _ = _choices(client, cfg)
    edits = json.loads(data["changes"])
    edits[0]["reject"] = [7]
    _post(client, url + "/apply", {"changes": json.dumps(edits)})
    assert calls == [7, 8]
    saved = sidecar.read(folder)
    assert saved.lrclib == {"rt-1": (LyricVersion(7, edits[0]["seen"]["7"]),)}
    undo, form = _undo(_html(client.get(url.removesuffix("/lyrics"))))
    first = folder / "01 Track.m4a"
    before = first.read_bytes()
    key = _keys(client, url)[0]
    _post(
        client, url + "/apply", {"changes": json.dumps([{"track": key, "pick": 7, "reject": [8]}])}
    )
    assert len(sidecar.read(folder).lrclib["rt-1"]) == 2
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
    assert len(sidecar.read(folder).lrclib["rt-1"]) == 2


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
