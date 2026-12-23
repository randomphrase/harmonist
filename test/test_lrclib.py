"""Only the listener's explicit selection can leave the album (#1275)."""

import hashlib
import json
import shutil
from dataclasses import replace

import httpx
import pytest
from bs4 import BeautifulSoup
from mutagen.mp4 import MP4

from harmonist import activity_store, sidecar
from harmonist.formats.m4a import ATOM_MB_ALBUM_ID, ATOM_MB_RELEASE_TRACK_ID, ATOM_MB_TRACK_ID
from harmonist.models import LyricVersion, Sidecar
from test.helpers import finish_writes, finished_message
from test.test_web import _id_for, _make_album, cfg, client  # noqa: F401


def _album(config):
    folder = _make_album(config, "Various")
    sidecar.write(folder, Sidecar(mb_release_id="rel-lyrics", notes="Keep me"))
    path = folder / "01 Track.m4a"
    for number, title in enumerate(["Missing", "Plain", "Timed", "Untagged"], 1):
        file = folder / f"0{number} Track.m4a"
        if file != path:
            shutil.copyfile(path, file)
        audio = MP4(file)
        audio[ATOM_MB_ALBUM_ID] = [b"rel-lyrics"]
        audio[ATOM_MB_RELEASE_TRACK_ID] = [f"rt-{number}".encode()]
        audio["©ART"] = ["Solo & Guest"]
        audio["aART"] = ["Various Artists"]
        audio["©alb"] = ["Local release"]
        audio["©nam"] = [title if title != "Untagged" else ""]
        if title == "Plain":
            audio["©lyr"] = ["My private words"]
        if title == "Timed":
            file.with_suffix(".lrc").write_text("[00:03]A timed line")
        audio.save()
    return folder, f"/album/{_id_for(config, folder)}/lyrics"


def _html(response):
    assert response.status_code == 200
    return BeautifulSoup(response.text, "html.parser")


def test_unmatched_files_keep_local_lyrics_but_have_no_search(client, cfg):  # noqa: F811
    folder = _make_album(cfg, "Nothing here")
    path = folder / "01 Track.m4a"
    audio = MP4(path)
    audio["©ART"], audio["©nam"], audio["©lyr"] = ["Artist"], ["Song"], ["Local words"]
    audio[ATOM_MB_TRACK_ID] = [b"recording-id"]
    audio.save()
    _provider(client, lambda request: pytest.fail("unexpected request"))
    url = f"/album/{_id_for(cfg, folder)}"
    page = _html(client.get(url))
    assert "Local words" in page.get_text()
    assert "Find lyrics" not in page.get_text()
    assert not _html(client.get(url + "/lyrics")).select("input")
    assert client.post(url + "/lyrics/1", data={"track": "forged"}).status_code == 409


def test_missing_duplicate_and_wrong_release_ids_cannot_be_searched(client, cfg):  # noqa: F811
    folder, url = _album(cfg)
    _provider(client, lambda request: pytest.fail("unexpected request"))
    key = _html(client.get(url)).select_one("input[checked]")["value"]
    audio = MP4(folder / "01 Track.m4a")
    del audio[ATOM_MB_RELEASE_TRACK_ID]
    audio[ATOM_MB_TRACK_ID] = [b"recording-only"]
    audio.save()
    audio = MP4(folder / "02 Track.m4a")
    audio[ATOM_MB_RELEASE_TRACK_ID] = [b"rt-3"]
    audio.save()
    audio = MP4(folder / "04 Track.m4a")
    audio[ATOM_MB_ALBUM_ID] = [b"other"]
    audio.save()
    assert not _html(client.get(url)).select("input")
    assert "changed" in _html(client.post(url, data={"track": key})).text
    assert client.post(url + "/1", data={"track": key}).status_code == 409


