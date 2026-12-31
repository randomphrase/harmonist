"""AcoustID's independent background passes over a temporary, offline library."""

import asyncio
import gzip
import shutil
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from mutagen.mp4 import MP4

from harmonist import acoustid, activity, activity_store, background, config, scanner, tagger
from harmonist import acoustid_gardener as gardener
from harmonist.job_store import AudioObservation
from harmonist.models import AlbumState
from test.test_acoustid import EXPECTED, OTHER, _release, _result
from test.test_web import _make_tagged_album, _release_for_match, cfg

__all__ = ["cfg"]

KEYS = config.AcoustIDConfig(user_key="test", background=True)
REAL_LOOKUP = acoustid.Inspector.lookup


@pytest.fixture
def library(tmp_path, cfg, monkeypatch):
    activity_store.init(tmp_path / "audio.db")
    folder = _make_tagged_album(cfg, "Inspect", mbid="rel-inspect", tagged_at=datetime.now(UTC))
    for n in (2, 3):
        path = folder / f"0{n} Track.m4a"
        shutil.copy(folder / "01 Track.m4a", path)
        audio = MP4(path)
        audio["----:com.apple.iTunes:MusicBrainz Release Track Id"] = [f"rt-{n}".encode()]
        audio.save()
    _release(*([EXPECTED] * 3))
    decoded, sent = [], []

    async def calculate(path):
        decoded.append(path.name[:2])
        return acoustid.Fingerprint(duration=100, fingerprint=path.name[:2])

    async def lookup(self, client, keys, audio):
        sent.append(audio.fingerprint)
        return acoustid.Answer.model_validate(_result(EXPECTED))

    monkeypatch.setattr(acoustid, "calculate", calculate)
    monkeypatch.setattr(acoustid.Inspector, "lookup", lookup)
    yield scanner.scan(cfg.paths.music_dir), decoded, sent
    activity_store.init_memory()


def test_pass_resumes_changed_and_partial_albums_and_reuses_saved_fingerprints(library, cfg):
    albums, decoded, sent = library
    album = albums[0]
    before = {p: p.read_bytes() for p in album.path.iterdir()}

    async def run():
        jobs = background.Jobs()
        inspector = acoustid.Inspector()
        try:
            extra = replace(album, id="inbox", state=AlbumState.NEEDS_MBID)
            await gardener.sweep(jobs, inspector, [extra, *albums], KEYS, limit=2)
            assert decoded == sent == ["01", "02"]
            plan = await gardener.plan(jobs, inspector, albums)
            assert (plan.checked, plan.failed, plan.total) == (2, 0, 3)
            assert await inspector.library(jobs, albums) == {
                album.id: {acoustid.Finding.UNCHECKED: 1}
            }
            await jobs.close()
            jobs = background.Jobs()
            inspector = acoustid.Inspector()
            await gardener.sweep(jobs, inspector, albums, KEYS)
            await gardener.sweep(jobs, inspector, albums, KEYS)
            assert decoded == sent == ["01", "02", "03"]
            assert await inspector.library(jobs, albums) == {
                album.id: {acoustid.Finding.AGREEMENT: 3}
            }
            assert before == {p: p.read_bytes() for p in album.path.iterdir()}
            _release(OTHER, EXPECTED, EXPECTED)
            await gardener.sweep(jobs, inspector, albums, KEYS)
            assert await inspector.library(jobs, albums) == {
                album.id: {acoustid.Finding.MISMATCH: 1}
            }
            assert len(sent) == 3
            (album.path / "02 Track.m4a").touch()
            fresh = scanner.scan(cfg.paths.music_dir)
            await gardener.sweep(jobs, inspector, fresh, KEYS)
            assert decoded == sent == ["01", "02", "03", "02"]
            await gardener.sweep(
                jobs, inspector, fresh, KEYS, now=datetime.now(UTC) + timedelta(days=181)
            )
            # Only the possible mismatch is due again. The two agreements stand.
            assert len(decoded) == 4 and sent == ["01", "02", "03", "02", "01"]
        finally:
            await jobs.close()

    asyncio.run(run())


