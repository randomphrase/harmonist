"""Local lyrics cleanup, from the scan to a reviewed selection and Undo."""

import json
import shutil
from dataclasses import replace

import pytest
from mutagen.id3 import ID3, USLT

from harmonist import activity_store, formats, lyric_coverage, lyrics, scanner, sidecar
from test.helpers import finish_writes
from test.test_embed_lyrics import _post, _undo
from test.test_formats import _tagset
from test.test_lrclib import _html, _provider
from test.test_lyric_filters import _album
from test.test_lyrics import ELRC
from test.test_web import cfg, client  # noqa: F401


def _pair(path, words=ELRC):
    audio = ID3(path)
    for language in ("eng", "XXX"):
        audio.add(USLT(encoding=3, lang=language, desc="", text=words))
    audio.save()


def _copies(root, name="One"):
    path = _album(root, name, mbid=f"rel-{name}", fixture="sine.mp3")
    _pair(path)
    return path


def _select(browser):
    browser.app.state.scan_runner.refresh_now()
    return [
        field["value"]
        for field in _html(browser.get("/tasks")).select("#inbox-lyrics .update-pick")
    ]


def _act(browser, action, choices):
    result = browser.post(f"/lyrics-updates/{action}", data={"album": choices})
    assert result.status_code == 200
    finish_writes(browser.app)
    return result


def test_scan_proposal_needs_a_unique_match_and_no_reread(tmp_path, monkeypatch):
    path = _copies(tmp_path)
    [album] = scanner.scan(tmp_path)
    assert "Private" not in repr(album.scanned_audio)
    with monkeypatch.context() as context:
        context.setattr(formats, "read_tags", lambda _: pytest.fail("unexpected file read"))
        plan = lyric_coverage.cleanup(album)
        assert plan and (plan.tracks, plan.copies) == (1, 1)
        assert plan.significance is lyric_coverage.Significance.CLEANUP
    [row] = lyrics.read_album(album)
    assert row.cleanup == album.scanned_audio[0][2].lyric_cleanup
    shutil.copyfile(path, path.with_name("same-track.mp3"))
    assert not lyric_coverage.cleanup(scanner.scan(tmp_path)[0])
    assert not lyric_coverage.cleanup(replace(album, sidecar=None))


def test_cleanup_badges_and_affected_tracks_use_the_reviewed_scan(client, cfg):  # noqa: F811
    root = cfg.paths.music_dir
    path = _album(root, "One", mbid="rel-One", fixture="sine.mp3")
    # Leave the first track alone. The filenames sort differently from the tags.
    for disc, number, title in [(2, 1, "Finale"), (1, 10, "Interlude"), (1, 2, "Two & Three")]:
        song = path.with_name(f"{title}.mp3")
        shutil.copyfile(path, song)
        tags = _tagset(
            mb_album_id="rel-One",
            mb_release_track_id=f"rt-{disc}-{number}",
            disc_num=disc,
            track_num=number,
            title=title,
        )
        formats.write_tags(song, tags, None)
        _pair(song)
    [token] = _select(client)
    library = _html(client.get("/library"))
    assert library.select_one("#lib-rel-One .sev").get_text(strip=True) == "Cleanup"
    summary = _html(client.get("/album/rel-One/lyrics"))
    assert summary.select_one("#lyrics-local .sev").get_text(strip=True) == "Cleanup"
    assert "3 of 4 tracks" in summary.get_text()
    grid = summary.select_one(".lyrics-summary")
    assert [row.text for row in grid.select(".tag-changes__before")] == ["2 copies"] * 3
    assert [row.text for row in grid.select(".tag-changes__after")] == ["1 copy"] * 3
    assert not grid.select_one("[data-title='Title'] .tag-changes__after")
    page = _html(client.get("/tasks"))
    assert page.select_one("#inbox-lyrics-head .sev").get_text(strip=True) == "Cleanup"
    card = page.select_one("#task-lyrics-rel-One")
    assert card.select_one(".update-pick")["value"] == token
    assert [line.get_text(" ", strip=True) for line in card.select(".tag-changes__line")] == [
        "1.2 Two & Three",
        "1.10 Interlude",
        "2.1 Finale",
    ]
    assert not card.select(".update-card__more")
    assert "Private" not in card.get_text()
    _act(client, "keep", [token])
    assert not _html(client.get("/library")).select("#lib-rel-One .sev--cleanup")