def test_only_the_selected_track_is_sent_and_preview_is_separate(client, cfg):  # noqa: F811
    folder, url = _album(cfg)
    before = {p: p.read_bytes() for p in folder.iterdir()}
    calls = []

    def respond(request):
        calls.append(request)
        if request.url.path == "/api/v2/search":
            return httpx.Response(200, json=[_record(7), _record(9, timed=True)])
        return httpx.Response(
            200,
            json={
                "id": 9,
                "instrumental": False,
                "plainLyrics": "Other text",
                "syncedLyrics": "[00:02]First <script>line</script>\n[00:04]Two\nThree\nFour",
            },
        )

    _provider(client, respond)
    form = _html(client.get(url))
    boxes = form.select('input[name="track"]')
    assert len(boxes) == 4
    assert [box.has_attr("checked") for box in boxes] == [True, True, False, False]
    assert boxes[-1].has_attr("disabled")
    assert "My private words" not in str(form)
    assert calls == []
    selected = boxes[1]["value"]
    result = _html(client.post(url, data={"track": [selected, selected]}))
    assert len(calls) == 1
    assert calls[0].url.path == "/api/v2/search"
    assert dict(calls[0].url.params) == {"artist_name": "Solo & Guest", "track_name": "Plain"}
    assert "Harmonist/" in calls[0].headers["User-Agent"]
    current = result.select_one("[data-current]")
    assert current.select_one(".art-row__who").get_text(strip=True) == "Plain"
    assert "Solo & Guest" in current.text and "Local release" not in current.text
    details = result.select_one('[data-version="9"] .art-row__facts')
    assert details.select_one("[data-album]").text == "Other release"
    assert "Line-synced" in details.text and "+" in details.text
    previews = result.select(".lyrics-preview button[hx-post]")
    assert [button["hx-post"] for button in previews] == [url + "/9", url + "/7"]
    assert "First" not in result.text
    response = client.post(previews[0]["hx-post"], data={"track": selected})
    preview = _html(response)
    assert response.headers["Cache-Control"] == "no-store"
    assert len(calls) == 2 and calls[-1].url.path == "/api/get/9"
    assert "First <script>line</script>" in preview.get_text()
    assert not preview.find("script") and "[00:02]" not in preview.text
    assert preview.select_one("button[data-read]") is not None
    assert "Four" in preview.select_one("[data-full]").text
    assert "Other text" not in preview.text
    assert {p: p.read_bytes() for p in folder.iterdir()} == before


def _record(key, *, timed=False):
    return {
        "id": key,
        "trackName": "Plain",
        "artistName": "Solo & Guest",
        "albumName": "Other release",
        "duration": 154.0,
        "instrumental": False,
        "hasSyncedLyrics": timed,
        "hasWordSync": False,
        "hasPlainLyrics": True,
    }


def _provider(browser, respond):
    from harmonist import lrclib

    browser.app.state.lrclib = lrclib.Client("test", transport=httpx.MockTransport(respond))


def _lyrics_events():
    entries = activity_store.recent(source=activity_store.Source.ACTIVITY, album_id="rel-lyrics")
    return [event for event in entries if "LRCLIB" in event.message]


def test_a_changed_track_cannot_silently_replace_the_selection(client, cfg):  # noqa: F811
    folder, url = _album(cfg)
    _provider(client, lambda request: pytest.fail("unexpected request"))
    selected = _html(client.get(url)).select_one("input[checked]")["value"]
    audio = MP4(folder / "01 Track.m4a")
    audio["©nam"] = ["Replacement"]
    audio.save()
    assert "changed" in _html(client.post(url, data={"track": selected})).text
    assert "Select" in _html(client.post(url)).text
    assert client.get(url + "/9").status_code == 405


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (httpx.Response(200, json=[]), "No results"),
        (httpx.Response(200, json=[{"id": 3}]), "invalid"),
        (httpx.Response(503, text="gateway"), "unavailable"),
        (httpx.Response(429, headers={"Retry-After": "60"}), "limit"),
    ],
)
def test_empty_search_and_service_errors_are_distinct(client, cfg, answer, message):  # noqa: F811
    _, url = _album(cfg)
    _provider(client, lambda request: answer)
    selected = _html(client.get(url)).select_one("input[checked]")["value"]
    html = _html(client.post(url, data={"track": selected}))
    assert message in html.text
    assert ("No results" in html.text) == (message == "No results")
    assert html.select_one(".lyrics-summary [data-current]") is not None
    assert html.select_one("input[checked]")["value"] == selected