def test_failures_follow_each_album_in_one_batch(library, cfg, monkeypatch):
    activity.install_log_handler()
    _make_tagged_album(cfg, "Another", mbid="rel-another", tagged_at=datetime.now(UTC))
    albums = scanner.scan(cfg.paths.music_dir)
    assert len(albums) == 2

    async def fail(path):
        if path.parent.name == "Another":
            raise PermissionError("private detail")
        raise acoustid.InspectionError("Invalid audio data.")

    monkeypatch.setattr(acoustid, "calculate", fail)

    async def run():
        jobs = background.Jobs()
        try:
            await gardener.sweep(jobs, acoustid.Inspector(), albums, KEYS)
        finally:
            await jobs.close()

    asyncio.run(run())
    for album in albums:
        events = [
            e
            for e in activity_store.album_history(album.id)
            if e.source == activity_store.Source.ACTIVITY
        ]
        assert len(events) == len(album.scanned_audio)
        reason = "permission" if album.path.name == "Another" else "Invalid audio data."
        assert all(e.album_label == album.label and reason in e.message for e in events)
        assert all("private detail" not in e.message for e in events)


def test_confirmed_gaps_survive_retries_but_not_a_file_change(library, monkeypatch):
    from harmonist import audio_damage

    albums, _, sent = library
    album = albums[0]
    inspected = []

    async def invalid(path):
        raise acoustid.DecodeError("Invalid audio data")

    async def diagnose(path):
        inspected.append(path)
        if path.name.startswith("02"):
            path.touch()
        return audio_damage.intervals([(10.5, 0.02322)])

    monkeypatch.setattr(acoustid, "calculate", invalid)
    monkeypatch.setattr(audio_damage, "inspect", diagnose)

    async def run():
        jobs = background.Jobs()
        inspector = acoustid.Inspector()
        try:
            await gardener.sweep(jobs, inspector, albums, KEYS, limit=2)
            finding = audio_damage.finding(album, await jobs.store.audio_gaps())
            assert finding is not None
            assert [t.filename for t in finding.tracks] == ["01 Track.m4a"]
            assert await jobs.store.mute_audio_gaps(finding, True)
            await gardener.sweep(
                jobs, inspector, albums, KEYS, now=datetime.now(UTC) + timedelta(days=2)
            )
            finding = audio_damage.finding(album, await jobs.store.audio_gaps())
            assert finding is not None
            assert [(t.filename, t.muted) for t in finding.tracks] == [
                ("01 Track.m4a", True),
                ("03 Track.m4a", False),
            ]
            assert not finding.muted
            assert [p.name for p in inspected] == ["01 Track.m4a", "02 Track.m4a", "03 Track.m4a"]
            assert not sent
        finally:
            await jobs.close()

    asyncio.run(run())


def test_only_confirmed_gaps_stop_automatic_retries_for_that_file_version(
    library, cfg, monkeypatch
):
    from harmonist import audio_damage

    albums, decoded, sent = library
    album = albums[0]
    calculate = acoustid.calculate

    async def invalid(path):
        decoded.append(path.name[:2])
        raise acoustid.DecodeError("Invalid audio data")

    async def diagnose(path):
        # The same read error on track 03 has no confirmed playback gap.
        return [] if path.name.startswith("03") else audio_damage.intervals([(10.5, 0.02322)])

    monkeypatch.setattr(acoustid, "calculate", invalid)
    monkeypatch.setattr(audio_damage, "inspect", diagnose)

    async def run():
        jobs = background.Jobs()
        inspector = acoustid.Inspector()
        try:
            # Mute track 01 before discovering the damage on track 02.
            await gardener.sweep(jobs, inspector, albums, KEYS, limit=1)
            finding = audio_damage.finding(album, await jobs.store.audio_gaps())
            assert finding and await jobs.store.mute_audio_gaps(finding, True)
            await gardener.sweep(jobs, inspector, albums, KEYS)
            assert decoded == ["01", "02", "03"]
            assert not (await gardener.plan(jobs, inspector, albums)).batch

            await jobs.close()
            jobs = background.Jobs()
            inspector = acoustid.Inspector()
            later = datetime.now(UTC) + timedelta(days=2)
            plan = await gardener.plan(jobs, inspector, albums, now=later)
            assert (plan.failed, plan.total) == (3, 3)
            assert [item.path.name for item in plan.batch] == ["03 Track.m4a"]
            await gardener.sweep(jobs, inspector, albums, KEYS, now=later, limit=1)
            assert decoded == ["01", "02", "03", "03"]

            await inspector.report(jobs, album, KEYS, refresh=True)
            assert decoded[4:] == ["01", "02", "03"]
            assert not sent
            finding = audio_damage.finding(album, await jobs.store.audio_gaps())
            assert finding and [track.muted for track in finding.tracks] == [True, False]

            # Replace only the muted file. Its old evidence must not block the new copy.
            path = album.path / "01 Track.m4a"
            replacement = path.with_suffix(".replacement")
            shutil.copy(path, replacement)
            replacement.replace(path)
            monkeypatch.setattr(acoustid, "calculate", calculate)
            fresh = scanner.scan(cfg.paths.music_dir)
            await gardener.sweep(jobs, inspector, fresh, KEYS)
            assert sent == ["01"]
        finally:
            await jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize("moved", ["artist folder", "album folder", "mount path", "Harmonist"])
