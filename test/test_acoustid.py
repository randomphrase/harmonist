"""Independent AcoustID evidence (#1263). No external requests or user music."""

from __future__ import annotations

import asyncio
import gzip
import shutil
import tomllib
import wave
from ctypes.util import find_library
from datetime import UTC, datetime
from urllib.parse import parse_qs

import httpx
import pytest
from mutagen.mp4 import MP4

from harmonist import acoustid, activity_store, config, fingerprint_preview, mb_cache, mb_lookup
from test.test_web import (
    _make_tagged_album,
    _post_settings,
    _release_for_match,
    cfg,
    client,
)

# pytest discovers these two fixtures in this module.
__all__ = ["cfg", "client"]
ALBUM = "/album/rel-inspect"
URL = ALBUM + "/acoustid"
AID = "02c73fa7-6f37-4c3e-8f3e-86e91c0e391b"
EXPECTED = "5ab9cc22-0454-44dc-b39a-8d130a2bc737"
OTHER = "2812ee85-6d7d-457d-9538-680d00a8a338"


def _release(*recordings):
    release = _release_for_match("rel-inspect", n_tracks=len(recordings))
    for track, recording in zip(release["medium-list"][0]["track-list"], recordings, strict=True):
        track["recording"]["id"] = recording
    activity_store.store_release(release["id"], mb_cache._key(mb_lookup.RELEASE_INCLUDES), release)


def _enable(client):
    return _post_settings(client, acoustid_user_key=" userXYZ ")


@pytest.fixture
def album(client, cfg):
    folder = _make_tagged_album(cfg, "Inspect", mbid="rel-inspect", tagged_at=datetime.now(UTC))
    _release(EXPECTED)
    return folder


def _result(*ids):
    return {
        "status": "ok",
        "results": [{"id": AID, "score": 0.984, "recordings": [{"id": i} for i in ids]}],
    }


@pytest.fixture
def calls(monkeypatch):
    decoded, requests = [], []
    responses = [_result(EXPECTED, OTHER)]

    async def calculate(path):
        decoded.append(path.name)
        return acoustid.Fingerprint(duration=201, fingerprint="AQAAsecret")

    async def post(self, url, **kwargs):
        req = self.build_request("POST", url, **kwargs)
        requests.append(req)
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return httpx.Response(200, json=response, request=req)

    monkeypatch.setattr(acoustid, "calculate", calculate)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    return decoded, requests, responses


def test_personal_key_is_visible_in_settings_and_clearable(client, cfg, album, calls):
    from bs4 import BeautifulSoup

    settings = BeautifulSoup(client.get("/settings").text, "html.parser")
    section = settings.select_one('section[aria-labelledby="services-heading"]')
    assert section is not None
    field = section.select_one('input[name="acoustid_user_key"]')
    assert field is not None
    assert field["type"] == "text" and field["value"] == ""
    assert field["autocomplete"] == "off" and field["spellcheck"] == "false"
    assert field.has_attr("data-1p-ignore")
    assert field["data-bwignore"] == field["data-lpignore"] == "true"
    assert field["data-form-type"] == "other"
    assert section.select_one('a[href="https://acoustid.org/api-key"]')
    assert 'id="album-acoustid"' not in client.get(ALBUM).text
    assert client.post(URL).status_code == 404
    assert "Settings saved" in _enable(client).text
    assert 'id="album-acoustid"' in client.get(ALBUM).text
    settings = BeautifulSoup(client.get("/settings").text, "html.parser")
    assert settings.select_one('input[name="acoustid_user_key"][value="userXYZ"]')
    assert "userXYZ" not in client.get(ALBUM).text
    # A form predating this field, or the old blank password field, keeps the key.
    _post_settings(client)
    _post_settings(client, acoustid_user_key="")
    saved = tomllib.loads((cfg.paths.config_dir / "harmonist.toml").read_text())
    assert saved["acoustid"] == {"user_key": "userXYZ"}
    assert "Check audio" in client.get(URL).text
    _post_settings(client, acoustid_key_shown="1", acoustid_user_key="")
    assert client.post(URL).status_code == 404
    assert tomllib.loads((cfg.paths.config_dir / "harmonist.toml").read_text())["acoustid"] == {
        "user_key": ""
    }
    assert not calls[0] and not calls[1]


def test_saving_an_unchanged_personal_key_keeps_it_out_of_the_file(client, cfg, monkeypatch):
    monkeypatch.setenv("HARMONIST_ACOUSTID_USER_KEY", "envKey")
    cfg.acoustid = config.load(data={"paths": cfg.paths.model_dump()}).acoustid
    _post_settings(client, acoustid_key_shown="1", acoustid_user_key="envKey")
    assert client.app.state.cfg.acoustid.user_key == "envKey"
    saved = tomllib.loads((cfg.paths.config_dir / "harmonist.toml").read_text())
    assert "user_key" not in saved.get("acoustid", {})