def test_word_timing_and_instrumentals_are_evidence_not_selections(client, cfg):  # noqa: F811
    from harmonist.lrclib import Candidate

    _, url = _album(cfg)
    word = _record(11, timed=True) | {"hasWordSync": True}
    silent = _record(12) | {"instrumental": True, "hasPlainLyrics": False}
    _provider(
        client, lambda request: httpx.Response(200, json=[silent, _record(13, timed=True), word])
    )
    key = _html(client.get(url)).select_one("input[checked]")["value"]
    result = _html(client.post(url, data={"track": key}))
    rows = result.select("li")
    assert len(rows) == 3
    assert "Word-synced" in rows[0].text
    assert "Line-synced" in rows[1].text
    assert "Instrumental" in rows[2].text and not rows[2].find("button")
    assert not result.select(".lyrics-preview [data-read]")
    candidate = Candidate.model_validate(word)
    assert candidate.difference(155_000) == "-1 s"
    assert candidate.difference(153_750) == "+0.25 s"
    assert candidate.difference(154_000) == "Same length"
    assert not candidate.difference(None)


def test_search_and_preview_can_change_under_the_same_track_id(client, cfg):  # noqa: F811
    _, url = _album(cfg)
    versions = [_record(7)]
    words = "First draft"

    def respond(request):
        if request.url.path == "/api/v2/search":
            return httpx.Response(200, json=versions)
        assert request.url.path == "/api/get/7"
        return httpx.Response(200, json=versions[0] | {"plainLyrics": words, "syncedLyrics": None})

    _provider(client, respond)
    key = _html(client.get(url)).select_one('input[name="track"]')["value"]
    first = _html(client.post(url, data={"track": key}))
    assert [v["data-version"] for v in first.select("[data-version]")] == ["7"]
    assert (
        _html(client.post(url + "/7", data={"track": key})).select_one("[data-full]").text
        == "First draft"
    )

    versions.append(_record(8, timed=True))
    words = "Revised draft"
    second = _html(client.post(url, data={"track": key}))
    assert [v["data-version"] for v in second.select("[data-version]")] == ["8", "7"]
    assert (
        _html(client.post(url + "/7", data={"track": key})).select_one("[data-full]").text
        == "Revised draft"
    )


def test_one_query_can_suggest_different_versions_for_each_file(client, cfg):  # noqa: F811
    folder, url = _album(cfg)
    # Identical titles and artists can share one search, even though each
    # track has its own album, duration and choices.
    path = folder / "01 Track.m4a"
    audio = MP4(path)
    audio["©nam"] = ["Plain"]
    audio["©alb"] = ["Live"]
    audio.save()
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(
            200,
            json=[
                _record(4, timed=True) | {"albumName": "Local release", "duration": 25},
                _record(5, timed=True)
                | {"albumName": "Local release", "trackName": "Plain (remix)", "duration": 1},
                _record(6, timed=True) | {"albumName": "Live", "duration": 1},
                _record(7, timed=True) | {"albumName": "LOCAL   release", "duration": 2},
            ],
        )

    _provider(client, respond)
    keys = [box["value"] for box in _html(client.get(url)).select("input[checked]")]
    html = _html(client.post(url, data={"track": keys}))
    assert len(calls) == 1
    panels = html.select("[data-lyric-panel]")
    assert len(panels) == 2
    assert [p.select_one("li")["data-version"] for p in panels] == ["6", "7"]
    assert len(html.select("[data-choose]")) == 2
    assert [v["data-version"] for v in html.select("[data-suggested]")] == ["6", "7"]
    assert not html.select("[data-dont-suggest][checked]")
    for panel, key in zip(panels, keys, strict=True):
        assert panel.select_one('[data-version="6"] input')["data-dont-suggest"] == f"{key}:6"
    assert not html.select(".lyrics-preview [data-read]")
    assert all(len(p.select("li")) == 4 for p in panels)