def test_a_moved_album_is_not_checked_again_and_its_warning_stays_dismissed(
    library, cfg, monkeypatch, moved
):
    """#1425: the same files under another folder name or mount path are the same
    audio, however long the library was out of reach in between."""
    from harmonist import audio_damage

    albums, decoded, sent = library
    root = cfg.paths.music_dir
    folder = albums[0].path
    if moved == "Harmonist":
        from fastapi.testclient import TestClient

        from harmonist.formats.m4a import ATOM_ALBUM_ARTISTS, ATOM_MB_ALBUM_ARTIST_ID
        from harmonist.web.main import create_app
        from test.test_artist_folders import ALICE, RENAME, preview

        for path in folder.glob("*.m4a"):
            audio = MP4(path)
            audio["aART"] = ["Ártist"]
            audio[ATOM_ALBUM_ARTISTS] = ["Ártist".encode()]
            audio[ATOM_MB_ALBUM_ARTIST_ID] = [ALICE.encode()]
            audio.save()
        cfg.paths.config_dir.mkdir(exist_ok=True)
        client = TestClient(create_app(cfg), headers={"HX-Request": "true"})
        _release(*([EXPECTED] * 3))
        albums = scanner.scan(root)
    calculate = acoustid.calculate

    async def third_is_damaged(path):
        audio = await calculate(path)
        if path.name.startswith("03"):
            raise acoustid.DecodeError("Invalid audio data")
        return audio

    async def diagnose(path):
        return audio_damage.intervals([(10.5, 0.02322)])

    monkeypatch.setattr(acoustid, "calculate", third_is_damaged)
    monkeypatch.setattr(audio_damage, "inspect", diagnose)

    async def check(albums):
        """One pass by a newly started app, and what it makes of the library."""
        jobs = background.Jobs()
        inspector = acoustid.Inspector()
        try:
            await gardener.sweep(jobs, inspector, albums, KEYS)
            findings = [audio_damage.finding(a, await jobs.store.audio_gaps()) for a in albums]
            for finding in findings:
                assert finding and [t.filename for t in finding.tracks] == ["03 Track.m4a"]
                if not finding.muted:
                    assert await jobs.store.mute_audio_gaps(finding, True)
            return await inspector.library(jobs, albums), [f.muted for f in findings if f]
        finally:
            await jobs.close()

    known, muted = asyncio.run(check(albums))
    assert muted == [False]
    assert (decoded, sent) == (["01", "02", "03"], ["01", "02"])

    # Unmounted, then an empty folder where the library was mounted.
    away = root.rename(root.with_name("away"))
    for mounted in (False, True):
        if mounted:
            root.mkdir()
        assert scanner.scan(root) == []
        asyncio.run(check([]))
    root.rmdir()

    if moved == "mount path":
        root = away.rename(away.with_name("elsewhere"))
    elif moved == "Harmonist":
        away.rename(root)
        assert client.post(RENAME, data=preview(client)).status_code == 200
        assert (root / "Ártist" / folder.name).is_dir()
    else:
        away.rename(root)
        source = folder.parent if moved == "artist folder" else folder
        source.rename(source.with_name("Renamed"))
    [album] = scanner.scan(root)
    assert folder not in album.paths
    again, muted = asyncio.run(check([album]))
    assert (decoded, sent) == (["01", "02", "03"], ["01", "02"])
    assert again == known
    assert muted == [True]


