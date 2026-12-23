"""A failed fingerprint is a reason to check the audio, never itself a finding."""

import asyncio
import shutil
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from bs4 import BeautifulSoup

from harmonist import acoustid, activity_store, album_files
from test.test_acoustid import ALBUM, URL, _enable, album, calls
from test.test_web import _make_mixed_format_album, cfg, client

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
    assert "Audio decoding errors" not in client.get(ALBUM).text
    assert "Audio decoding errors" not in client.get("/tasks").text
    grid = BeautifulSoup(client.get("/library?filter=decoding-errors").text, "html.parser")
    assert not grid.select_one("#lib-rel-inspect")
    option = grid.select_one("#library-filter-decoding-errors")
    assert option and option["aria-pressed"] == "true"


def test_audio_filters_intersect_and_count_albums_once(client, cfg, album, monkeypatch):
    from harmonist import audio_damage

    mixed = _make_mixed_format_album(
        cfg, "Patchwork", mbid="rel-patch", tagged_at=datetime.now(UTC)
    )
    _enable(client)

    async def broken(path):
        raise acoustid.DecodeError("Invalid audio data.")

    async def diagnose(path):
        return audio_damage.intervals([(10, 0.023), (40, 0.046)])

    monkeypatch.setattr(acoustid, "calculate", broken)
    monkeypatch.setattr(audio_damage, "inspect", diagnose)
    assert client.post("/album/rel-patch/acoustid").status_code == 200
    client.app.state.cfg.acoustid.user_key = ""

    async def unexpected(*args):
        pytest.fail("Filtering should only read saved audio evidence")

    monkeypatch.setattr(acoustid, "calculate", unexpected)
    monkeypatch.setattr(audio_damage, "inspect", unexpected)
    store = client.app.state.scan_runner.jobs.store
    read = store.audio_gaps
    reads = []

    async def counted():
        reads.append(True)
        return await read()

    monkeypatch.setattr(store, "audio_gaps", counted)
    page = BeautifulSoup(client.get("/?tab=library&filter=decoding-errors").text, "html.parser")
    assert len(reads) == 1  # The Inbox and Library share the same evidence.
    assert page.select_one("#library-filter-decoding-errors .library-update-count").text == "1"
    assert page.select_one("#lib-rel-patch") and not page.select_one("#lib-rel-inspect")
    assert not page.select_one("#library-acoustid-menu")
    for codec in ("mp3", "alac"):
        query = f"mixed-format,codec-{codec},decoding-errors"
        grid = BeautifulSoup(client.get(f"/library?filter={query}&q=Patch").text, "html.parser")
        tile = grid.select_one("#lib-rel-patch")
        assert tile and f"filter={query}" in tile["href"]
        for slug in ("mixed-format", "decoding-errors"):
            option = grid.select_one(f"#library-filter-{slug}")
            assert option and option["aria-pressed"] == "true"
            other = ",".join(s for s in query.split(",") if s != slug)
            assert option.parent and f"filter={other}" in option.parent["hx-get"]
    # Codec and decoding errors can match different tracks on the same album.
    (mixed / "02 Track.mp3").touch()
    assert 'id="lib-rel-patch"' in client.get("/library?filter=codec-mp3,decoding-errors").text
    (mixed / "01 Track.m4a").touch()
    assert 'id="lib-rel-patch"' not in client.get("/library?filter=decoding-errors").text


def test_unavailable_decoding_errors_leave_codec_filter_usable(client, album, monkeypatch):
    async def unavailable():
        raise activity_store.StoreUnavailableError("offline")

    monkeypatch.setattr(client.app.state.scan_runner.jobs.store, "audio_gaps", unavailable)
    page = client.get("/library?filter=codec-alac,decoding-errors")
    assert "Decoding errors unavailable" in page.text
    assert 'id="library-filter-decoding-errors"' not in page.text
    assert 'id="lib-rel-inspect"' in page.text
    assert "Audio: ALAC" in page.text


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
    assert "Audio decoding errors" in response.text
    client.app.state.cfg.acoustid.user_key = ""

    def panel():
        return BeautifulSoup(client.get(ALBUM).text, "html.parser").select_one(
            "#album-audio-warning"
        )

    box = panel()
    assert "01 Track.m4a" in box.text
    assert "0:37.245" in box.text and "4:06.457" in box.text and "23 ms" in box.text
    card = BeautifulSoup(client.get("/tasks").text, "html.parser").select_one("#group-AUDIO-DAMAGE")
    assert "Audio decoding errors" in card.text
    assert card.select_one(f'a[href="{ALBUM}#album-audio-warning"]')
    assert not card.select_one("input[type=checkbox]")
    assert client.get("/status").json()["counts"]["inbox"] == baseline + 1
    token = box.select_one("input[name=evidence]")["value"]
    assert client.post(MUTE, data={"evidence": token, "mute": "true"}).status_code == 200
    assert "Audio decoding errors" not in client.get("/tasks").text
    assert 'id="lib-rel-inspect"' in client.get("/library?filter=decoding-errors").text
    assert client.get("/status").json()["counts"]["inbox"] == baseline
    assert panel().select_one("input[name=mute][checked]")
    path = album / "01 Track.m4a"
    before = album_files.signature(path.stat())
    path.touch()
    activity_store.retag_audio(path, before, album_files.signature(path.stat()))
    assert panel().select_one("input[name=mute][checked]")
    token = panel().select_one("input[name=evidence]")["value"]
    assert client.post(MUTE, data={"evidence": token}).status_code == 200
    assert "Audio decoding errors" in client.get("/tasks").text
    assert decoded == [album / "01 Track.m4a"]
    (album / "01 Track.m4a").touch()
    assert client.post(MUTE, data={"evidence": token, "mute": "true"}).status_code == 409
    assert "Audio decoding errors" not in panel().text
    assert "Audio decoding errors" not in client.get("/tasks").text


@pytest.mark.skipif(not shutil.which("fpcalc"), reason="requires Chromaprint")
def test_real_invalid_input_prompts_confirmation(tmp_path):
    path = tmp_path / "bad.m4a"
    _broken(path)
    with pytest.raises(acoustid.DecodeError):
        asyncio.run(acoustid.calculate(path))