def test_suggestions_need_a_clear_match_and_an_improvement(client, cfg):  # noqa: F811
    folder, url = _album(cfg)
    before = sidecar.read(folder)
    keys = [box["value"] for box in _html(client.get(url)).select("input:enabled")][:3]
    plain = _record(1) | {"trackName": "Missing", "duration": 1}
    timed = plain | {"id": 2, "hasSyncedLyrics": True}
    other = timed | {"id": 3}

    def suggestions(track, *records):
        _provider(client, lambda request: httpx.Response(200, json=records))
        result = _html(client.post(url, data={"track": keys[track]}))
        assert len(result.select("[data-version]")) == len(records)
        return [v["data-version"] for v in result.select("[data-suggested]")]

    assert suggestions(0, plain) == ["1"]
    assert suggestions(0, plain, timed) == ["2"]
    assert suggestions(0, timed, other) == []
    assert suggestions(0, timed | {"instrumental": True}, other | {"duration": 9}) == []
    assert (
        suggestions(0, timed | {"artistName": "Solo"}, other | {"trackName": "Missing (Live)"})
        == []
    )
    assert suggestions(1, plain | {"trackName": "Plain"}) == []
    assert suggestions(2, timed | {"trackName": "Timed"}) == []
    assert sidecar.read(folder) == before


def test_bad_candidates_do_not_discard_usable_results_or_later_tracks(client, cfg, caplog):  # noqa: F811
    _, url = _album(cfg)
    keys = [box["value"] for box in _html(client.get(url)).select("input:enabled")][:3]
    bad = _record(8) | {"duration": "Private words"}
    answers = iter([[bad, _record(7)], [bad], [_record(9)]])
    _provider(client, lambda request: httpx.Response(200, json=next(answers)))
    html = _html(client.post(url, data={"track": keys}))
    assert [v["data-version"] for v in html.select("[data-version]")] == ["7", "9"]
    rows = html.select("[data-lyric-row]")
    assert "invalid" in rows[0].select_one('[role="alert"]').text
    assert "invalid" in rows[1].select_one('[role="alert"]').text
    assert not rows[2].select('[role="alert"]')
    assert "duration" in caplog.text
    assert "Private words" not in caplog.text + html.text
    [event] = _lyrics_events()
    assert event.album_label and "invalid" in event.message and "Missing" in event.message
    assert "Private words" not in event.message


def test_invalid_response_stops_the_batch_and_pauses_automatic_preview(client, cfg):  # noqa: F811
    _, url = _album(cfg)
    keys = [box["value"] for box in _html(client.get(url)).select("input:enabled")]
    answers = iter([[_record(1)], {"error": "private payload"}])
    _provider(client, lambda request: httpx.Response(200, json=next(answers)))
    html = _html(client.post(url, data={"track": keys}))
    assert html.select_one("[data-interrupted] [data-version]")
    assert "invalid result" in html.text and "Not searched" in html.text
    [event] = _lyrics_events()
    assert "Plain" in event.message and "private payload" not in event.message


def test_throttling_stops_the_batch_and_applies_to_previews(client, cfg):  # noqa: F811
    _, url = _album(cfg)
    sent = []

    def busy(request):
        sent.append(request)
        return httpx.Response(429, headers={"Retry-After": "60"})

    _provider(client, busy)
    keys = [box["value"] for box in _html(client.get(url)).select("input[checked]")]
    result = _html(client.post(url, data={"track": keys}))
    assert len(result.select('[role="alert"]')) == 2
    [failure] = _lyrics_events()
    assert failure.level == activity_store.Level.ERROR
    assert "limit" in failure.message and "Missing" in failure.message
    assert "busy" in _html(client.post(url + "/1", data={"track": keys[0]})).text
    preview, search = _lyrics_events()
    assert "busy" in preview.message and "#1" in preview.message
    assert search == failure
    assert len(sent) == 1


def test_a_failed_request_stops_before_sending_the_rest_of_the_album(client, cfg):  # noqa: F811
    _, url = _album(cfg)
    sent = []

    def offline(request):
        sent.append(request)
        raise httpx.ReadTimeout("offline")

    _provider(client, offline)
    keys = [box["value"] for box in _html(client.get(url)).select("input[checked]")]
    result = _html(client.post(url, data={"track": keys}))
    assert "unavailable" in result.text and "Not searched" in result.text
    assert len(sent) == 1


