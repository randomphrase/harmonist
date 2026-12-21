"""Only the listener's explicit selection can leave the album (#1275)."""

import shutil

import httpx
import pytest
from bs4 import BeautifulSoup
from mutagen.mp4 import MP4

from test.test_web import _id_for, _make_album, cfg, client  # noqa: F401


def _album(config):
    folder = _make_album(config, "Various")
    path = folder / "01 Track.m4a"
    for number, title in enumerate(["Missing", "Plain", "Timed", "Untagged"], 1):
        file = folder / f"0{number} Track.m4a"
        if file != path:
            shutil.copyfile(path, file)
        audio = MP4(file)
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


def test_chooser_needs_no_local_lyrics_or_service(client, cfg):  # noqa: F811
    folder = _make_album(cfg, "Nothing here")
    page = _html(client.get(f"/album/{_id_for(cfg, folder)}"))
    assert "Find lyrics" in page.get_text()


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
    assert "Line-synced" in result.text and "Local release" in result.text
    assert "Other release" in result.text and "+" in result.text
    previews = result.select('button[hx-post*="/lyrics/"]')
    assert [button["hx-post"] for button in previews] == [url + "/9", url + "/7"]
    assert "First" not in result.text
    response = client.post(previews[0]["hx-post"])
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
    assert _html(client.post(url + "/7")).select_one("[data-full]").text == "First draft"

    versions.append(_record(8, timed=True))
    words = "Revised draft"
    second = _html(client.post(url, data={"track": key}))
    assert [v["data-version"] for v in second.select("[data-version]")] == ["8", "7"]
    assert _html(client.post(url + "/7")).select_one("[data-full]").text == "Revised draft"


def test_the_chooser_orders_timed_versions_for_each_file_without_choosing(client, cfg):  # noqa: F811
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
    assert not html.select("[data-picked], [data-next]:not([hidden])")
    assert not html.select("[data-dont-suggest][checked]")
    for panel, key in zip(panels, keys, strict=True):
        assert panel.select_one('[data-version="6"] input')["data-dont-suggest"] == f"{key}:6"
    assert not html.select(".lyrics-preview [data-read]")
    assert all(len(p.select("li")) == 4 for p in panels)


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
    assert "busy" in _html(client.post(url + "/1")).text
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
    for word in ("different", "oversized", "no longer available"):
        failed = _html(client.post(url + "/2"))
        assert word in failed.text and "Plain only" not in failed.text
        assert failed.select_one("button")["hx-post"] == url + "/2"
    assert "Plain only" in _html(client.post(url + "/2")).text


def test_a_missing_folder_is_not_an_empty_album(client, cfg, monkeypatch):  # noqa: F811
    from harmonist import album_files

    _, url = _album(cfg)

    def offline(paths):
        raise OSError("offline")

    monkeypatch.setattr(album_files, "for_paths", offline)
    result = _html(client.get(url))
    assert "Couldn’t read" in result.text and "No audio tracks" not in result.text
    assert result.select_one("button")["hx-get"] == url