def _scan_and_check(cfg):
    """One pass over the library as it is now. The version of every file in it."""
    albums = scanner.scan(cfg.paths.music_dir)

    async def run():
        jobs = background.Jobs()
        try:
            await gardener.sweep(jobs, acoustid.Inspector(), albums, KEYS)
        finally:
            await jobs.close()

    asyncio.run(run())
    return {signature for album in albums for _, signature, _ in album.scanned_audio}


def _recorded(cfg):
    """The versions each table holds a record of."""
    with sqlite3.connect(cfg.paths.music_dir.parent / "audio.db") as conn:
        return {
            table: {row[0] for row in conn.execute(f"SELECT signature FROM {table}")}
            for table in ("audio_fingerprints", "fingerprint_failures", "decoding_gaps")
        }


@pytest.mark.parametrize("missing", ["album", "file"])
def test_files_missing_from_a_scan_keep_their_records(library, cfg, missing):
    """#1425: a scan that couldn't see a file, as on a disk that isn't mounted,
    looks the same as one of a library it has gone from. So it clears nothing."""
    albums, decoded, sent = library
    _make_tagged_album(cfg, "Another", mbid="rel-another", tagged_at=datetime.now(UTC))
    everything = _scan_and_check(cfg)
    assert _recorded(cfg)["audio_fingerprints"] == everything
    checked = len(decoded), len(sent)

    path = albums[0].path if missing == "album" else albums[0].path / "01 Track.m4a"
    away = path.rename(cfg.paths.music_dir.parent / "away")
    assert _scan_and_check(cfg) < everything
    assert _recorded(cfg)["audio_fingerprints"] == everything
    away.rename(path)
    # Renaming a file itself gives it a new version, which is checked again.
    _scan_and_check(cfg)
    assert len(decoded) - checked[0] == len(sent) - checked[1] == (missing == "file")


def test_a_changed_file_leaves_no_record_of_its_older_versions(library, cfg, monkeypatch):
    """#1425: a new version of a file replaces the old one's record, and a
    second copy of the release keeps its own."""
    from harmonist import audio_damage

    albums, decoded, _ = library
    folder = albums[0].path
    shutil.copytree(folder, folder.with_name("Second copy"))
    path = folder / "01 Track.m4a"

    async def damaged(path):
        decoded.append(path)
        raise acoustid.DecodeError("Invalid audio data")

    async def diagnose(path):
        return audio_damage.intervals([(10.5, 0.02322)])

    for _ in range(2):
        versions = _scan_and_check(cfg)
        assert _recorded(cfg) == {
            "audio_fingerprints": versions,
            "fingerprint_failures": set(),
            "decoding_gaps": set(),
        }
        path.touch()

    # From here only the first file's audio is damaged, and its fingerprint is
    # of the version before.
    monkeypatch.setattr(acoustid, "calculate", damaged)
    monkeypatch.setattr(audio_damage, "inspect", diagnose)
    for _ in range(2):
        path.touch()
        versions = _scan_and_check(cfg)
        records = _recorded(cfg)
        (current,) = versions - records["audio_fingerprints"]
        assert records["fingerprint_failures"] == records["decoding_gaps"] == {current}
    assert decoded[-2:] == [path, path]


def test_a_filesystem_without_file_numbers_keeps_every_files_record(tmp_path):
    """Some network and FUSE filesystems number every file 0, which says
    nothing about which of them is a new version of another (#1425)."""
    activity_store.init(tmp_path / "audio.db")

    async def run():
        jobs = background.Jobs()
        try:
            for size in (1, 2):
                signature = f"7:0:{size}:0:0"
                await jobs.store.remember_audio(
                    AudioObservation(signature, "AQAB", 100, "{}", "2026-12-30T00:00:00+00:00")
                )
                await jobs.store.remember_audio_failure(signature, "offline")
                await jobs.store.remember_gaps(signature, [])
            found = await jobs.store.audio_observations(["7:0:1:0:0", "7:0:2:0:0"])
            assert len(found.saved) == len(found.failures) == 2
            assert len(await jobs.store.audio_gaps()) == 2
        finally:
            await jobs.close()

    asyncio.run(run())
    activity_store.init_memory()