def test_preview_rejects_wrong_or_oversized_records_and_allows_retry(client, cfg):  # noqa: F811
    _, url = _album(cfg)
    record = {"id": 2, "plainLyrics": "Plain only", "syncedLyrics": None, "instrumental": False}
    answers = iter(
        [
            httpx.Response(200, json=record | {"id": 1}),
            httpx.Response(200, json=record | {"plainLyrics": "x" * 1_048_576}),
            httpx.Response(404),
            httpx.Response(200, json=record),
        ]
    )
    _provider(client, lambda request: next(answers))
    key = _html(client.get(url)).select_one("input[checked]")["value"]
    for word in ("different", "oversized", "no longer available"):
        failed = _html(client.post(url + "/2", data={"track": key}))
        assert word in failed.text and "Plain only" not in failed.text
        assert failed.select_one("button")["hx-post"] == url + "/2"
    assert "Plain only" in _html(client.post(url + "/2", data={"track": key})).text


def test_a_missing_folder_is_not_an_empty_album(client, cfg, monkeypatch):  # noqa: F811
    from harmonist import album_files

    _, url = _album(cfg)

    def offline(paths):
        raise OSError("offline")

    monkeypatch.setattr(album_files, "for_paths", offline)
    result = _html(client.get(url))
    assert "Couldn’t read" in result.text and "No audio tracks" not in result.text
    assert result.select_one("button")["hx-get"] == url
    events = activity_store.recent(source=activity_store.Source.ACTIVITY, album_id="rel-lyrics")
    [failure] = [event for event in events if "lyrics search" in event.message]
    assert failure.level == activity_store.Level.ERROR and failure.album_label


def _apply(browser, url, key, **changes):
    response = browser.post(
        url + "/apply", data={"changes": json.dumps([{"track": key, **changes}])}
    )
    finish_writes(browser.app)
    return response


def test_preferences_follow_release_tracks_and_only_exact_versions_are_rejected(client, cfg):  # noqa: F811
    folder, url = _album(cfg)
    words = "[00:01]First line\n[00:04]Last line"
    calls = []

    def respond(request):
        calls.append(request.url.path)
        if request.url.path == "/api/v2/search":
            return httpx.Response(200, json=[_record(7, timed=True), _record(8)])
        return httpx.Response(
            200, json=_record(7, timed=True) | {"syncedLyrics": words, "plainLyrics": None}
        )

    _provider(client, respond)
    key = _html(client.get(url)).select_one("input[checked]")["value"]
    before = {p: p.read_bytes() for p in folder.iterdir() if p.suffix != ".json"}
    _html(_apply(client, url, key, pick=7, reject=[7]))
    assert calls == ["/api/get/7"]
    assert MP4(folder / "01 Track.m4a")["©lyr"] == [words]
    assert all(
        p.read_bytes() == content for p, content in before.items() if p.name != "01 Track.m4a"
    )
    stored = sidecar.read(folder)
    assert stored.notes == "Keep me"
    assert stored.lrclib["rt-1"] == (LyricVersion(7, hashlib.sha256(words.encode()).hexdigest()),)
    raw = sidecar.sidecar_path(folder).read_text()
    assert json.loads(raw)["lrclib"] == {
        "rt-1": {
            "rejected": [{"record_id": 7, "digest": hashlib.sha256(words.encode()).hexdigest()}]
        }
    }
    assert "First line" not in raw and "01 Track" not in raw
    (folder / "01 Track.m4a").rename(folder / "01 Renamed.m4a")
    key = _html(client.get(url)).select_one("input[name=track]")["value"]
    assert len(calls) == 1
    unchanged = _html(client.post(url, data={"track": key}))
    assert unchanged.select_one(
        '[data-version="7"]:not([data-picked]) [data-dont-suggest][checked]'
    )
    assert calls == ["/api/get/7", "/api/v2/search", "/api/get/7"]
    words = words.replace("00:04", "00:05")
    corrected = _html(client.post(url, data={"track": key}))
    assert corrected.select_one('[data-version="7"] [data-dont-suggest]:not([checked])')
    assert not corrected.select("[data-picked], [data-suggested]")
    assert "Updated" in corrected.text
    assert sidecar.read(folder) == stored
    _html(_apply(client, url, key, clear=True))
    assert "lrclib" not in json.loads(sidecar.sidecar_path(folder).read_text())


