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

from harmonist import (
    acoustid,
    activity_store,
    album_files,
    config,
    fingerprint_preview,
    mb_cache,
    mb_lookup,
)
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
        if isinstance(response, httpx.Response):
            response.request = req
            return response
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
    assert "1 other linked recording" in first.text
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
    assert "Expected recording not listed" in client.get(URL).text
    assert len(requests) == 1
    responses.append({"status": "ok", "results": []})
    assert "No matching fingerprint" in client.post(URL).text
    assert len(requests) == 2 and decoded == ["01 Track.m4a"]
    assert {f: f.read_bytes() for f in album.iterdir()} == before
    (album / "01 Track.m4a").touch()
    assert "No matching fingerprint" not in client.get(URL).text
    responses.append(_result())
    unlinked = client.post(URL).text
    assert "Fingerprint matched, no recording linked" in unlinked
    assert f"https://acoustid.org/mbid/{AID}" in unlinked
    assert len(decoded) == 2


def test_independent_results_repeated_recordings_and_retry(client, album, calls):
    from bs4 import BeautifulSoup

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
    page = BeautifulSoup(result, "html.parser")
    first, second_row = page.select("#audio-table tbody")
    assert "Lookup failed" in first.select_one(".audio-detected").text
    assert "Check failed" not in first.text
    assert not second_row.select_one("[role=alert]")
    assert len(page.select("[role=alert]")) == 1
    assert "Same recording" in result and "1 track couldn’t be compared." in result
    assert "Expected recording not listed" not in result
    assert "https://acoustid.org/mbid/" not in result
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


@pytest.mark.skipif(not shutil.which("fpcalc"), reason="optional Chromaprint CLI")
def test_fpcalc_distinguishes_a_missing_file_from_invalid_input(tmp_path):
    path = tmp_path / "sample.m4a"
    with pytest.raises(acoustid.InspectionError, match="file was not found"):
        asyncio.run(acoustid.calculate(path))
    path.write_bytes(b"not audio")
    with pytest.raises(acoustid.InspectionError, match="invalid data"):
        asyncio.run(acoustid.calculate(path))


@pytest.mark.parametrize(
    ("code", "diagnostic", "reason"),
    [
        (2, b"Empty fingerprint", "too little audio"),
        (
            3,
            b"Error reading from the audio source (Invalid data found when processing input)",
            "Fingerprinting stopped because the decoder found invalid audio data.",
        ),
        (2, b"Could not open the input file (Permission denied)", "permission denied"),
        (2, b"Could not find any audio stream in the file", "no audio stream"),
        (2, b"Could not open the codec (Decoder not found)", "audio decoder"),
        (3, b"Error reading from the audio source (Input/output error)", "input/output error"),
        (3, b"Error decoding audio frame (End of file)", "end of file"),
        (
            2,
            b"Error decoding the audio source (Invalid data found when processing input)",
            "couldn’t decode the audio (invalid data)",
        ),
        (2, b"Coud not find stream information in the file", "stream information"),
        (-9, b"", "signal 9"),
        (2, b"unexpected /private/file.m4a \xff", "exit code 2"),
        (0, b"", "unusable fingerprint"),
    ],
)
def test_fpcalc_failure_is_local_and_safe(tmp_path, monkeypatch, code, diagnostic, reason):
    class Child:
        returncode = code

        async def communicate(self):
            return b"not-json", b"ERROR: " + diagnostic + b"\n"

    async def spawn(*args, **kwargs):
        return Child()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(acoustid.InspectionError) as error:
        asyncio.run(acoustid.calculate(tmp_path / "track.m4a"))
    assert reason in str(error.value)
    assert "/private" not in str(error.value)


