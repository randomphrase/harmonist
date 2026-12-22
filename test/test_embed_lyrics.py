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
from harmonist.models import LyricDecision, LyricVersion
from test.helpers import finish_writes, finished_message
from test.test_formats import FIXTURES_DIR, _tagset
from test.test_lrclib import _album, _html, _provider
from test.test_web import cfg, client  # noqa: F401

TIMED = "[offset:-100]\n[00:01.00]<00:01.00>Rain <00:01.40>falls"
PLAIN = "À la fenêtre\nAnother line"


def _choices(browser, config, texts=(TIMED, PLAIN), *, record_ids=(7, 8)):
    folder, url = _album(config)
    choices = {
        f"rt-{i}": LyricDecision(LyricVersion(record, hashlib.sha256(text.encode()).hexdigest()))
        for i, (record, text) in enumerate(zip(record_ids, texts, strict=True), 1)
    }
    saved = sidecar.read(folder)
    assert saved is not None
    sidecar.write(folder, replace(saved, lrclib=choices))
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
    page = _html(browser.get(url + "?summary=true"))
    fields = page.select('input[form="lyrics-embed"]')
    assert len(fields) == len(texts)
    assert [field.has_attr("checked") for field in fields] == [True, False]
    return folder, url, {"embed": [field["value"] for field in fields]}, calls, replies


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


def test_embed_and_undo_follow_release_tracks_and_keep_other_edits(client, cfg):  # noqa: F811
    folder, url, data, calls, _ = _choices(client, cfg)
    first, second, third, _ = sorted(folder.glob("*.m4a"))
    original = sidecar.sidecar_path(folder).read_bytes()
    other = third.with_suffix(".lrc").read_bytes()
    assert not calls
    response = _post(client, url + "/embed", data)
    assert "album-write-accepted" in response.headers["HX-Trigger"]
    assert calls == [7, 8]
    assert MP4(first)["©lyr"] == [TIMED]
    assert MP4(second)["©lyr"] == [PLAIN]
    assert formats.read_tags(first).lyrics[0].timing == "Word-synced"
    assert sidecar.sidecar_path(folder).read_bytes() == original
    assert third.with_suffix(".lrc").read_bytes() == other
    history = _html(client.get(url.removesuffix("/lyrics")))
    assert "My private words" not in history.select_one(".album-history").text
    assert len(_html(client.get(url + "?summary=true")).select('input[form="lyrics-embed"]')) == 0
    undo, form = _undo(history)
    events = activity_store.album_history("rel-lyrics")
    writes = [e for e in events if e.message.startswith("lyrics.track ")]
    assert len(writes) == 2
    assert writes[0].action_id and all(e.action_id == writes[0].action_id for e in writes)
    assert any("lrclib=7" in e.message for e in writes)
    assert not any("Rain" in e.message or "private words" in e.message for e in events)
    # A replay cannot re-embed a saved version or create more change history.
    _post(client, url + "/embed", data)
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
    _post(client, url + "/embed", data)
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
        pick = saved.lrclib["rt-1"].choice
        assert pick is not None
        sidecar.write(
            folder,
            replace(saved, lrclib={"rt-1": LyricDecision(rejected=(pick,))}),
        )
    before = [p.read_bytes() for p in (first, second)]
    response = _post(client, url + "/embed", data)
    assert "album-write-accepted" not in response.headers.get("HX-Trigger", "")
    assert response.headers["HX-Retarget"] == "#lyrics-embed-error"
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
    _post(client, url + "/embed", data)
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
    before = {p: p.read_bytes() for p in folder.glob("*.m4a")}
    _post(client, url + "/embed", data)
    assert "No files changed" in finished_message()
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
    _post(client, url + "/embed", data)
    assert "saved choices changed" in finished_message()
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
    _post(client, url + "/embed", data)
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
    _post(client, url + "/embed", data)
    assert "Read-only file" in finished_message()
    assert MP4(first)["©lyr"] == [TIMED]
    assert MP4(second)["©lyr"] == ["My private words"]
    undo, form = _undo(_html(client.get(url.removesuffix("/lyrics"))))
    _post(client, undo, form)
    assert "©lyr" not in MP4(first)
    assert MP4(second)["©lyr"] == ["My private words"]