def test_recording_a_version_again_keeps_its_dismissal(tmp_path):
    """Nothing about the file has changed since the owner dismissed it."""
    activity_store.init(tmp_path / "audio.db")

    async def run():
        jobs = background.Jobs()
        try:
            await jobs.store.remember_gaps("7:12:1:0:0", [])
            with sqlite3.connect(tmp_path / "audio.db") as conn:
                conn.execute("UPDATE decoding_gaps SET muted = 1")
            await jobs.store.remember_gaps("7:12:1:0:0", [])
            assert await jobs.store.audio_gaps() == {"7:12:1:0:0": ("[]", True)}
        finally:
            await jobs.close()

    asyncio.run(run())
    activity_store.init_memory()


def test_a_record_stands_until_its_replacement_is_written(tmp_path):
    activity_store.init(tmp_path / "audio.db")
    before = AudioObservation("7:12:1:0:0", "AQAB", 100, "{}", "2026-12-30T00:00:00+00:00")

    async def run():
        jobs = background.Jobs()
        try:
            await jobs.store.remember_audio(before)
            with sqlite3.connect(tmp_path / "audio.db") as conn:
                conn.execute(
                    "CREATE TRIGGER full BEFORE INSERT ON audio_fingerprints "
                    "BEGIN SELECT RAISE(ABORT, 'disk full'); END"
                )
            after = replace(before, signature="7:12:2:0:0")
            with pytest.raises(sqlite3.Error):
                await jobs.store.remember_audio(after)
            found = await jobs.store.audio_observations([before.signature, after.signature])
            assert found.saved == {before.signature: before}
        finally:
            await jobs.close()

    asyncio.run(run())
    activity_store.init_memory()


def test_saved_gaps_survive_retag_even_if_the_check_stopped_before_saving_failure(library, cfg):
    from harmonist import audio_damage

    albums, decoded, sent = library
    first, second, _ = albums[0].scanned_audio

    async def run():
        jobs = background.Jobs()
        try:
            # Diagnosis is saved before the AcoustID failure. Only the first
            # file has a confirmed interval, regardless of any failure record.
            await jobs.store.remember_gaps(first[1], audio_damage.intervals([(1, 0.1)]))
            await jobs.store.remember_gaps(second[1], [])
            release = _release_for_match("rel-inspect", n_tracks=3)
            release["title"] = "Updated title"
            await asyncio.to_thread(tagger.tag_album, albums[0].path, release)
            fresh = scanner.scan(cfg.paths.music_dir)
            assert fresh[0].scanned_audio[0][1] != first[1]
            await gardener.sweep(jobs, acoustid.Inspector(), fresh, KEYS)
            assert decoded == sent == ["02", "03"]
        finally:
            await jobs.close()

    asyncio.run(run())


def test_retry_waits_across_restart_and_missing_links_refresh_sooner(library, monkeypatch):
    albums, decoded, sent = library

    async def answers(self, client, keys, audio):
        sent.append(audio.fingerprint)
        if len(sent) == 1:
            raise acoustid.InspectionError("Failed")
        return acoustid.Answer.model_validate(
            _result() if audio.fingerprint == "02" else _result(EXPECTED)
        )

    monkeypatch.setattr(acoustid.Inspector, "lookup", answers)

    async def run():
        jobs = background.Jobs()
        inspector = acoustid.Inspector()
        try:
            await gardener.sweep(jobs, inspector, albums, KEYS)
            plan = await gardener.plan(jobs, inspector, albums)
            assert (plan.checked, plan.failed, plan.total) == (2, 1, 3)
            assert not plan.batch
            inspector = acoustid.Inspector()
            await gardener.sweep(jobs, inspector, albums, KEYS)
            assert sent == ["01", "02", "03"]
            now = datetime.now(UTC)
            await gardener.sweep(jobs, inspector, albums, KEYS, now=now + timedelta(days=2))
            assert sent[-1] == "01"
            await gardener.sweep(jobs, inspector, albums, KEYS, now=now + timedelta(days=31))
            assert sent == ["01", "02", "03", "01", "02"]
            assert decoded == ["01", "02", "03"]
            assert (await gardener.plan(jobs, inspector, albums)).failed == 0
        finally:
            await jobs.close()

    asyncio.run(run())