def test_decode_failure_survives_reload_and_retry_checks_only_missing_fingerprint(
    client, album, monkeypatch, caplog
):
    _enable(client)
    second = album / "02 Track.m4a"
    shutil.copy(album / "01 Track.m4a", second)
    audio = MP4(second)
    audio["----:com.apple.iTunes:MusicBrainz Release Track Id"] = [b"rt-2"]
    audio.save()
    _release(EXPECTED, EXPECTED)
    decoded: list[str] = []
    sent: list[str] = []

    class Child:
        returncode = 0

        async def communicate(self):
            result = b'{"duration":200,"fingerprint":"AQAB"}'
            if len(decoded) == 1:
                self.returncode = 3
                return result, (
                    b"private details\nERROR: Error decoding audio frame "
                    b"(Invalid data found when processing input)\nERROR: Empty fingerprint\n"
                )
            return result, b""

    async def spawn(*args, **kwargs):
        decoded.append(args[-1])
        return Child()

    async def inspect(path):
        assert path == album / "01 Track.m4a"
        return []

    async def post(self, url, **kwargs):
        sent.append(url)
        return httpx.Response(200, json=_result(EXPECTED), request=self.build_request("POST", url))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(acoustid.audio_damage, "inspect", inspect)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    for page in (client.post(URL), client.get(URL)):
        assert "couldn’t decode an audio frame (invalid data)" in page.text
        assert "AcoustID checked" in page.text and "Last lookup" not in page.text
        assert "private details" not in page.text
        assert "1 track couldn’t be compared" in page.text
        assert "Same recording" in page.text
    assert "private details" not in caplog.text
    (event,) = [
        e
        for e in activity_store.album_history("rel-inspect")
        if e.source == activity_store.Source.ACTIVITY
    ]
    assert event.album_label and "Inspect" in event.album_label
    assert "01 Track.m4a" in event.message and "invalid data" in event.message
    assert "private details" not in event.message
    assert len(decoded) == 2 and len(sent) == 1
    assert _counts(client) == {"Check failed": 1}
    assert "Both tracks are consistent" in client.post(URL).text
    assert decoded == [str(album / "01 Track.m4a"), str(second), str(album / "01 Track.m4a")]
    assert _counts(client) == {"All agree": 1}


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (httpx.ReadTimeout("userXYZ"), "timed out"),
        (httpx.ConnectError("userXYZ"), "connect to AcoustID"),
        (httpx.Response(502, text="userXYZ"), "HTTP 502"),
        ({"status": "ok", "results": "userXYZ"}, "invalid response"),
    ],
)
def test_manual_lookup_failure_links_activity_and_history(client, album, calls, failure, reason):
    from bs4 import BeautifulSoup

    _enable(client)
    calls[2][:] = [failure]
    for page in (client.post(URL), client.get(URL)):
        assert reason in page.text and "userXYZ" not in page.text
    feed = BeautifulSoup(client.get("/activity").text, "html.parser")
    link = feed.select_one(f'a[href="{ALBUM}"]')
    assert link and "Inspect" in link.text
    assert reason in link.parent.text and "01 Track.m4a" in link.parent.text
    assert "userXYZ" not in link.parent.text
    assert reason in client.get(ALBUM).text


def test_legacy_failure_explains_a_new_check_is_needed(client, album, calls, monkeypatch):
    _enable(client)

    async def old_check(path):
        raise acoustid.InspectionError(
            "Couldn’t fingerprint this file. It may be too short or unreadable."
        )

    with monkeypatch.context() as patch:
        patch.setattr(acoustid, "calculate", old_check)
        client.post(URL)
    page = client.get(URL)
    assert "Check audio again for details" in page.text
    assert "too short or unreadable" not in page.text
    assert not calls[0] and not calls[1]
    assert "This track is consistent" in client.post(URL).text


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
                refused = (await asyncio.wait_for(browser.post(URL), 2)).text
                assert "Another audio check" in refused and "File changed" not in refused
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
    from bs4 import BeautifulSoup

    _enable(client)
    _, _, responses = calls
    assert AID in client.post(URL).text
    responses.append([])
    retry = client.post(URL)
    assert "Lookup failed" in retry.text and AID in retry.text
    assert "Showing the result from" in retry.text
    alert = BeautifulSoup(retry.text, "html.parser").select_one(".audio-detected [role=alert]")
    assert alert and "Lookup failed" in alert.text and "Showing the result from" in alert.text
    assert "is consistent with its MusicBrainz recording" not in retry.text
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


def test_a_file_replaced_after_its_answer_is_not_shown_as_answered(
    client, album, calls, monkeypatch
):
    _enable(client)
    read = mb_cache.stored_release_async

    async def replaced(*args):
        (album / "01 Track.m4a").touch()
        return await read(*args)

    monkeypatch.setattr(mb_cache, "stored_release_async", replaced)
    page = client.post(URL).text
    assert len(calls[1]) == 1
    assert "File changed during the check" in page and AID not in page