def test_keep_both_round_trip_refresh_and_resume(client, cfg):  # noqa: F811
    path = _copies(cfg.paths.music_dir)
    raw = path.read_bytes()
    _provider(client, lambda _: pytest.fail("Local cleanup cannot contact LRCLIB"))
    original = sidecar.read(path.parent)
    assert original and not original.kept_lyric_copies
    [card] = _select(client)
    url = "/album/rel-One/lyrics"
    review = _html(client.get(url + "?cleanup=true"))
    assert len(review.select("[data-remove-copy][data-staged]")) == 1
    assert not review.select("[data-lyric-panel]")
    _act(client, "keep", [card])
    assert path.read_bytes() == raw
    saved = sidecar.read(path.parent)
    assert saved == replace(
        original,
        kept_lyric_copies={"rt-001": formats.read_tags(path).lyric_field.review_fingerprint},
    )
    _act(client, "keep", [card])
    assert sidecar.read(path.parent) == saved
    assert (
        len(
            [
                e
                for e in activity_store.album_history("rel-One")
                if e.message.startswith("lyrics.keep ")
            ]
        )
        == 1
    )
    assert not _select(client)
    assert "Private" not in sidecar.sidecar_path(path.parent).read_text()
    assert not lyrics.read_album(scanner.scan(cfg.paths.music_dir)[0])[0].cleanup
    assert any("kept_lyric_copies" in e.message for e in activity_store.album_history("rel-One"))
    button = _html(client.get(url)).select_one("[data-resume-cleanup]")
    _post(client, button["hx-post"], json.loads(button["hx-vals"]))
    assert _select(client) == [card]
    assert "kept_lyric_copies" not in sidecar.sidecar_path(path.parent).read_text()
    _act(client, "keep", [card])
    _pair(path, ELRC.replace("01.65", "01.67"))
    [new] = _select(client)
    assert new != card


def test_keep_both_uses_each_disc_owner_and_resumes_one_track(client, cfg):  # noqa: F811
    root = cfg.paths.music_dir
    first = _copies(root)
    second = _album(root, "Two", mbid="rel-One", fixture="sine.mp3")
    formats.write_tags(second, _tagset(mb_album_id="rel-One", mb_release_track_id="rt-002"), None)
    _pair(second)
    [card] = _select(client)
    _act(client, "keep", [card])
    assert set(sidecar.read(first.parent).kept_lyric_copies) == {"rt-001"}
    assert set(sidecar.read(second.parent).kept_lyric_copies) == {"rt-002"}
    assert not _select(client)
    page = _html(client.get("/album/rel-One/lyrics"))
    buttons = page.select("[data-resume-cleanup]")
    assert len(buttons) == 2
    _post(client, buttons[0]["hx-post"], json.loads(buttons[0]["hx-vals"]))
    [new] = _select(client)
    assert new != card
    _act(client, "apply", [card])
    assert [len(ID3(path).getall("USLT")) for path in (first, second)] == [2, 2]
    _act(client, "apply", [new])
    assert sorted(len(ID3(path).getall("USLT")) for path in (first, second)) == [1, 2]
    assert not _select(client)


def test_selection_rechecks_each_album_and_is_independently_undoable(client, cfg):  # noqa: F811
    paths = [_copies(cfg.paths.music_dir, name) for name in ("One", "Two", "Three")]
    _provider(client, lambda _: pytest.fail("No provider access"))
    chosen = _select(client)
    assert len(chosen) == 3
    before = client.get("/status").json()["counts"]["inbox"]
    page = _html(client.get("/library?filter=duplicate-lyrics"))
    assert len(page.select('[id^="lib-"]')) == 3
    # Same displayed words and counts, different timestamps after review.
    _pair(paths[1], ELRC.replace("01.65", "01.67"))
    _act(client, "apply", chosen)
    assert [len(ID3(path).getall("USLT")) for path in paths] == [1, 2, 1]
    assert len(_select(client)) == 1
    assert client.get("/status").json()["counts"]["inbox"] == before - 2
    _act(client, "apply", chosen)
    actions = set()
    for name in ("One", "Three"):
        events = activity_store.album_history(f"rel-{name}")
        [written] = [e for e in events if e.message.startswith("lyrics.track ")]
        actions.add(written.action_id)
    assert None not in actions and len(actions) == 2
    assert any("changed" in e.message for e in activity_store.album_history("rel-Two"))
    _post(client, *_undo(_html(client.get("/album/rel-One"))))
    assert [len(ID3(path).getall("USLT")) for path in paths] == [2, 2, 1]
    assert len(_select(client)) == 2


def test_one_failed_write_does_not_stop_the_selection(client, cfg, monkeypatch, caplog):  # noqa: F811
    paths = [_copies(cfg.paths.music_dir, name) for name in ("One", "Two")]
    chosen = _select(client)
    written = []
    write = formats.write_lyrics

    def fail_first(path, *args):
        written.append(path)
        if len(written) == 1:
            raise OSError("file is read-only")
        write(path, *args)

    monkeypatch.setattr(formats, "write_lyrics", fail_first)
    _act(client, "apply", chosen)
    assert set(written) == set(paths)
    assert [len(ID3(path).getall("USLT")) for path in written] == [2, 1]
    assert len(_select(client)) == 1
    history = activity_store.album_history(f"rel-{written[0].parent.name}")
    assert any("file is read-only" in e.message for e in history)
    [failure] = [r for r in caplog.records if "Could not update duplicate lyrics" in r.message]
    assert failure.exc_info
    assert getattr(failure, "_activity", False)  # Already recorded against the album.


def test_inbox_cleanup_pages_and_history_guard(client, cfg, monkeypatch):  # noqa: F811
    for number in range(11):
        _copies(cfg.paths.music_dir, str(number))
    choices = _select(client)
    assert len(choices) == 11
    later = _html(client.get("/tasks?first.lyrics=11&show.lyrics=10"))
    assert len(later.select("#inbox-lyrics .update-pick")) == 1
    monkeypatch.setattr(activity_store, "persistent", lambda: False)
    _act(client, "apply", choices[:1])
    assert _select(client) == choices
