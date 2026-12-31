"""Timing checks use the app's shared mock LRCLIB client and real temporary tags."""

import shutil
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial

import httpx
import pytest
from mutagen.id3 import ID3, USLT
from mutagen.mp4 import MP4

from harmonist import (
    activity_store,
    album_files,
    config,
    formats,
    lyrics_gardener,
    scanner,
    sidecar,
)
from test import test_web
from test.helpers import finish_writes
from test.test_embed_lyrics import _post, _undo
from test.test_formats import _tagset
from test.test_lrclib import _apply, _html, _keys, _provider, _record
from test.test_lyric_filters import _album
from test.test_update_routing import _FORM

cfg = test_web.cfg
client = test_web.client

WORDS = "Early rain\nOne last line"
TIMED = "[00:00]Early rain\n[00:01]One last line"
NOW = datetime(2026, 12, 30, tzinfo=UTC)


@pytest.fixture
def provider(client):
    calls = []
    versions = {1: TIMED}

    def respond(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/search"):
            return httpx.Response(
                200,
                json=[
                    _record(key, timed=True)
                    | {
                        "trackName": request.url.params["track_name"],
                        "artistName": "Artist",
                        "duration": 1,
                    }
                    for key in versions
                ],
            )
        record = int(request.url.path.split("/")[-1])
        return httpx.Response(
            200,
            json={
                "id": record,
                "plainLyrics": None,
                "syncedLyrics": versions[record],
                "instrumental": False,
            },
        )

    _provider(client, respond)
    return calls, versions


def _plain(root, name="One"):
    path = _album(root, name, mbid=f"rel-{name}")
    audio = MP4(path)
    audio["©lyr"] = [WORDS]
    audio.save()
    return path


def _enable(client, **settings):
    state = client.app.state
    state.cfg = state.cfg.model_copy(
        update={"gardener": config.GardenerConfig(lyrics_background=True, **settings)}
    )


def _sweep(client, **kwargs):
    state = client.app.state
    runner = state.scan_runner
    runner.refresh_now()
    client.portal.call(
        partial(
            lyrics_gardener.sweep,
            runner.jobs,
            state.lrclib,
            runner.albums(),
            state.cfg.gardener,
            now=kwargs.pop("now", NOW),
            **kwargs,
        )
    )


def _choices(client):
    page = _html(client.get("/tasks"))
    return [c["value"] for c in page.select("#inbox-lyrics-timing .update-pick")]


def _apply_timing(client, choices):
    response = client.post("/lyrics-updates/timing", data={"album": choices})
    assert response.status_code == 200
    finish_writes(client.app)
    client.app.state.scan_runner.refresh_now()


def _events():
    return [e.message for e in activity_store.album_history("rel-One")]


def test_opt_in_settings_and_no_automatic_timing_writes(client, cfg, provider):
    path = _plain(cfg.paths.music_dir)
    calls, _ = provider
    _sweep(client)
    assert calls == []
    form = {
        **_FORM,
        "gardener_lyrics_routing": "1",
        "gardener_lyrics_background": "on",
        "gardener_lyrics_review": "timing",
        "gardener_lyrics_log": "timing",
        "gardener_lyrics_apply": "cleanup",
    }
    response = client.post("/settings", data=form)
    finish_writes(client.app)
    assert client.app.state.cfg.gardener.lyrics_background
    assert _html(response).select_one(
        "[data-lyrics-level=timing] input.update-routing__review[checked]"
    )
    _sweep(client)
    assert len(_choices(client)) == 1
    assert MP4(path)["©lyr"] == [WORDS]
    assert (
        "Couldn't save"
        in client.post("/settings", data=form | {"gardener_lyrics_apply": "timing"}).text
    )
    assert "lyrics_background = true" in (cfg.paths.config_dir / "harmonist.toml").read_text()
    client.post("/settings", data={**_FORM, "gardener_lyrics_routing": "1"})
    assert not client.app.state.cfg.gardener.lyrics_background
    assert not _choices(client)


def test_same_words_review_bulk_write_provenance_and_undo(client, cfg, provider):
    path = _plain(cfg.paths.music_dir)
    other = _plain(cfg.paths.music_dir, "Two")
    calls, versions = provider
    versions[1] = TIMED + "!"
    versions[2] = TIMED
    before = path.read_bytes()
    _enable(client)
    _sweep(client)
    assert path.read_bytes() == before
    cards = _choices(client)
    assert len(cards) == 2
    _sweep(client)
    assert _choices(client) == cards
    assert calls == ["/api/v2/search", "/api/get/1", "/api/get/2"]
    assert sum("Lyrics timing available" in e for e in _events()) == 1
    page = _html(client.get("/tasks"))
    card = page.select_one("#task-lyrics-timing-rel-One")
    assert "Title" in card.text and "Plain text → Line-synced" in card.text
    assert card.select_one('a[href*="lrclib.net"]')
    assert "Early rain" not in card.text
    assert "Checked " not in card.text
    buttons = page.select("#inbox-lyrics-timing .update-group__apply")
    assert [b["hx-post"] for b in buttons] == ["/lyrics-updates/timing"]
    _apply_timing(client, cards)
    assert MP4(path)["©lyr"] == MP4(other)["©lyr"] == [TIMED]
    assert sidecar.read(path.parent).lrclib["rt-001"].source.record_id == 2
    assert not _choices(client)
    _post(client, *_undo(_html(client.get("/album/rel-One"))))
    assert MP4(path)["©lyr"] == [WORDS]
    assert MP4(other)["©lyr"] == [TIMED]


@pytest.mark.parametrize("moved", ["artist folder", "album folder", "mount path"])
def test_a_moved_album_keeps_its_timing_answer(client, cfg, provider, moved):
    """#1425: the same file under another name is the one LRCLIB was asked about,
    so what it answered still applies to it."""
    artist = cfg.paths.music_dir / "Artist"
    artist.mkdir()
    path = _plain(artist)
    calls, _ = provider
    _enable(client)
    root = cfg.paths.music_dir
    state = client.app.state
    jobs = state.scan_runner.jobs

    def check():
        """A pass over the library, and the proposals the Inbox would list."""
        albums = scanner.scan(root)
        client.portal.call(
            partial(lyrics_gardener.sweep, jobs, state.lrclib, albums, state.cfg.gardener, now=NOW)
        )
        checks = client.portal.call(partial(jobs.store.lyric_checks, matches_only=True))
        return {key: p.fingerprint for key, p in lyrics_gardener.plans(albums, checks).items()}

    proposed = check()
    assert list(proposed) == ["rel-One"]
    asked = list(calls)
    assert asked

    if moved == "mount path":
        root = root.rename(root.with_name("elsewhere"))
    else:
        source = artist if moved == "artist folder" else path.parent
        source.rename(source.with_name("Renamed"))
    assert not path.exists()
    assert check() == proposed
    assert calls == asked

    [album] = scanner.scan(root)
    [(moved_path, _, _)] = album.scanned_audio
    apply = partial(
        lyrics_gardener.review,
        jobs,
        state.lrclib,
        album,
        proposed[album.id],
        current=lambda: album,
    )
    assert client.portal.call(apply), _events()
    assert MP4(moved_path)["©lyr"] == [TIMED]


def test_a_changed_file_replaces_its_own_timing_answer_and_no_other(client, cfg, provider):
    """#1425: two paths can name one file, and different choices for each of
    them are different questions. A new version of the file ends both."""
    path = _plain(cfg.paths.music_dir)
    linked = cfg.paths.music_dir / "Linked"
    linked.mkdir()
    (linked / path.name).hardlink_to(path)
    choices = sidecar.read(path.parent)
    assert choices
    sidecar.write(linked, replace(choices, kept_lyric_copies={"rt-001": "a" * 64}))
    _enable(client)
    store = client.app.state.scan_runner.jobs.store

    def files():
        return [check.file for check in client.portal.call(store.lyric_checks).values()]

    before = album_files.signature(path.stat())
    _sweep(client)
    _sweep(client)
    calls, _ = provider
    assert files() == [before] * 2
    assert calls == ["/api/v2/search", "/api/get/1"]
    path.touch()
    _sweep(client)
    assert files() == [album_files.signature(path.stat())] * 2


def test_one_copy_only_and_stale_local_or_remote_prevents_apply(client, cfg, provider):
    path = _album(cfg.paths.music_dir, "One", mbid="rel-One", fixture="sine.mp3")
    tags = ID3(path)
    for lang, words in [("XXX", WORDS), ("fra", "Autre texte")]:
        tags.add(USLT(lang=lang, desc="Verse", encoding=3, text=words))
    tags.save()
    original = formats.read_tags(path).lyric_field
    _enable(client)
    _sweep(client)
    [card] = _choices(client)
    _, versions = provider
    versions[1] = TIMED.replace("00:01", "00:02")
    _apply_timing(client, [card])
    assert formats.read_tags(path).lyric_field == original
    assert any("changed" in e.lower() for e in _events())
    _sweep(client, now=NOW + timedelta(days=45))
    [fresh] = _choices(client)
    assert fresh != card
    path.with_suffix(".elrc").write_text("Neighbour")
    _apply_timing(client, [fresh])
    assert formats.read_tags(path).lyric_field == original
    assert not _choices(client)
    path.with_suffix(".elrc").unlink()
    _sweep(client, now=NOW + timedelta(days=90))
    _apply_timing(client, _choices(client))
    assert ID3(path)["USLT:Verse:XXX"].text == versions[1]
    assert ID3(path)["USLT:Verse:fra"].text == "Autre texte"


def test_only_the_album_editor_can_decline_a_specific_version(client, cfg, provider):
    path = _plain(cfg.paths.music_dir)
    before = path.read_bytes()
    _enable(client)
    _sweep(client)
    [card] = _choices(client)
    assert client.post("/lyrics-updates/decline", data={"album": [card]}).status_code == 422
    url = "/album/rel-One/lyrics"
    [key] = _keys(client, url)
    _html(_apply(client, url, key, reject=[1]))
    assert path.read_bytes() == before
    assert sidecar.read(path.parent).lrclib["rt-001"].rejected[0].record_id == 1
    _sweep(client)
    assert not _choices(client)
    provider[1][1] = TIMED.replace("00:01", "00:02")
    _sweep(client, now=NOW + timedelta(days=45))
    assert len(_choices(client)) == 1


def test_local_skips_and_dated_misses(client, cfg, provider):
    root = cfg.paths.music_dir
    _plain(root, "Neighbour").with_suffix(".lrc").write_text("")
    _album(root, "Empty")
    duplicate = _plain(root, "Duplicate")
    audio = MP4(duplicate)
    audio["©lyr"] = [WORDS, TIMED]
    audio.save()
    _enable(client)
    _sweep(client)
    calls, versions = provider
    assert calls == []
    _plain(root)
    _plain(root, "Two")
    versions[1] = TIMED + "!"
    _sweep(client, limit=1)
    assert len(calls) == 2
    _sweep(client, limit=1)
    _sweep(client)
    assert len(calls) == 4 and not _choices(client)
    versions[1] = TIMED
    _sweep(client, now=NOW + timedelta(days=45))
    assert len(_choices(client)) == 2


def test_album_reviews_only_the_checked_versions(client, cfg, provider):
    _plain(cfg.paths.music_dir)
    _enable(client)
    _sweep(client)
    calls, versions = provider
    versions[2] = TIMED + "!"
    album = "/album/rel-One"
    page = _html(client.get(album + "/lyrics"))
    button = page.select_one('#lyrics-local [hx-post*="?timing="]')
    assert "Review timing" in button.text
    assert "Checked " in page.select_one("#lyrics-local").text
    track = page.select_one(".lyrics-summary [data-title='Title']")
    assert track.select_one(".tag-changes__before").text == "Plain text"
    assert track.select_one(".tag-changes__after").text == "Line-synced"
    assert track.select_one('a[href="https://lrclib.net/tracks/1"]')
    assert calls == ["/api/v2/search", "/api/get/1"]
    review = _html(client.post(button["hx-post"]))
    assert [item["data-version"] for item in review.select("[data-version]")] == ["1"]
    assert review.select_one("[data-picked][data-suggested] [data-digest]")
    assert calls[-1] == "/api/get/1"
    versions[1] = TIMED + "!"
    stale = _html(client.post(button["hx-post"]))
    assert not stale.select_one("[data-picked]")
    assert "changed" in stale.select_one("[role=alert]").text
    assert not _choices(client)


def test_timing_log_names_only_the_tracks_found_in_each_pass(client, cfg, provider):
    path = _plain(cfg.paths.music_dir).rename(cfg.paths.music_dir / "One" / "01.m4a")
    for number, title in enumerate(("Opening", "Two & Three", "Finale"), 1):
        song = path.with_name(f"{number:02}.m4a")
        if song != path:
            shutil.copyfile(path, song)
        tags = _tagset(
            mb_album_id="rel-One",
            mb_release_track_id=f"rt-{number}",
            disc_num=1,
            track_num=number,
            title=title,
        )
        formats.write_tags(song, tags, None)
    _enable(client)
    _sweep(client, limit=2)
    _sweep(client)
    # Restoring the pending upgrades and later confirming them are both quiet.
    activity_store.init(cfg.paths.config_dir / "activity.db")
    assert len(_choices(client)) == 1
    _sweep(client, now=NOW + lyrics_gardener.RECHECK)
    assert len(_choices(client)) == 1
    entries = [
        e
        for e in activity_store.album_history("rel-One")
        if e.message.startswith("Lyrics timing available")
    ]
    latest, first = entries
    assert first.action_id and latest.action_id and first.action_id != latest.action_id
    assert "1.1 Opening" in first.message and "1.2 Two & Three" in first.message
    assert "Finale" not in first.message
    assert "1.3 Finale" in latest.message
    assert "Opening" not in latest.message and "Two & Three" not in latest.message
    history = _html(client.get("/album/rel-One")).select_one(".album-history")
    feed = _html(client.get("/activity"))
    for entry in entries:
        assert entry.message.count("Plain text → Line-synced") == 1
        assert "Early rain" not in entry.message
        assert entry.message in history.get_text() and entry.message in feed.get_text()


def test_rechecking_one_copy_does_not_reannounce_its_neighbour(client, cfg, provider):
    path = _plain(cfg.paths.music_dir)
    audio = MP4(path)
    audio["©lyr"] = [WORDS, "Other words"]
    audio.save()
    _, versions = provider
    versions[2] = "[00:01]Other words"
    _enable(client)
    _sweep(client)
    versions[2] = "[00:02]Other words"
    _sweep(client, now=NOW + lyrics_gardener.RECHECK)
    latest, first = [e for e in _events() if e.startswith("Lyrics timing available")]
    assert "Title (copy 1)" in first and "Title (copy 2)" in first
    assert "Title (copy 2)" in latest and "Title (copy 1)" not in latest


def test_inbox_and_log_are_independent(client, cfg, provider):
    _plain(cfg.paths.music_dir)
    _enable(client, lyrics_review_from="none")
    _sweep(client)
    assert not _choices(client)
    assert any(e.startswith("Lyrics timing available") for e in _events())
    _enable(client, lyrics_activity_from="none")
    assert len(_choices(client)) == 1
    _plain(cfg.paths.music_dir, "Two")
    _sweep(client)
    assert len(_choices(client)) == 2
    assert not any(
        e.message.startswith("Lyrics timing available")
        for e in activity_store.album_history("rel-Two")
    )


def test_rate_limit_keeps_last_good_answer_and_stops_the_pass(client, cfg, provider, caplog):
    _plain(cfg.paths.music_dir)
    _enable(client)
    _sweep(client)
    cards = _choices(client)
    assert len(cards) == 1
    store = client.app.state.scan_runner.jobs.store
    [check] = client.portal.call(store.lyric_checks).values()
    assert check.checked_at == NOW.isoformat()
    assert "Early rain" not in check.matches
    attempts = []

    def busy(request):
        attempts.append(request.url.path)
        return httpx.Response(429, headers={"Retry-After": "90"})

    _provider(client, busy)
    _sweep(client, now=NOW + timedelta(days=31))
    assert _choices(client) == cards
    [failed] = client.portal.call(store.lyric_checks).values()
    assert failed.failed_at and failed.checked_at == check.checked_at
    assert "request limit" in caplog.text
    assert client.app.state.lrclib.retry_in > 0
    _plain(cfg.paths.music_dir, "Two")
    _sweep(client, now=NOW + timedelta(days=32))
    assert attempts == ["/api/v2/search"]


def test_change_of_permission_between_search_and_preview(client, cfg, provider):
    _plain(cfg.paths.music_dir)
    calls, _ = provider
    _enable(client)
    _sweep(client, allowed=lambda album: not calls)
    assert calls == ["/api/v2/search"]
    assert not client.portal.call(client.app.state.scan_runner.jobs.store.lyric_checks)
    _sweep(client)
    assert calls == ["/api/v2/search", "/api/v2/search", "/api/get/1"]
    assert _choices(client)


def test_line_upgrade_needs_real_word_timing_and_preserves_other_copies(client, cfg):
    path = _plain(cfg.paths.music_dir)
    audio = MP4(path)
    audio["©lyr"] = [TIMED, "Another language"]
    audio.save()
    calls = []
    enhanced = "[00:00]<00:00>Early <00:00.4>rain\n[00:01]One last line"

    def respond(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/search"):
            item = _record(1, timed=True) | {
                "trackName": "Title",
                "artistName": "Artist",
                "duration": 1,
                "hasWordSync": True,
            }
            return httpx.Response(
                200,
                json=[
                    item | {"id": 3, "duration": 10},
                    item | {"id": 4, "artistName": "Else"},
                    item,
                    item | {"id": 2},
                ],
            )
        record = int(request.url.path.split("/")[-1])
        return httpx.Response(
            200,
            json={
                "id": record,
                "syncedLyrics": TIMED if record == 1 else enhanced,
                "plainLyrics": None,
                "instrumental": False,
            },
        )

    _provider(client, respond)
    _enable(client)
    _sweep(client)
    assert calls == ["/api/v2/search", "/api/get/1", "/api/get/2"]
    assert "Line-synced → Word-synced" in client.get("/tasks").text
    assert any("Line-synced → Word-synced" in e and "Title (copy 1)" in e for e in _events())
    summary = _html(client.get("/album/rel-One/lyrics")).select_one(".lyrics-summary li")
    assert "Copy 1" in summary.text
    assert summary.select_one(".tag-changes__before").text == "Line-synced"
    assert summary.select_one(".tag-changes__after").text == "Word-synced"
    assert calls == ["/api/v2/search", "/api/get/1", "/api/get/2"]
    _apply_timing(client, _choices(client))
    assert MP4(path)["©lyr"] == [enhanced, "Another language"]


def test_first_pass_survives_a_settings_rescan_of_unchanged_files(
    client, cfg, provider, monkeypatch
):
    from dataclasses import replace

    from harmonist.web.main import _lyrics_check_if_idle

    _plain(cfg.paths.music_dir)
    _enable(client)
    app = client.app
    scan = app.state.scan_runner
    scan.refresh_now()
    calls, _ = provider

    def tick():
        _lyrics_check_if_idle(app, app.state.sync_runner, app.state.reconcile_runner, scan)

    # A pass waits for an idle library to start. Saving settings can kick off
    # a read-only rescan while its first search is in flight.
    monkeypatch.setattr(scan, "status", lambda: {"state": "scanning"})
    tick()
    finish_writes(app)
    assert not calls
    monkeypatch.setattr(scan, "status", lambda: {"state": "scanning" if calls else "done"})
    current = scan.current
    monkeypatch.setattr(
        scan, "current", lambda album: replace(current(album)) if calls else current(album)
    )
    tick()
    finish_writes(app)
    assert calls == ["/api/v2/search", "/api/get/1"]
    assert _choices(client)