@pytest.mark.parametrize("override", [None, "envApp"])
def test_settings_preserve_the_server_application_key(
    client, cfg, album, calls, monkeypatch, override
):
    path = cfg.paths.config_dir / "harmonist.toml"
    path.write_text('[acoustid]\napp_key = "fileApp"\n')
    monkeypatch.delenv("HARMONIST_ACOUSTID_USER_KEY", raising=False)
    monkeypatch.setenv("HARMONIST_ACOUSTID_APP_KEY", override or "")
    cfg.acoustid = config.load(
        data={"paths": cfg.paths.model_dump(), **tomllib.loads(path.read_text())}
    ).acoustid
    assert not cfg.acoustid.enabled
    # An old Settings tab must not be able to overwrite the server's key.
    _post_settings(client, acoustid_app_key="staleForm", acoustid_user_key="userXYZ")
    assert tomllib.loads(path.read_text())["acoustid"] == {
        "app_key": "fileApp",
        "user_key": "userXYZ",
    }
    assert client.post(URL).status_code == 200
    assert calls[1][0].headers["Acoustid-App-Key"] == (override or "fileApp")


def test_inspect_only_on_request_then_reuse_audio_and_rejudge_links(client, album, calls):
    _enable(client)
    decoded, requests, responses = calls
    before = {f: f.read_bytes() for f in album.iterdir()}
    first = client.post(URL)
    assert first.status_code == 200
    assert f"https://acoustid.org/track/{AID}" in first.text
    assert f"https://musicbrainz.org/recording/{OTHER}" in first.text
    assert "Same recording" in first.text and "Also linked" in first.text
    assert "Other results" in first.text
    assert "0.984" in first.text
    (req,) = requests
    assert str(req.url) == "https://api.acoustid.org/v2/lookup"
    assert req.headers["Acoustid-User-Key"] == "userXYZ"
    assert req.headers["Acoustid-App-Key"] == acoustid.APPLICATION_KEY
    assert parse_qs(gzip.decompress(req.content).decode()) == {
        "duration": ["201"],
        "meta": ["recordings"],
        "fingerprint": ["AQAAsecret"],
    }
    assert all(
        secret not in first.text for secret in ["AQAAsecret", "userXYZ", acoustid.APPLICATION_KEY]
    )
    assert "Also linked" in client.get(URL).text
    _release(AID)
    assert "Different recording" in client.get(URL).text
    assert len(requests) == 1
    responses.append({"status": "ok", "results": []})
    assert "No matching fingerprint" in client.post(URL).text
    assert len(requests) == 2 and decoded == ["01 Track.m4a"]
    assert {f: f.read_bytes() for f in album.iterdir()} == before
    (album / "01 Track.m4a").touch()
    assert "No matching fingerprint" not in client.get(URL).text
    responses.append(_result())
    assert "Audio matched, no recording linked" in client.post(URL).text
    assert len(decoded) == 2


def test_independent_results_repeated_recordings_and_retry(client, album, calls):
    _enable(client)
    second = album / "02 Track.m4a"
    shutil.copy(album / "01 Track.m4a", second)
    audio = MP4(second)
    audio["----:com.apple.iTunes:MusicBrainz Release Track Id"] = [b"rt-2"]
    audio.save()
    _release(EXPECTED, EXPECTED)
    decoded, _, responses = calls
    responses[:] = [httpx.ReadTimeout("offline"), _result(EXPECTED)]
    result = client.post(URL).text
    assert "Lookup failed" in result and "Check failed" in result
    assert "Same recording" in result and "1 track couldn’t be compared." in result
    assert "Different recording" not in result
    responses.extend([_result(EXPECTED), _result(EXPECTED)])
    result = client.post(URL).text
    assert "Lookup failed" not in result
    assert result.count('title="Same recording"') == 2
    assert "Both tracks are consistent with their MusicBrainz recordings." in result
    assert len(decoded) == 2


@pytest.mark.skipif(not shutil.which("fpcalc"), reason="optional Chromaprint CLI")
def test_real_fpcalc_reads_a_local_file(tmp_path):
    path = tmp_path / "audio sample.wav"
    with wave.open(str(path), "wb") as f:
        f.setparams((1, 2, 11025, 0, "NONE", ""))
        f.writeframes(b"\x00\x04\x55\x14\xab\x80" * 3675 * 16)
    answer = asyncio.run(acoustid.calculate(path))
    assert answer.duration == 16 and answer.fingerprint
    if find_library("chromaprint"):
        stripes = fingerprint_preview.colours(answer.fingerprint)
        assert len(stripes) == 24 and all(len(bytes.fromhex(s)) == 3 for s in stripes)
        assert stripes == fingerprint_preview.colours(answer.fingerprint)