def test_a_file_that_cannot_be_opened_does_not_stop_the_others(client, album, calls):
    """The page can't be drawn around it, but what the others answered is kept."""
    _enable(client)
    missing = album / "02 Track.m4a"
    missing.symlink_to(album / "gone.m4a")
    assert "read the audio files" in client.post(URL).text
    assert calls[0] == ["01 Track.m4a"] and len(calls[1]) == 1
    missing.unlink()
    assert AID in client.get(URL).text


def test_an_answer_replaces_the_failure_of_an_older_version_of_the_file(client, album, calls):
    """#1425: the failure was of a file that is no longer there."""
    _enable(client)
    calls[2][:] = [httpx.ReadTimeout("offline"), _result(EXPECTED)]
    path = album / "01 Track.m4a"
    before = path.stat()
    assert "Lookup failed" in client.post(URL).text
    path.touch()
    assert client.post(URL).status_code == 200
    # Going by the versions alone, so whatever puts the old one back sees none.
    store = client.app.state.scan_runner.jobs.store
    known = client.portal.call(store.audio_observations, [album_files.signature(before)])
    assert not known.saved and not known.failures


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


def test_audio_times_follow_the_release_track_even_when_the_recording_has_a_length(
    client, album, calls
):
    from bs4 import BeautifulSoup

    _enable(client)
    # The only file is paired to the second occurrence of the same recording.
    local = MP4(album / "01 Track.m4a")
    local["----:com.apple.iTunes:MusicBrainz Release Track Id"] = [b"rt-2"]
    local.save()
    release = _release_for_match("rel-inspect", n_tracks=2, length_ms=545000)
    first, second = release["medium-list"][0]["track-list"]
    first["recording"]["id"] = second["recording"]["id"] = EXPECTED
    first["length"] = "270000"
    second["length"] = "525900"

    def save_release():
        activity_store.store_release(
            release["id"], mb_cache._key(mb_lookup.RELEASE_INCLUDES), release
        )

    save_release()
    table = BeautifulSoup(client.post(URL).text, "html.parser").find("table")
    assert "File length 0:01" in table.select_one(".audio-track").get_text(" ", strip=True)
    assert "Release track length 8:46" in table.select_one(".audio-expected").get_text(
        " ", strip=True
    )
    assert not table.select_one(".audio-different")

    del second["length"]
    save_release()
    refreshed = BeautifulSoup(client.get(URL).text, "html.parser")
    expected = refreshed.select_one(".audio-expected").get_text(" ", strip=True)
    assert "Release track length unknown" in expected and "9:05" not in expected
    assert len(calls[0]) == len(calls[1]) == 1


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
    assert first.text.count("Expected recording not listed") == 1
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
    assert "1 other fingerprint match" in second.select_one("summary").text
    assert "https://acoustid.org/mbid/" not in str(second)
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
    assert third.select_one(f'a[href="https://acoustid.org/mbid/{EXPECTED}"]')


def _counts(client, query=""):
    from bs4 import BeautifulSoup

    page = BeautifulSoup(client.get("/library" + query).text, "html.parser")
    menu = page.select_one("#library-acoustid-menu")
    assert menu is not None
    options = menu.select(".library-update-count")
    assert len(options) == 7
    return {
        item.parent.select_one(".library-update-label").get_text(strip=True): int(item.text)
        for item in options
        if int(item.text)
    }


def test_library_rejudges_saved_evidence_and_composes_filters(client, cfg, album, calls):
    decoded, requests, _ = calls
    stale = "/library?filter=acoustid-mismatch"
    disabled = client.get(stale).text
    assert "library-acoustid" not in disabled and 'id="lib-rel-inspect"' in disabled
    _enable(client)
    _make_tagged_album(cfg, "Other", mbid="rel-other", tagged_at=datetime.now(UTC))
    assert _counts(client) == {"Not checked": 2}
    assert not requests and not decoded
    assert client.post(URL).status_code == 200
    assert _counts(client) == {"All agree": 1, "Not checked": 1}
    _release(AID)
    assert _counts(client) == {"Possible track mismatch": 1, "Not checked": 1}
    assert _counts(client, "?q=Inspect&filter=acoustid-unchecked") == {"Possible track mismatch": 1}
    assert _counts(client, "?filter=codec-mp3,acoustid-mismatch") == {}
    grid = client.get("/?tab=library&filter=acoustid-unchecked,acoustid-mismatch").text
    assert 'id="lib-rel-inspect"' in grid and 'id="lib-rel-other"' not in grid
    (album / "01 Track.m4a").touch()
    assert _counts(client) == {"Not checked": 2}
    assert len(requests) == len(decoded) == 1


