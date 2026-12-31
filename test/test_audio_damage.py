"""A failed fingerprint is a reason to check the audio, never itself a finding."""

import asyncio
import gzip
import shutil
import sqlite3
import struct
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from bs4 import BeautifulSoup
from mutagen.mp4 import MP4

from harmonist import acoustid, activity_store, album_files
from test.test_acoustid import ALBUM, EXPECTED, URL, _enable, _result, album, calls
from test.test_web import _make_mixed_format_album, cfg, client

__all__ = ["album", "calls", "cfg", "client"]
MUTE = ALBUM + "/audio-warning"
SAMPLE = Path(__file__).parent / "fixtures/sine-aac.m4a"
READ_ERROR = (
    b"ERROR: Error reading from the audio source (Invalid data found when processing input)\n"
)


def _broken(path):
    data = bytearray(SAMPLE.read_bytes())
    # Overwrite exactly the fifth AAC packet, leaving all tags and timing intact.
    data[1490:1820] = bytes(330)
    path.write_bytes(data)


def _alac(path, *, trailer=False, broken_frame=None):
    """Repeat the sine fixture long enough to fingerprint, with an optional untimed packet."""
    import av

    with (
        av.open(str(SAMPLE.with_name("sine.m4a"))) as source,
        av.open(str(path), "w", format="mp4", options={"use_editlist": "0"}) as dest,
    ):
        audio = source.streams.audio[0]
        stream = dest.add_stream_from_template(audio)
        frames = [bytes(p) for p in source.demux(audio=0) if p.duration == 4096]
        for i in range(160 + int(trailer)):
            data = frames[i % len(frames)]
            if i == 160:
                data = bytes(8)
            elif i == 120 and broken_frame is not None:
                data = bytes([broken_frame]) * len(data)
            packet = av.Packet(data)
            packet.pts = packet.dts = i * 4096
            packet.duration = 4096 if i < 160 else 0
            packet.time_base = audio.time_base
            packet.stream = stream
            dest.mux(packet)
    if trailer:
        # Leave the final packet in the size table but omit its time-to-sample entry.
        content = bytearray(path.read_bytes())
        struct.pack_into(">I", content, content.index(b"stts") + 8, 1)
        path.write_bytes(content)