def test_rejected_version_is_skipped_until_corrected(client, cfg):  # noqa: F811
    _, url = _album(cfg)
    match = _record(7, timed=True) | {"trackName": "Missing", "duration": 1}
    alternative = match | {"id": 8, "hasSyncedLyrics": False}
    words = "Draft"

    def respond(request):
        if request.url.path == "/api/v2/search":
            return httpx.Response(200, json=[match, alternative])
        return httpx.Response(200, json=match | {"plainLyrics": words, "syncedLyrics": None})

    _provider(client, respond)

    def key():
        return _html(client.get(url)).select_one("input[checked]")["value"]

    def search():
        return _html(client.post(url, data={"track": key()}))

    _html(_apply(client, url, key(), reject=[7]))
    assert search().select_one("[data-suggested]")["data-version"] == "8"
    words = "Correction"
    assert search().select_one("[data-suggested]")["data-version"] == "7"


def test_apply_cannot_substitute_new_words_or_clobber_a_concurrent_rejection(client, cfg):  # noqa: F811
    folder, url = _album(cfg)
    key = _html(client.get(url)).select_one("input[checked]")["value"]
    before = sidecar.read(folder)
    assert before is not None
    words = "Original"

    def respond(request):
        return httpx.Response(200, json=_record(7) | {"plainLyrics": words, "syncedLyrics": None})

    _provider(client, respond)
    preview = _html(client.post(url + "/7", data={"track": key}))
    seen = {"7": preview.select_one("[data-digest]")["data-digest"]}
    words = "Correction"
    failed = _apply(client, url, key, reject=[7], seen=seen)
    assert failed.headers["HX-Retarget"] == "#lyrics-apply-error"
    assert "changed" in failed.text
    assert sidecar.read(folder) == before

    # A second tab saves while this request is waiting on LRCLIB.
    other = replace(before, lrclib={"rt-1": (LyricVersion(8, "a" * 64),)})

    def concurrent(request):
        sidecar.write(folder, other)
        return respond(request)

    _provider(client, concurrent)
    _html(_apply(client, url, key, pick=7))
    assert "changed" in finished_message()
    assert "©lyr" not in MP4(folder / "01 Track.m4a")
    assert sidecar.read(folder) == other
    _provider(client, lambda request: pytest.fail("stale changes must stay local"))
    assert "changed" in _apply(client, url, key, reject=[7]).text
    assert _apply(client, url, key, pick=-1).status_code == 422
    assert sidecar.read(folder) == other


def test_provider_failure_leaves_the_whole_batch_untouched(client, cfg):  # noqa: F811
    folder, url = _album(cfg)
    keys = [box["value"] for box in _html(client.get(url)).select("input[checked]")]
    answers = iter(
        [
            httpx.Response(200, json=_record(7) | {"plainLyrics": "Words", "syncedLyrics": None}),
            httpx.Response(404),
        ]
    )
    _provider(client, lambda request: next(answers))
    edits = [{"track": keys[0], "pick": 7}, {"track": keys[1], "reject": [8]}]
    failed = client.post(url + "/apply", data={"changes": json.dumps(edits)})
    assert "Nothing applied" in failed.text
    assert "©lyr" not in MP4(folder / "01 Track.m4a")
    assert not sidecar.read(folder).lrclib
    [event] = _lyrics_events()
    assert "no longer available" in event.message


def test_only_rejected_versions_are_read_and_validated(tmp_path):
    path = sidecar.sidecar_path(tmp_path)
    sidecar.write(tmp_path, Sidecar(mb_release_id="rel"))
    raw = json.loads(path.read_text())
    assert raw["schema_version"] == 1 and "lrclib" not in raw
    assert sidecar.read(tmp_path).lrclib == {}
    raw["lrclib"] = {"rt": {"choice": {"record_id": 3, "digest": "b" * 64}}}
    path.write_text(json.dumps(raw))
    assert sidecar.read(tmp_path).lrclib == {}
    raw["lrclib"] = {"rt": {"rejected": [{"record_id": 3, "digest": "b" * 64}]}}
    path.write_text(json.dumps(raw))
    assert sidecar.read(tmp_path).lrclib == {"rt": (LyricVersion(3, "b" * 64),)}
    for bad in ({"record_id": True, "digest": "a" * 64}, {"record_id": 3, "digest": "not-a-hash"}):
        raw["lrclib"] = {"rt": {"rejected": [bad]}}
        path.write_text(json.dumps(raw))
        with pytest.raises(sidecar.InvalidSidecarError):
            sidecar.read(tmp_path)


