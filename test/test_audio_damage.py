"""A failed fingerprint is a reason to check the audio, never itself a finding."""

import asyncio
import shutil
from pathlib import Path

import httpx
import pytest
from bs4 import BeautifulSoup

from harmonist import acoustid, activity_store, album_files
from test.test_acoustid import ALBUM, URL, _enable, album, calls
from test.test_web import cfg, client

__all__ = ["album", "calls", "cfg", "client"]
MUTE = ALBUM + "/audio-warning"
SAMPLE = Path(__file__).parent / "fixtures/sine-aac.m4a"


def _broken(path):
    data = bytearray(SAMPLE.read_bytes())
    # Overwrite exactly the fifth AAC packet, leaving all tags and timing intact.
    data[1490:1820] = bytes(330)
    path.write_bytes(data)


def test_decode_finds_localised_gaps_in_a_real_stream(tmp_path):
    from harmonist import audio_damage

    path = tmp_path / "damaged.m4a"
    _broken(path)
    assert asyncio.run(audio_damage.inspect(SAMPLE)) == []
    gaps = asyncio.run(audio_damage.inspect(path))
    assert [gap.start_ms for gap in gaps] == [70]
    assert gaps[0].duration_ms == 23


def test_gaps_require_timed_failed_packets_and_join_neighbours():
    from harmonist import audio_damage

    gaps = audio_damage.intervals(
        [(0.0, 0.02322), (0.02322, 0.02322), (60.001, 0.02322), (75.0, 0.0)]
    )
    assert [(g.stamp, g.duration_ms) for g in gaps] == [("0:00.000", 46), ("1:00.001", 23)]
    assert audio_damage.intervals([(45.047, 0.0)]) == []
    assert audio_damage.intervals([(78.2744, 0.02322)])[0].duration_ms == 23


def test_lookup_failure_never_flags_damaged_audio(client, album, calls, monkeypatch):
    from harmonist import audio_damage

    _enable(client)

    async def unexpected(path):
        pytest.fail("A failed request must not start a decode")

    monkeypatch.setattr(audio_damage, "inspect", unexpected)
    calls[2][:] = [httpx.ReadTimeout("offline")]
    assert "Lookup failed" in client.post(URL).text
    assert "Possible audio corruption" not in client.get(ALBUM).text
    assert "Possible audio corruption" not in client.get("/tasks").text


def test_audio_panel_and_inbox_follow_evidence_independently_of_the_key(client, album, monkeypatch):
    from harmonist import audio_damage

    _enable(client)
    decoded = []

    async def broken(path):
        raise acoustid.DecodeError("Invalid audio data.")

    async def decode(path):
        decoded.append(path)
        return audio_damage.intervals([(37.245, 0.02322), (246.457, 0.02322)])

    monkeypatch.setattr(acoustid, "calculate", broken)
    monkeypatch.setattr(audio_damage, "inspect", decode)
    baseline = client.get("/status").json()["counts"]["inbox"]
    response = client.post(URL)
    assert "Possible audio corruption" in response.text
    client.app.state.cfg.acoustid.user_key = ""

    def panel():
        return BeautifulSoup(client.get(ALBUM).text, "html.parser").select_one(
            "#album-audio-warning"
        )

    box = panel()
    assert "01 Track.m4a" in box.text
    assert "0:37.245" in box.text and "4:06.457" in box.text and "23 ms" in box.text
    card = BeautifulSoup(client.get("/tasks").text, "html.parser").select_one("#group-AUDIO-DAMAGE")
    assert card.select_one(f'a[href="{ALBUM}#album-audio-warning"]')
    assert not card.select_one("input[type=checkbox]")
    assert client.get("/status").json()["counts"]["inbox"] == baseline + 1
    token = box.select_one("input[name=evidence]")["value"]
    assert client.post(MUTE, data={"evidence": token, "mute": "true"}).status_code == 200
    assert "Possible audio corruption" not in client.get("/tasks").text
    assert client.get("/status").json()["counts"]["inbox"] == baseline
    assert panel().select_one("input[name=mute][checked]")
    path = album / "01 Track.m4a"
    before = album_files.signature(path.stat())
    path.touch()
    activity_store.retag_audio(path, before, album_files.signature(path.stat()))
    assert panel().select_one("input[name=mute][checked]")
    token = panel().select_one("input[name=evidence]")["value"]
    assert client.post(MUTE, data={"evidence": token}).status_code == 200
    assert "Possible audio corruption" in client.get("/tasks").text
    assert decoded == [album / "01 Track.m4a"]
    (album / "01 Track.m4a").touch()
    assert client.post(MUTE, data={"evidence": token, "mute": "true"}).status_code == 409
    assert "Possible audio corruption" not in panel().text
    assert "Possible audio corruption" not in client.get("/tasks").text


@pytest.mark.skipif(not shutil.which("fpcalc"), reason="requires Chromaprint")
def test_real_invalid_input_prompts_confirmation(tmp_path):
    path = tmp_path / "bad.m4a"
    _broken(path)
    with pytest.raises(acoustid.DecodeError):
        asyncio.run(acoustid.calculate(path))