def test_disabled_or_changed_during_fingerprinting_never_sends(library, monkeypatch):
    albums, decoded, sent = library
    enabled = True
    calculate = acoustid.calculate

    async def interrupt(path):
        nonlocal enabled
        result = await calculate(path)
        if path.name.startswith("01"):
            path.touch()
        else:
            enabled = False
        return result

    monkeypatch.setattr(acoustid, "calculate", interrupt)

    async def run():
        jobs = background.Jobs()
        inspector = acoustid.Inspector()
        try:
            await gardener.sweep(jobs, inspector, albums, KEYS, allowed=lambda album: enabled)
            assert decoded == ["01", "02"] and not sent
            assert (await gardener.plan(jobs, inspector, albums)).checked == 0
        finally:
            await jobs.close()

    asyncio.run(run())


def test_retags_survive_restart_but_a_replaced_file_gets_a_new_check(library, cfg, monkeypatch):
    albums, decoded, sent = library
    folder = albums[0].path
    release = _release_for_match("rel-inspect", n_tracks=3)
    for track in release["medium-list"][0]["track-list"]:
        track["recording"]["id"] = EXPECTED
    write = tagger.formats.write_tags

    def replace_one(path, *args):
        write(path, *args)
        if path.name.startswith("03"):
            copy = path.with_suffix(".replacement")
            shutil.copy(path, copy)
            copy.replace(path)

    async def run():
        jobs = background.Jobs()
        jobs.attach_loop()
        try:
            await gardener.sweep(jobs, acoustid.Inspector(), albums, KEYS)
            with background.using(jobs):
                for title in ("Album", "New title"):
                    release["title"] = title
                    await asyncio.to_thread(tagger.tag_album, folder, release)
                monkeypatch.setattr(tagger.formats, "write_tags", replace_one)
                release["title"] = "Final title"
                await asyncio.to_thread(tagger.tag_album, folder, release)
            assert MP4(folder / "01 Track.m4a")["©alb"] == ["Final title"]
            await jobs.close()
            jobs = background.Jobs()
            fresh = scanner.scan(cfg.paths.music_dir)
            await gardener.sweep(
                jobs,
                acoustid.Inspector(),
                fresh,
                KEYS,
                now=datetime.now(UTC) + timedelta(days=3650),
            )
            assert decoded == sent == ["01", "02", "03", "03"]
        finally:
            await jobs.close()

    asyncio.run(run())


def test_foreground_check_inherits_the_in_flight_fingerprint(library, monkeypatch):
    albums, decoded, sent = library
    started = asyncio.Event()
    resume = asyncio.Event()
    calculate = acoustid.calculate

    async def slow(path):
        started.set()
        await resume.wait()
        return await calculate(path)

    monkeypatch.setattr(acoustid, "calculate", slow)

    async def run():
        jobs = background.Jobs()
        inspector = acoustid.Inspector()
        try:
            async with asyncio.timeout(10):
                audit = asyncio.create_task(gardener.sweep(jobs, inspector, albums, KEYS))
                await started.wait()
                manual = asyncio.create_task(inspector.report(jobs, albums[0], KEYS, refresh=True))
                while not inspector._manual.locked():
                    await asyncio.sleep(0)
                resume.set()
                await audit
                assert (await manual).agreements == 3
                assert sent == decoded == ["01", "02", "03"]
        finally:
            await jobs.close()

    asyncio.run(run())


def test_busy_provider_stops_batches_and_shares_backoff_with_manual_checks(library, monkeypatch):
    albums, decoded, sent = library

    async def busy(self, url, **kwargs):
        sent.append(url)
        return httpx.Response(429, headers={"Retry-After": "600"})

    monkeypatch.setattr(acoustid.Inspector, "lookup", REAL_LOOKUP)
    monkeypatch.setattr(httpx.AsyncClient, "post", busy)

    async def run():
        jobs = background.Jobs()
        inspector = acoustid.Inspector()
        try:
            await gardener.sweep(jobs, inspector, albums, KEYS)
            assert inspector.backing_off
            await gardener.sweep(jobs, inspector, albums, KEYS)
            report = await inspector.report(jobs, albums[0], KEYS, refresh=True)
            assert report.warning and "busy" in report.warning
            assert decoded == ["01"] and len(sent) == 1
        finally:
            await jobs.close()

    asyncio.run(run())