@pytest.mark.skipif(not shutil.which("fpcalc"), reason="requires Chromaprint")
def test_alac_trailer_uses_the_complete_fingerprint_for_lookup(client, album, monkeypatch):
    _enable(client)
    path = album / "01 Track.m4a"
    tags = dict(MP4(path))
    _alac(path)
    clean = asyncio.run(acoustid.calculate(path))
    _alac(path, trailer=True)
    audio = MP4(path)
    audio.update(tags)
    audio.save()
    store = client.app.state.scan_runner.jobs.store
    client.portal.call(
        store.remember_audio_failure, album_files.signature(path.stat()), "Old failure"
    )
    assert "Old failure" in client.get(URL).text
    requests = []

    async def post(self, url, **kwargs):
        requests.append(parse_qs(gzip.decompress(kwargs["content"]).decode()))
        return httpx.Response(200, json=_result(EXPECTED), request=self.build_request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    page = client.post(URL)
    assert requests == [
        {
            "duration": [str(round(clean.duration))],
            "fingerprint": [clean.fingerprint],
            "meta": ["recordings"],
        }
    ]
    assert "Same recording" in page.text
    reloaded = client.get(URL)
    assert "Same recording" in reloaded.text and "Old failure" not in reloaded.text
    assert "Audio decoding errors" not in client.get(ALBUM).text
    assert len(requests) == 1


@pytest.mark.parametrize("broken_frame", [None, 0, 255])
def test_alac_trailer_requires_every_frame(client, album, calls, monkeypatch, broken_frame):
    _enable(client)
    _alac(album / "01 Track.m4a", trailer=True, broken_frame=broken_frame)

    # The same valid-looking output can accompany a partial read. Exercise
    # the real second decoder even on test hosts without Chromaprint.
    async def failed_read(path):
        output = b'{"duration":14.86,"fingerprint":"AQAAsecret"}'
        raise acoustid._fingerprint_error(3, READ_ERROR, output)

    monkeypatch.setattr(acoustid, "calculate", failed_read)
    page = client.post(URL)
    assert len(calls[1]) == (1 if broken_frame is None else 0)
    assert ("invalid audio data" in page.text) == (broken_frame is not None)
    # Invalid data in a timed packet is a finding. An empty frame alone isn't.
    assert ("Audio decoding errors" in client.get(ALBUM).text) == (broken_frame == 0)


def test_complete_audio_still_requires_a_usable_fingerprint_and_one_read_error():
    from harmonist import audio_damage

    output = b'{"duration":15.0,"fingerprint":"AQAAsecret"}'
    complete = audio_damage.CompleteAudio(duration=15)
    for code, diagnostic, candidate in [
        (3, READ_ERROR, b"not-json"),
        (3, READ_ERROR, output.replace(b"15.0", b"12.0")),
        (3, READ_ERROR + b"ERROR: Empty fingerprint\n", output),
        (2, READ_ERROR, output),
    ]:
        error = acoustid._fingerprint_error(code, diagnostic, candidate)
        assert isinstance(error, acoustid.DecodeError)
        assert error.verified_fingerprint(complete) is None
        assert "AQAAsecret" not in str(error)


def test_decode_finds_localised_gaps_in_a_real_stream(tmp_path):
    from harmonist import audio_damage

    path = tmp_path / "damaged.m4a"
    _broken(path)
    assert asyncio.run(audio_damage.inspect(SAMPLE)) == []
    gaps = asyncio.run(audio_damage.inspect(path))
    assert isinstance(gaps, list)
    assert [gap.start_ms for gap in gaps] == [70]
    assert gaps[0].duration_ms == 23


def test_alac_packet_errors_survive_decoder_recovery_and_a_truncated_tail(tmp_path):
    import av

    from harmonist import audio_damage

    path = tmp_path / "broken.m4a"
    # Put the packet index before the audio so truncating it leaves the timing intact.
    with (
        av.open(str(SAMPLE.with_name("sine.m4a"))) as source,
        av.open(str(path), "w", format="mp4", options={"movflags": "+faststart"}) as dest,
    ):
        stream = dest.add_stream_from_template(source.streams.audio[0])
        for packet in source.demux(audio=0):
            if packet.dts is not None:
                packet.stream = stream
                dest.mux(packet)
    with av.open(str(path)) as source:
        packets = list(source.demux(audio=0))
    data = bytearray(path.read_bytes())
    # Invalid data, no frame, then PatchWelcomeError. Packet 4 decodes normally.
    # The isolated unsupported packet at 5 must not create a separate warning.
    for index, byte in [(1, 0), (2, 255), (3, 128), (5, 128), (7, 0)]:
        packet = packets[index]
        assert packet.pos is not None
        data[packet.pos : packet.pos + packet.size] = bytes([byte]) * packet.size
    tail = packets[7].pos
    assert tail is not None
    path.write_bytes(data[: tail + 170])
    gaps = asyncio.run(audio_damage.inspect(path))
    assert isinstance(gaps, list)
    assert [(g.start_ms, g.duration_ms) for g in gaps] == [(93, 279), (650, 350)]


def test_unsupported_or_empty_alac_packets_alone_never_prove_damage(tmp_path):
    import av

    from harmonist import audio_damage

    sample = SAMPLE.with_name("sine.m4a")
    with av.open(str(sample)) as source:
        packets = list(source.demux(audio=0))
    data = bytearray(sample.read_bytes())
    for index, byte in [(1, 128), (2, 255)]:
        packet = packets[index]
        assert packet.pos is not None
        data[packet.pos : packet.pos + packet.size] = bytes([byte]) * packet.size
    path = tmp_path / "unsupported.m4a"
    path.write_bytes(data)
    assert asyncio.run(audio_damage.inspect(path)) == []


def test_failed_diagnosis_is_visible_with_the_original_error(client, album, monkeypatch):
    _enable(client)

    async def broken(path):
        raise acoustid.DecodeError("The decoder found invalid audio data.")

    async def unavailable(path):
        raise OSError("private diagnostic")

    monkeypatch.setattr(acoustid, "calculate", broken)
    monkeypatch.setattr(acoustid.audio_damage, "inspect", unavailable)
    for page in (client.post(URL), client.get(URL)):
        assert "invalid audio data" in page.text
        assert "Couldn’t check for playback gaps" in page.text
        assert "private diagnostic" not in page.text
    (event,) = [
        e
        for e in activity_store.album_history("rel-inspect")
        if e.source == activity_store.Source.ACTIVITY
    ]
    assert "invalid audio data" in event.message
    assert "Couldn’t check for playback gaps" in event.message
    assert "private diagnostic" not in event.message
    assert "Audio decoding errors" not in client.get("/tasks").text


def test_gaps_require_timed_failed_packets_and_join_neighbours():
    from harmonist import audio_damage

    gaps = audio_damage.intervals(
        [(0.0, 0.02322), (0.02322, 0.02322), (60.001, 0.02322), (75.0, 0.0)]
    )
    assert [(g.stamp, g.duration_ms) for g in gaps] == [("0:00.000", 46), ("1:00.001", 23)]
    assert audio_damage.intervals([(45.047, 0.0)]) == []
    assert audio_damage.intervals([(78.2744, 0.02322)])[0].duration_ms == 23


def test_gap_durations_round_across_minutes_without_changing_the_times():
    from harmonist.audio_damage import Gap

    gap = Gap(start_ms=500, duration_ms=59_750)
    assert gap.duration_label == "≈1 min"
    assert gap.end_stamp == "1:00.250"
    assert Gap(start_ms=0, duration_ms=1_000).duration_label == "1 s"
    assert Gap(start_ms=0, duration_ms=120_000).duration_label == "2 min"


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
        return audio_damage.intervals([(37.245, 0.02322), (80.434, 46.811), (199.692, 77.895)])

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
    assert "0:37.245 (23 ms)" in box.text
    assert "1:20.434–2:07.245 (≈47 s)" in box.text
    assert "3:19.692–4:37.587 (≈1 min 18 s)" in box.text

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


def test_a_dismissal_survives_a_check_that_records_the_new_version_first(tmp_path):
    """A background check can reach a file between Harmonist's write to it and
    the evidence following that write (#1425)."""
    from harmonist import background

    activity_store.init(tmp_path / "activity.db")
    gaps = {"before": '[{"start_ms":1,"duration_ms":1}]', "after": "[]"}
    with sqlite3.connect(tmp_path / "activity.db") as conn:
        for version, spans in gaps.items():
            conn.execute(
                "INSERT INTO decoding_gaps VALUES (?, ?, ?)", (version, spans, version == "before")
            )
    activity_store.retag_audio(tmp_path / "01 Track.m4a", "before", "after")

    async def read():
        jobs = background.Jobs()
        try:
            return await jobs.store.audio_gaps()
        finally:
            await jobs.close()

    assert asyncio.run(read()) == {"after": (gaps["before"], True)}
    activity_store.init_memory()


@pytest.mark.skipif(not shutil.which("fpcalc"), reason="requires Chromaprint")
def test_real_invalid_input_prompts_confirmation(tmp_path):
    path = tmp_path / "bad.m4a"
    _broken(path)
    with pytest.raises(acoustid.DecodeError):
        asyncio.run(acoustid.calculate(path))