@pytest.mark.parametrize("recording_only", [False, True])
def test_library_counts_albums_once_per_finding(client, album, calls, recording_only):
    _enable(client)
    _, _, responses = calls
    _release(*([EXPECTED] * 4))
    for n in range(1, 5):
        path = album / f"0{n} Track.m4a"
        if n != 1:
            shutil.copy(album / "01 Track.m4a", path)
        audio = MP4(path)
        if recording_only:
            audio.pop("----:com.apple.iTunes:MusicBrainz Release Track Id", None)
            audio["----:com.apple.iTunes:MusicBrainz Track Id"] = [EXPECTED.encode()]
            audio["trkn"] = [(n, 4)]
        else:
            audio["----:com.apple.iTunes:MusicBrainz Release Track Id"] = [f"rt-{n}".encode()]
        audio.save()
    responses[:] = [_result(OTHER), _result(OTHER), _result(), {"status": "ok", "results": []}]
    assert client.post(URL).status_code == 200
    assert _counts(client) == {
        "Possible track mismatch": 1,
        "All coverage gaps": 1,
        "No recording linked": 1,
        "No fingerprint match": 1,
    }
    (album / "04 Track.m4a").touch()
    assert _counts(client) == {
        "Possible track mismatch": 1,
        "All coverage gaps": 1,
        "No recording linked": 1,
        "Not checked": 1,
    }
    responses.extend([_result(EXPECTED)] * 4)
    assert client.post(URL).status_code == 200
    assert _counts(client) == {"All agree": 1}


def test_library_coverage_counts_files_once_and_sorts_before_paging(client, album, cfg, calls):
    from bs4 import BeautifulSoup

    _enable(client)
    decoded, requests, responses = calls
    _release(EXPECTED, OTHER, AID)
    for n in (2, 3):
        path = album / f"0{n} Track.m4a"
        shutil.copy(album / "01 Track.m4a", path)
        audio = MP4(path)
        audio["----:com.apple.iTunes:MusicBrainz Release Track Id"] = [f"rt-{n}".encode()]
        audio.save()

    # Two matching fingerprints without recording links still affect just one file.
    unlinked = _result()
    unlinked["results"].append({"id": OTHER, "score": 0.96, "recordings": []})
    empty = {"status": "ok", "results": []}
    responses[:] = [unlinked, empty, empty, unlinked]
    assert client.post(URL).status_code == 200
    _make_tagged_album(cfg, "Second", mbid="rel-second", tagged_at=datetime.now(UTC))
    assert client.post("/album/rel-second/acoustid").status_code == 200
    assert _counts(client) == {
        "All coverage gaps": 2,
        "No recording linked": 2,
        "No fingerprint match": 1,
    }

    def page(filters, query=""):
        return BeautifulSoup(
            client.get(f"/library?limit=1&filter={filters}{query}").text, "html.parser"
        )

    first = page("acoustid-coverage")
    assert "3 files" in first.select_one("#lib-rel-inspect").text
    assert "4 files" in first.select_one("#library-coverage").text
    assert "1 file" in page("acoustid-coverage", "&page=2").select_one("#lib-rel-second").text
    unmatched = page("acoustid-no-match")
    assert "2 files" in unmatched.select_one("#lib-rel-inspect").text
    assert (
        unmatched.select_one('#library-coverage [aria-disabled="true"]').get_text(" ", strip=True)
        == "Just one gap 0"
    )
    fewest = page("acoustid-coverage,acoustid-fewest")
    assert (
        "from_filter=acoustid-coverage,acoustid-fewest"
        in fewest.select_one("#lib-rel-second")["href"]
    )
    single = page("acoustid-unlinked,acoustid-single")
    assert single.select_one("#library-page")["data-total-shown"] == "1"
    assert single.select_one("#lib-rel-second")
    narrowed = page("acoustid-unlinked,acoustid-single", "&q=Inspect")
    assert not narrowed.select_one("#library-grid")
    assert narrowed.select_one('#library-coverage button[aria-pressed="true"]')
    assert page("acoustid-coverage,acoustid-artist").select_one("#lib-rel-inspect")
    assert page("acoustid-coverage,acoustid-fewest", "&q=Inspect").select_one("#lib-rel-inspect")
    assert len(requests) == len(decoded) == 4

    # A failed refresh supersedes the previous gap. A new file signature is unchecked.
    responses.append(httpx.ReadTimeout("offline"))
    assert client.post("/album/rel-second/acoustid").status_code == 200
    (album / "01 Track.m4a").touch()
    assert _counts(client) == {
        "All coverage gaps": 1,
        "No fingerprint match": 1,
        "Check failed": 1,
        "Not checked": 1,
    }