def test_decisions_write_only_the_owning_folder_and_audit_changes(client, cfg):  # noqa: F811
    from harmonist import activity_store, scanner

    first, url = _album(cfg)
    second = first.with_name("Other disc")
    second.mkdir()
    (first / "02 Track.m4a").rename(second / "02 Track.m4a")
    sidecar.write(second, Sidecar(mb_release_id="rel-lyrics", notes="Disc two"))
    original = sidecar.sidecar_path(first).read_bytes()
    boxes = _html(client.get(url)).select("input[checked]")
    key = next(b["value"] for b in boxes if "Plain" in b.parent.text)
    _provider(
        client,
        lambda request: httpx.Response(
            200, json=_record(7) | {"plainLyrics": "Secret words", "syncedLyrics": None}
        ),
    )
    _html(_apply(client, url, key, reject=[7]))
    assert sidecar.sidecar_path(first).read_bytes() == original
    assert sidecar.read(second).notes == "Disc two"
    assert list(sidecar.read(second).lrclib) == ["rt-2"]
    assert (
        next(iter(scanner.scan(cfg.paths.music_dir))).sidecar.lrclib == sidecar.read(second).lrclib
    )
    # An identical decision from the new form does not rewrite or re-audit.
    saved_path = sidecar.sidecar_path(second)
    inode = saved_path.stat().st_ino
    boxes = _html(client.get(url)).select("input[checked]")
    key = next(b["value"] for b in boxes if "Plain" in b.parent.text)
    _html(_apply(client, url, key, reject=[7]))
    assert saved_path.stat().st_ino == inode
    events = activity_store.recent(50, source=activity_store.Source.AUDIT)
    changes = [e for e in events if "lrclib=" in e.message]
    assert len(changes) == 1 and "rt-2" in changes[0].message
    assert changes[0].album_id == "rel-lyrics" and "Secret words" not in changes[0].message


def test_vanished_rejected_version_does_not_block_a_new_candidate(client, cfg):  # noqa: F811
    folder, url = _album(cfg)
    key = _html(client.get(url)).select_one("input[checked]")["value"]
    _provider(
        client,
        lambda request: httpx.Response(
            200, json=_record(7) | {"plainLyrics": "Old", "syncedLyrics": None}
        ),
    )
    _html(_apply(client, url, key, reject=[7]))
    stored = sidecar.read(folder)
    key = _html(client.get(url)).select_one("input[checked]")["value"]

    def respond(request):
        if request.url.path == "/api/v2/search":
            return httpx.Response(200, json=[_record(7), _record(8, timed=True)])
        assert request.url.path == "/api/get/7"
        return httpx.Response(404)

    _provider(client, respond)
    result = _html(client.post(url, data={"track": key}))
    assert "no longer available" in result.select_one('[role="alert"]').text
    assert [item["data-version"] for item in result.select("[data-version]")] == ["8"]
    assert sidecar.read(folder) == stored


def test_ambiguous_embedded_fields_only_allow_preferences(client, cfg):  # noqa: F811
    folder, url = _album(cfg)
    file = folder / "02 Track.m4a"
    audio = MP4(file)
    audio["©lyr"] = ["One", "Two"]
    audio.save()
    original = file.read_bytes()
    record = _record(7, timed=True) | {"duration": 1}
    calls = []

    def respond(request):
        calls.append(request.url.path)
        if request.url.path == "/api/v2/search":
            return httpx.Response(200, json=[record])
        return httpx.Response(
            200, json=record | {"syncedLyrics": "[00:01]New", "plainLyrics": None}
        )

    _provider(client, respond)
    key = _html(client.get(url)).select("input[name=track]")[1]["value"]
    result = _html(client.post(url, data={"track": key}))
    assert result.select_one("[data-locked] [data-choose][disabled]")
    assert not result.select("[data-picked]")
    assert "HX-Retarget" in _apply(client, url, key, pick=7).headers
    assert calls == ["/api/v2/search"]
    _html(_apply(client, url, key, reject=[7]))
    assert sidecar.read(folder).lrclib["rt-2"][0].record_id == 7
    assert file.read_bytes() == original