def test_idle_tick_obeys_live_settings_and_cancels_decode_on_shutdown(library, cfg, monkeypatch):
    from harmonist.web.main import _acoustid_check_if_idle

    albums, decoded, sent = library
    jobs = background.Jobs()
    app = Mock(state=Mock(cfg=cfg, acoustid=acoustid.Inspector()))
    runner = Mock(is_running=False)
    scan = Mock(
        jobs=jobs,
        albums=lambda: albums,
        current=lambda a: a,
        has_completed=lambda: True,
        status=lambda: {"state": "done"},
    )
    started = asyncio.Event()
    stopped = asyncio.Event()
    calculate = acoustid.calculate

    async def slow(path):
        if path.name.startswith("01"):
            cfg.acoustid = config.AcoustIDConfig(user_key="test")
        if not cfg.acoustid.background_enabled:
            return await calculate(path)
        started.set()
        try:
            await asyncio.wait_for(asyncio.Event().wait(), 15)
        finally:
            stopped.set()

    monkeypatch.setattr(acoustid, "calculate", slow)

    def tick():
        _acoustid_check_if_idle(app, runner, runner, scan)

    async def run():
        jobs.attach_loop()
        try:
            cfg.acoustid = config.AcoustIDConfig(user_key="test")
            tick()
            assert not jobs.running("acoustid-check")
            cfg.acoustid = KEYS
            runner.is_running = True
            tick()
            assert not jobs.running("acoustid-check")
            runner.is_running = False
            tick()
            await asyncio.wait_for(jobs.wait_idle(), 10)
            assert decoded == ["01"] and not sent
            cfg.acoustid = KEYS
            tick()
            await asyncio.wait_for(started.wait(), 10)
            jobs.stop()
            await asyncio.wait_for(jobs.wait_idle(), 10)
            assert stopped.is_set() and sent == ["01"]
        finally:
            await jobs.close()

    asyncio.run(run())


def test_unreadable_path_waits_for_retry_but_a_replacement_is_due(library, cfg):
    albums, decoded, sent = library
    missing = albums[0].path / "01 Track.m4a"
    original = missing.read_bytes()
    missing.unlink()

    async def run():
        jobs = background.Jobs()
        inspector = acoustid.Inspector()
        try:
            await gardener.sweep(jobs, inspector, albums, KEYS)
            plan = await gardener.plan(jobs, inspector, albums)
            assert plan.failed == 1 and not plan.batch
            assert decoded == sent == ["02", "03"]
            missing.write_bytes(original)
            fresh = scanner.scan(cfg.paths.music_dir)
            await gardener.sweep(jobs, inspector, fresh, KEYS)
            assert decoded == sent == ["02", "03", "01"]
            assert (await gardener.plan(jobs, inspector, fresh)).failed == 0
        finally:
            await jobs.close()

    asyncio.run(run())


def test_manual_and_background_share_pacing_even_when_request_preparation_is_slow(
    library, monkeypatch
):
    albums, _, _ = library
    clock = 0.0
    sent: list[float] = []
    compress = gzip.compress

    async def wait(delay):
        nonlocal clock
        clock += delay

    def prepare(data):
        nonlocal clock
        if not sent:
            clock += 0.2
        return compress(data)

    async def answer(self, url, **kwargs):
        sent.append(clock)
        return httpx.Response(200, json=_result(EXPECTED), request=self.build_request("POST", url))

    monkeypatch.setattr(acoustid, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(acoustid, "asyncio", SimpleNamespace(Lock=asyncio.Lock, sleep=wait))
    monkeypatch.setattr(acoustid, "gzip", SimpleNamespace(compress=prepare))
    monkeypatch.setattr(acoustid.Inspector, "lookup", REAL_LOOKUP)
    monkeypatch.setattr(httpx.AsyncClient, "post", answer)

    async def run():
        jobs = background.Jobs()
        inspector = acoustid.Inspector()
        try:
            await gardener.sweep(jobs, inspector, albums, KEYS, limit=1)
            await inspector.report(jobs, albums[0], KEYS, refresh=True)
            assert len(sent) == 4
            assert sent[-1] - sent[0] >= 1 - 1e-9
        finally:
            await jobs.close()

    asyncio.run(run())