def test_library_persists_failed_refresh_until_success(client, album, calls):
    _enable(client)
    decoded, _, responses = calls
    assert AID in client.post(URL).text
    responses.append(httpx.ReadTimeout("offline"))
    assert "Lookup failed" in client.post(URL).text
    assert _counts(client) == {"Check failed": 1}
    saved = client.get(URL).text
    assert "Showing the result from" in saved and AID in saved
    responses.append(_result(EXPECTED))
    assert "Lookup failed" not in client.post(URL).text
    assert _counts(client) == {"All agree": 1}
    assert len(decoded) == 1


def test_library_failed_decode_leaves_remaining_tracks_unchecked(client, album, calls, monkeypatch):
    _enable(client)
    shutil.copy(album / "01 Track.m4a", album / "02 Track.m4a")

    async def unavailable(path):
        raise acoustid.ServiceUnavailable("Install fpcalc")

    with monkeypatch.context() as patch:
        patch.setattr(acoustid, "calculate", unavailable)
        assert "Install fpcalc" in client.post(URL).text
    assert _counts(client) == {"Check failed": 1, "Not checked": 1}
    assert "Install fpcalc" in client.get(URL).text
    (album / "01 Track.m4a").touch()
    assert _counts(client) == {"Not checked": 1}
    calls[2].append(_result(OTHER))
    # Both files claim the same release-track ID. Neither can be paired.
    assert "No assigned recording" in client.post(URL).text
    assert _counts(client) == {}


def test_library_reuses_scan_and_rechecks_changed_answers(client, cfg, album, calls, monkeypatch):
    from harmonist import scanner
    from harmonist.web import main

    _enable(client)
    snapshot = scanner.scan(cfg.paths.music_dir)
    monkeypatch.setattr(main, "_albums", lambda request: snapshot)
    store = client.app.state.scan_runner.jobs.store
    reads = []
    original = store.audio_observations

    async def observed(paths):
        reads.append(paths)
        return await original(paths)

    monkeypatch.setattr(store, "audio_observations", observed)
    assert _counts(client) == {"Not checked": 1}
    assert _counts(client) == {"Not checked": 1}
    assert len(reads) == 1
    assert client.post(URL).status_code == 200
    with monkeypatch.context() as patch:

        def unexpected(*args):
            pytest.fail("Filtering should use only scan and stored observations")

        patch.setattr(acoustid.formats, "read_tags", unexpected)
        patch.setattr(acoustid, "_signature", unexpected)
        patch.setattr(fingerprint_preview, "colours", unexpected)
        assert _counts(client) == {"All agree": 1}
        before = len(reads)
        assert _counts(client, "?filter=acoustid-agreement") == {"All agree": 1}
        assert len(reads) == before
        _release(AID)
        assert _counts(client) == {"Possible track mismatch": 1}
    calls[2].append(_result(AID))
    assert client.post(URL).status_code == 200
    assert _counts(client) == {"All agree": 1}
    assert len(calls[0]) == 1 and len(calls[1]) == 2


def test_library_unavailable_cache_does_not_label_albums_unchecked(client, album, monkeypatch):
    _enable(client)

    async def unavailable(paths):
        raise activity_store.StoreUnavailableError("offline")

    monkeypatch.setattr(client.app.state.scan_runner.jobs.store, "audio_observations", unavailable)
    result = client.get("/library?filter=acoustid-unchecked")
    assert result.status_code == 200
    assert "AcoustID filters unavailable" in result.text
    assert "library-acoustid-menu" not in result.text
    assert 'id="lib-rel-inspect"' in result.text


