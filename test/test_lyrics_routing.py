"""Lyrics cleanup is local, independent of tag and artwork routing (#1367)."""

import tomllib

import pytest
from mutagen.id3 import ID3, USLT

from harmonist import activity_store, config, formats
from test import test_web
from test.helpers import finish_writes
from test.test_embed_lyrics import _post, _undo
from test.test_lrclib import _html, _provider
from test.test_lyric_cleanup import _act, _copies, _pair, _select
from test.test_update_routing import _FORM

cfg = test_web.cfg
client = test_web.client
_GRID = {**_FORM, "gardener_lyrics_routing": "1"}


def _save(browser, *columns):
    data = {**_GRID, **{f"gardener_lyrics_{col}": "cleanup" for col in columns}}
    response = browser.post("/settings", data=data)
    assert response.status_code == 200 and "Couldn't save" not in response.text
    finish_writes(browser.app)


def _events(name="One"):
    return [event.message for event in activity_store.album_history(f"rel-{name}")]


def test_cleanup_defaults_counts_and_library_only(client, cfg):
    _copies(cfg.paths.music_dir)
    [choice] = _select(client)
    page = _html(client.get("/settings"))
    [row] = page.select("[data-lyrics-level=cleanup]")
    assert row["data-lyrics-level"] == "cleanup" and row["data-count"] == "1"
    assert [box["name"] for box in row.select("input[checked]")] == [
        "gardener_lyrics_review",
        "gardener_lyrics_log",
    ]
    before = client.get("/status").json()["counts"]["inbox"]
    _save(client)
    assert not _select(client)
    assert client.get("/status").json()["counts"]["inbox"] == before - 1
    assert _html(client.get("/library?filter=duplicate-lyrics")).select_one("#lib-rel-One")
    assert client.post("/settings", data=_FORM).status_code == 200
    assert not _select(client)
    saved = tomllib.loads((cfg.paths.config_dir / "harmonist.toml").read_text())["gardener"]
    assert all(
        saved[f"lyrics_{key}"] == "none" for key in ("apply_up_to", "review_from", "activity_from")
    )
    _save(client, "review")
    assert _select(client) == [choice]


def test_lyrics_settings_from_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("HARMONIST_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("HARMONIST_MUSIC_DIR", str(tmp_path / "music"))
    monkeypatch.setenv("HARMONIST_GARDENER_LYRICS_REVIEW_FROM", "none")
    monkeypatch.setenv("HARMONIST_GARDENER_LYRICS_APPLY_UP_TO", "cleanup")
    monkeypatch.setenv("HARMONIST_GARDENER_LYRICS_ACTIVITY_FROM", "none")
    routing = config.load().gardener
    assert routing.lyrics_review_from == routing.lyrics_activity_from == "none"
    assert routing.lyrics_apply_up_to == "cleanup"


def test_unknown_lyrics_option_refuses_the_save(client):
    form = {**_GRID, "gardener_lyrics_apply": ["cleanup", "cosmetic"]}
    assert "Couldn't save" in client.post("/settings", data=form).text
    assert client.app.state.cfg.gardener.lyrics_apply_up_to == "none"


@pytest.mark.parametrize("log", [True, False])
def test_log_new_local_proposals_once_independently_of_inbox(client, cfg, log):
    _copies(cfg.paths.music_dir, "Existing")
    _select(client)
    _save(client, *(["log"] if log else []))
    path = _copies(cfg.paths.music_dir)
    assert not _select(client)
    path.touch()
    assert not _select(client)
    message = "Lyrics cleanup available"
    assert not any(message in line for line in _events("Existing"))
    assert sum(message in line for line in _events()) == int(log)
    _pair(path, "Changed timing and words")
    client.app.state.scan_runner.refresh_album([path.parent])
    assert sum(message in line for line in _events()) == 2 * int(log)


def test_automatic_cleanup_keeps_undo_and_respects_keep_both(client, cfg):
    path = _copies(cfg.paths.music_dir)
    kept = _copies(cfg.paths.music_dir, "Kept")
    _provider(client, lambda _: pytest.fail("no provider requests"))
    _act(client, "keep", [c for c in _select(client) if c.startswith("rel-Kept:")])
    _save(client, "apply", "review")
    assert [frame.lang for frame in ID3(path).getall("USLT")] == ["eng"]
    assert len(ID3(kept).getall("USLT")) == 2
    assert not _select(client)
    assert "Removed duplicate lyrics — 1 track" in _events()
    _post(client, *_undo(_html(client.get("/album/rel-One"))))
    _select(client)
    _save(client, "apply")
    assert len(ID3(path).getall("USLT")) == 2
    assert _html(client.get("/album/rel-One/lyrics")).select_one("[data-resume-cleanup]")
    assert sum(line.startswith("lyrics.remove ") for line in _events()) == 1


def test_automatic_cleanup_preserves_ambiguous_lyrics_and_undo_restores_non_english(client, cfg):
    path = _copies(cfg.paths.music_dir)
    ambiguous = _copies(cfg.paths.music_dir, "Two")
    for target in (path, ambiguous):
        tags = ID3(target)
        tags.add(USLT(encoding=1, lang="fra", desc="", text=tags["USLT::eng"].text))
        if target == path:
            del tags["USLT::eng"]
        tags.save()
    original = formats.read_tags(path).lyric_field
    untouched = ambiguous.read_bytes()
    [choice] = _select(client)
    assert choice.startswith("rel-One:")
    _save(client, "apply")
    assert [frame.lang for frame in ID3(path).getall("USLT")] == ["fra"]
    assert ambiguous.read_bytes() == untouched
    _post(client, *_undo(_html(client.get("/album/rel-One"))))
    _save(client, "apply")
    assert formats.read_tags(path).lyric_field == original
    assert ambiguous.read_bytes() == untouched


def test_automatic_cleanup_refuses_stale_selection_and_unavailable_history(
    client, cfg, monkeypatch
):
    path = _copies(cfg.paths.music_dir)
    _select(client)
    _pair(path, "New version")
    _save(client, "apply")
    assert len(ID3(path).getall("USLT")) == 2
    assert any("changed" in line for line in _events())
    client.app.state.scan_runner.refresh_now()
    monkeypatch.setattr(activity_store, "persistent", lambda: False)
    _save(client, "apply")
    assert len(ID3(path).getall("USLT")) == 2
    assert "History is unavailable" in client.get("/tasks").text


def test_write_failure_goes_back_to_review_without_retrying_until_changed(client, cfg, monkeypatch):
    path = _copies(cfg.paths.music_dir)
    other = _copies(cfg.paths.music_dir, "Other")
    _select(client)
    write = formats.write_lyrics
    attempts = []

    def fail_one(target, *args):
        attempts.append(target)
        if target == path:
            raise OSError("track is read-only")
        write(target, *args)

    monkeypatch.setattr(formats, "write_lyrics", fail_one)
    _save(client, "apply")
    assert len(ID3(other).getall("USLT")) == 1
    assert "track is read-only" in client.get("/tasks").text
    assert len(_select(client)) == 1
    _save(client, "apply")
    assert attempts.count(path) == 1
    assert attempts.count(other) == 1
    _save(client)
    assert not _select(client)
    _save(client, "apply")
    assert len(_select(client)) == 1
    _pair(path, "Different pair")
    assert not _select(client)
    _save(client, "apply")
    assert attempts.count(path) == 2