def test_async_fingerprint_yields_to_health_and_reaps_child_on_cancel(client, album, monkeypatch):
    """The child is held inside communicate on the very loop serving health."""
    _enable(client)

    async def exercise():
        entered = asyncio.Event()
        killed = asyncio.Event()
        reaped = asyncio.Event()

        class Child:
            returncode = None

            async def communicate(self):
                entered.set()
                await asyncio.Event().wait()

            def kill(self):
                killed.set()

            async def wait(self):
                reaped.set()

        async def spawn(*args, **kwargs):
            assert args[0] == "fpcalc"
            return Child()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=client.app),
            base_url="http://127.0.0.1",
            headers={"HX-Request": "true"},
        ) as browser:
            pending = asyncio.create_task(browser.post(URL))
            try:
                await asyncio.wait_for(entered.wait(), 3)
                assert (await asyncio.wait_for(browser.get("/healthz"), 2)).status_code == 200
                assert "Another audio check" in (await asyncio.wait_for(browser.post(URL), 2)).text
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            assert killed.is_set() and reaped.is_set()

    client.portal.call(exercise)


def test_busy_service_backs_off_across_requests(client, album, monkeypatch):
    _enable(client)
    clock = [100.0]
    attempts = []

    async def calculate(path):
        return acoustid.Fingerprint(duration=42, fingerprint="AQAB")

    async def busy(self, url, **kwargs):
        attempts.append(clock[0])
        return httpx.Response(
            429, headers={"Retry-After": "7"}, request=self.build_request("POST", url)
        )

    from types import SimpleNamespace

    monkeypatch.setattr(acoustid, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(acoustid, "calculate", calculate)
    monkeypatch.setattr(httpx.AsyncClient, "post", busy)
    for now in [100, 106, 108, 116, 120]:
        clock[0] = now
        assert "AcoustID is busy" in client.post(URL).text
    assert attempts == [100, 108, 120]


def test_failed_refresh_keeps_evidence_and_reports_failure(client, album, calls):
    _enable(client)
    _, _, responses = calls
    assert AID in client.post(URL).text
    responses.append([])
    retry = client.post(URL)
    assert "Lookup failed" in retry.text and AID in retry.text
    assert "Showing the result from" in retry.text
    assert "Show fingerprint details" not in retry.text
    assert "1 track couldn’t be compared." in retry.text


def test_no_assignment_does_not_guess_by_position(client, album, calls):
    _enable(client)
    _release(EXPECTED, OTHER)
    track = MP4(album / "01 Track.m4a")
    del track["----:com.apple.iTunes:MusicBrainz Release Track Id"]
    track.save()
    result = client.post(URL)
    assert "No assigned recording" in result.text
    assert AID in result.text


def test_invalid_key_does_not_leak(client):
    result = _post_settings(client, acoustid_user_key="bad secret")
    assert "Invalid AcoustID key" in result.text
    assert "bad secret" not in result.text


def test_replaced_file_during_decode_is_not_sent(client, album, calls, monkeypatch):
    _enable(client)

    async def replaced(path):
        # Simulate a concurrent edit by another tool between the two stat reads.
        path.touch()
        return acoustid.Fingerprint(duration=40, fingerprint="AQAA")

    monkeypatch.setattr(acoustid, "calculate", replaced)
    assert "File changed during the check" in client.post(URL).text
    assert not calls[1]


def test_unknown_release_distinct_from_unassigned_file(client, album, calls, monkeypatch):
    _enable(client)

    async def missing(mbid, store):
        return None

    monkeypatch.setattr(mb_cache, "stored_release_async", missing)
    result = client.post(URL).text
    assert "No saved MusicBrainz release" in result
    assert "No assigned recording" not in result
    assert AID in result and OTHER in result


def test_key_error_stops_remaining_files_and_hides_provider_text(client, album, calls):
    _enable(client)
    shutil.copy(album / "01 Track.m4a", album / "02 Track.m4a")
    decoded, requests, responses = calls
    responses[:] = [{"status": "error", "error": {"code": 21, "message": "userXYZ"}}]
    result = client.post(URL).text
    assert "Check your personal key in Settings" in result and "userXYZ" not in result
    assert len(decoded) == len(requests) == 1


def test_audio_columns_keep_local_tags_lookup_and_assigned_recording_separate(
    client, album, calls, monkeypatch
):
    from bs4 import BeautifulSoup

    _enable(client)
    path = album / "01 Track.m4a"
    local = MP4(path)
    local["trkn"] = [(7, 9)]
    local["©nam"] = ["My local title"]
    local["©ART"] = ["My artist"]
    local.save()
    release = _release_for_match("rel-inspect", n_tracks=1)
    release["medium-list"][0]["track-list"][0]["recording"].update(
        id=EXPECTED, title="Recording on the release"
    )
    activity_store.store_release(release["id"], mb_cache._key(mb_lookup.RELEASE_INCLUDES), release)
    _, _, responses = calls
    monkeypatch.setattr(fingerprint_preview, "colours", lambda _: [])
    responses[0]["results"][0]["recordings"][0]["title"] = "Title from AcoustID"
    table = BeautifulSoup(client.post(URL).text, "html.parser").find("table")
    file, score, detected, assigned = table.select_one("tbody tr").find_all(
        ["th", "td"], recursive=False
    )
    assert score.select_one(f'a[href$="/{AID}"]').text.strip() == "0.984 ↗"
    assert not detected.select_one('a[href^="https://acoustid.org/track/"]')
    assert "07 My local title" in file.get_text(" ", strip=True) and "My artist" in file.text
    assert file.select_one(".track-filename").text == "01 Track.m4a"
    assert not file.find("a") and file.select_one('[title="01 Track.m4a"]')
    assert detected.select_one(f'a[href$="/{EXPECTED}"]').text == "Title from AcoustID"
    assert assigned.select_one(f'a[href$="/{EXPECTED}"]').text == "Recording on the release"
    assert "Artist" in assigned.text and "My artist" not in assigned.text
    assert not table.select_one(".audio-different")
    assert "This track is consistent with its MusicBrainz recording." in client.get(URL).text


def test_table_highlights_only_exclusive_differences_and_retains_all_links(
    client, album, calls, monkeypatch
):
    from bs4 import BeautifulSoup

    _enable(client)
    _, _, responses = calls
    monkeypatch.setattr(fingerprint_preview, "colours", lambda _: ["abcdef"])
    response = _result(OTHER)
    response["results"][0]["recordings"][0].update(
        title="The other track", artists=[{"name": "Other artist"}]
    )
    response["results"].append({"id": OTHER, "score": 0.927, "recordings": [{"id": AID}]})
    multiple = _result(OTHER)
    multiple["results"].append({"id": OTHER, "score": 0.927, "recordings": [{"id": EXPECTED}]})
    responses[:] = [response, multiple, {"status": "ok", "results": []}]

    def table():
        return BeautifulSoup(client.post(URL).text, "html.parser").find("table")

    first = table()
    assert "01 Track.m4a" in first.select_one("tbody th").text
    assert "Track 1" in first.text and "Artist" in first.text
    assert "The other track" in first.text and "Other artist" in first.text
    assert first.select_one("tbody.audio-different")
    assert len(first.select("tbody tr")) == 2
    assert not first.select_one("summary")
    assert "1 possible mismatch." in client.get(URL).text
    assert first.select_one(f'a[href="https://acoustid.org/mbid/{EXPECTED}"]')
    for mbid, name in [(EXPECTED, "Track 1"), (OTHER, "The other track")]:
        href = f'[href="https://musicbrainz.org/recording/{mbid}"]'
        assert first.select_one(f"a{href}").get_text(strip=True) == name
        anchor = first.select_one(f"a.audio-uuid{href}")
        assert anchor.text.strip() == mbid[:8] + "…" and mbid in anchor["title"]
    assert AID[:8] + "…" in first.text
    assert first.select_one('a[href^="https://acoustid.org/track/"]')
    second = table()
    assert not second.select_one(".audio-different") and OTHER[:8] in second.text
    assert len(second.select("tbody tr")) == 2 and second.select_one("tbody th")["rowspan"] == "2"
    assert second.select_one(".audio-expected")["rowspan"] == "2"
    assert len(second.select("svg.audio-strip")) == 1
    assert second.select_one("tbody .audio-fingerprint")["rowspan"] == "2"
    scores = second.select(".audio-score a:not(.audio-uuid)")
    assert [(a["href"], a.text.strip()) for a in scores] == [
        (f"https://acoustid.org/track/{OTHER}", "0.927 ↗"),
        (f"https://acoustid.org/track/{AID}", "0.984 ↗"),
    ]
    third = table()
    assert not third.select_one(".audio-different") and "No matching fingerprint" in third.text
    assert not third.select(".audio-score a")