def test_library_partial_check_can_gain_a_mismatch_without_a_rescan(
    client, cfg, album, calls, monkeypatch
):
    from harmonist import scanner
    from harmonist.web import main

    _enable(client)
    assert client.post(URL).status_code == 200
    second = album / "02 Track.m4a"
    shutil.copy(album / "01 Track.m4a", second)
    audio = MP4(second)
    audio["----:com.apple.iTunes:MusicBrainz Release Track Id"] = [b"rt-2"]
    audio.save()
    _release(EXPECTED, OTHER)
    snapshot = scanner.scan(cfg.paths.music_dir)
    monkeypatch.setattr(main, "_albums", lambda request: snapshot)
    assert _counts(client) == {"Not checked": 1}
    _release(AID, OTHER)
    assert _counts(client) == {"Possible track mismatch": 1, "Not checked": 1}
    assert len(calls[1]) == 1


def test_background_is_separate_opt_in_and_clearing_key_turns_it_off(client, cfg, album, calls):
    from bs4 import BeautifulSoup

    page = BeautifulSoup(client.get("/settings").text, "html.parser")
    control = page.select_one(
        'section[aria-labelledby="services-heading"] [name="acoustid_background"]'
    )
    assert control
    selected = control.select_one("option[selected]")
    assert selected and selected["value"] == "off"
    assert (
        "Enter an AcoustID personal key in Services"
        in _post_settings(client, acoustid_background="on").text
    )
    assert not client.app.state.cfg.acoustid.background
    _enable(client)
    assert not client.app.state.cfg.acoustid.background
    result = _post_settings(client, acoustid_background="on")
    assert "Settings saved" in result.text
    assert 'id="acoustid-check-status"' in result.text
    assert "0 of 1" in result.text
    assert client.app.state.cfg.gardener.level == "off"
    path = cfg.paths.config_dir / "harmonist.toml"
    assert tomllib.loads(path.read_text())["acoustid"] == {
        "user_key": "userXYZ",
        "background": True,
    }
    _post_settings(client, gardener_level="review")
    assert client.app.state.cfg.acoustid.background  # older form
    assert not calls[0] and not calls[1]
    assert "0 of 1" in client.get("/settings/acoustid-check").text
    assert "This track is consistent" in client.post(URL).text
    assert "1 of 1" in client.get("/settings/acoustid-check").text
    _post_settings(client, acoustid_key_shown="1", acoustid_user_key="", acoustid_background="on")
    assert not client.app.state.cfg.acoustid.background
    assert tomllib.loads(path.read_text())["acoustid"] == {"user_key": "", "background": False}
    assert 'id="acoustid-check-status"' not in client.get("/settings").text
    _enable(client)
    assert not client.app.state.cfg.acoustid.background
    assert len(calls[1]) == 1


def test_harmonist_retags_preserve_answer_but_external_edit_does_not(client, cfg, album, calls):
    from harmonist import tagger

    _enable(client)
    assert client.post(URL).status_code == 200
    path = album / "01 Track.m4a"
    release = _release_for_match("rel-inspect", n_tracks=1)
    release["medium-list"][0]["track-list"][0]["recording"]["id"] = EXPECTED
    for title in ("First retag", "Second retag"):
        release["title"] = title
        tagger.tag_album(album, release)
        assert MP4(path)["©alb"] == [title]
        assert _counts(client) == {"All agree": 1}
        assert "This track is consistent" in client.get(URL).text
    _release(AID)
    assert _counts(client) == {"Possible track mismatch": 1}
    # Even a real Harmonist write cannot bless a preceding external edit.
    path.touch()
    release["title"] = "After external edit"
    tagger.tag_album(album, release)
    assert _counts(client) == {"Not checked": 1}
    assert len(calls[0]) == len(calls[1]) == 1


def test_a_failed_check_stands_after_harmonist_writes_the_tags(client, album, calls):
    """Its date is what keeps a background check from trying again at once."""
    from harmonist import tagger

    _enable(client)
    calls[2][:] = [httpx.ReadTimeout("offline")]
    assert "Lookup failed" in client.post(URL).text
    release = _release_for_match("rel-inspect", n_tracks=1)
    release["title"] = "Retagged"
    tagger.tag_album(album, release)
    assert MP4(album / "01 Track.m4a")["©alb"] == ["Retagged"]
    assert "Lookup failed" in client.get(URL).text
    assert _counts(client) == {"Check failed": 1}
