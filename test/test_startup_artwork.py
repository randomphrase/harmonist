"""Startup skips the image bytes. The owned warm-up completes the same albums."""

import asyncio
import io
import shutil
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import Mock

import pytest
from mutagen import _util
from mutagen.flac import FLAC
from mutagen.mp4 import MP4

from harmonist import activity_store, artwork_updates, formats, gardener, mb_lookup, scanner
from harmonist.web.main import _start_flag_warm_up, _start_rebuilt_recheck
from harmonist.web.scan_runner import ScanRunner
from test.test_artwork import png_bytes
from test.test_gardener import _release, _store, _tagged
from test.test_scan_runner import _await_scan
from test.test_scanner import _tag_files, _tagged_sidecar

FIXTURES = Path(__file__).parent / "fixtures"


@asynccontextmanager
async def _initial_scan(runner: ScanRunner):
    runner.jobs.attach_loop()
    runner.attach_loop()
    try:
        await _await_scan(runner)
        yield
    finally:
        await runner.close()
        await runner.jobs.close()


async def _warm(runner: ScanRunner) -> None:
    _start_flag_warm_up(runner)
    await asyncio.wait_for(runner.jobs.wait_idle(), 5)


@pytest.mark.parametrize("suffix", ["m4a", "flac"])
@pytest.mark.parametrize("fallback", [False, True])
def test_startup_skips_the_payload_but_keeps_the_other_tags(
    tmp_path, monkeypatch, suffix, fallback
):
    """Count the actual reads, including a normal open as a positive control."""
    path = tmp_path / f"track.{suffix}"
    shutil.copy(FIXTURES / f"sine.{suffix}", path)
    image = png_bytes(64, 64) + bytes(1024 * 1024)
    formats.write_cover(path, image)
    if suffix == "m4a":
        audio = MP4(path)
        audio["----:com.apple.iTunes:MusicBrainz Album Id"] = [b"release"]
    else:
        audio = FLAC(path)
        audio["musicbrainz_albumid"] = ["release"]
        # Exercise a comment block AFTER the skipped picture.
        picture = audio.pictures[0]
        audio.metadata_blocks.remove(picture)
        audio.metadata_blocks.insert(1, picture)
    audio.save()
    data = path.read_bytes()
    start = data.index(image)
    reads: list[int] = []
    opens: list[Path] = []

    class Probe(io.BytesIO):
        def read(self, size=-1):
            before = self.tell()
            block = super().read(size)
            reads.append(max(0, min(self.tell(), start + len(image)) - max(before, start)))
            return block

    def measured(filename, mode):
        assert Path(filename) == path and mode == "rb"
        opens.append(path)
        if fallback and len(opens) == 1:
            raise OSError("selective read failed")
        return Probe(data)

    expected = formats.read_scan_fields(path)
    assert expected.art and expected.album_id == "release"
    monkeypatch.setattr(_util, "open", measured, raising=False)
    runner = ScanRunner(tmp_path)

    async def run():
        async with _initial_scan(runner):
            assert len(runner.albums()) == 1
            album = runner.albums()[0]
            assert album.has_cover
            fields = album.scanned_audio[0][2]
            if fallback:
                assert len(opens) == 2 and sum(reads) >= len(image)
                assert fields == expected
            else:
                assert len(opens) == 1 and sum(reads) == 0
                assert fields == expected._replace(art=None, art_pending=True)
            assert formats.read_scan_fields(path) == expected
            assert sum(reads) >= len(image)

    asyncio.run(run())


@pytest.mark.parametrize("suffix", ["m4a", "flac", "mp3", "mp4", "opus"])
def test_only_skipped_images_need_warming(tmp_path, suffix):
    path = tmp_path / f"song.{suffix}"
    shutil.copy(FIXTURES / ("sine.m4a" if suffix == "mp4" else f"sine.{suffix}"), path)
    embedded = suffix in ("mp3", "mp4", "opus")
    if embedded:
        formats.write_cover(path, png_bytes(73, 74))
    full = formats.read_scan_fields(path)
    assert full.has_cover == embedded
    assert formats.read_startup_fields(path) == full


@pytest.mark.parametrize("cached", [False, True])
def test_warm_up_completes_artwork_even_without_a_release(tmp_path, monkeypatch, cached):
    activity_store.init(tmp_path / "activity.db")
    root = tmp_path / "music"
    if cached:
        folder = _tagged(root, _release(tracks=3), tracks=3).path
        _store(_release("Updated", tracks=3))
    else:
        folder = root / "Unmatched"
        folder.mkdir(parents=True)
        for name in ("1.m4a", "2.flac", "3.m4a"):
            shutil.copy(FIXTURES / ("sine" + Path(name).suffix), folder / name)
    tracks = sorted(p for p in folder.iterdir() if formats.is_supported(p))
    formats.write_cover(tracks[0], png_bytes(61, 64))
    formats.write_cover(tracks[1], png_bytes(62, 64))
    (folder / "cover.png").write_bytes(png_bytes(63, 64))
    expected = scanner.scan(root)[0].artwork_local
    assert expected and expected.different_tracks and expected.missing_tracks
    runner = ScanRunner(root)
    monkeypatch.setattr(gardener, "_owner", runner)
    fetch = Mock(side_effect=AssertionError("Warm-up must stay offline"))
    monkeypatch.setattr(mb_lookup, "fetch_release", fetch)
    monkeypatch.setattr(mb_lookup, "fetch_release_async", fetch)
    reads = []
    for module in (formats.m4a, formats.flac):

        def read(path, original=module.read_tags):
            reads.append(path)
            return original(path)

        monkeypatch.setattr(module, "read_tags", read)

    async def run():
        async with _initial_scan(runner):
            before = runner.albums()[0]
            local = before.artwork_local
            assert local and local.cover == expected.cover and before.has_cover
            assert not local.missing_tracks and not local.different_tracks
            assert not local.unreadable and local.pending
            assert artwork_updates.operation(before) is None
            assert artwork_updates.threshold(before) is None
            seq = runner.seq
            await _warm(runner)
            after = runner.albums()[0]
            assert after.artwork_local == expected and runner.seq > seq
            assert after.update_available == cached
            assert sorted(reads) == (tracks if cached else tracks[:2])
            assert before.artwork_local.pending
            seq = runner.seq
            await _warm(runner)
            assert runner.albums()[0] == after and runner.seq == seq
            assert sorted(reads) == (tracks if cached else tracks[:2])
            fetch.assert_not_called()
            await runner._scan_once(visible=False)
            assert runner.albums()[0].artwork_local == expected
            assert runner.albums()[0].update_available == cached

    asyncio.run(run())


def test_rebuilt_album_can_retry_a_failed_warm_up_read(tmp_path, monkeypatch):
    activity_store.init(tmp_path / "activity.db")
    path = tmp_path / "song.flac"
    shutil.copy(FIXTURES / "sine.flac", path)
    formats.write_cover(path, png_bytes(62, 62))
    runner = ScanRunner(tmp_path)
    monkeypatch.setattr(gardener, "_owner", runner)
    runner.set_on_rebuilt(lambda albums: _start_rebuilt_recheck(runner, albums))

    async def run():
        async with _initial_scan(runner):
            assert runner.albums()[0].artwork_local.pending
            with monkeypatch.context() as failure:
                failure.setattr(formats, "read_tags", lambda _: formats.TrackTags(unreadable=True))
                await _warm(runner)
                local = runner.albums()[0].artwork_local
                assert local.unreadable and not local.missing and not local.missing_tracks
            # A rebuilt album can inherit this same pending scan field.
            (tmp_path / "cover.png").write_bytes(png_bytes(79, 79))
            assert await runner.refresh_album_async([tmp_path], notify=True)
            await asyncio.wait_for(runner.jobs.wait_idle(), 5)
            assert runner.albums()[0].artwork_local == scanner.scan(tmp_path)[0].artwork_local

    asyncio.run(run())


def test_warmed_disc_images_survive_a_folder_only_refresh(tmp_path, monkeypatch):
    activity_store.init(tmp_path / "activity.db")
    root = tmp_path / "music"
    for disc in (1, 2):
        folder = root / f"CD{disc}"
        folder.mkdir(parents=True)
        path = folder / "track.m4a"
        shutil.copy(FIXTURES / "sine.m4a", path)
        _tag_files(folder, track_total=1, disc_num=disc, disc_total=2)
        _tagged_sidecar(folder)
        formats.write_cover(path, png_bytes(64, 64 + disc))
    runner = ScanRunner(root)
    monkeypatch.setattr(gardener, "_owner", runner)

    async def run():
        async with _initial_scan(runner):
            (before,) = runner.albums()
            assert before.artwork_local.pending
            await _warm(runner)
            (after,) = runner.albums()
            assert after.artwork_local.different_tracks
            (folder / "cover.png").write_bytes(png_bytes(74, 74))
            assert await runner.refresh_album_async([folder], notify=True)
            (refreshed,) = runner.albums()
            assert refreshed.artwork_local.cover
            assert refreshed.artwork_local.different_tracks
            assert all(f.art and not f.art_pending for _, _, f in refreshed.scanned_audio)

    asyncio.run(run())


def test_warm_up_cannot_publish_across_a_file_change(tmp_path, monkeypatch):
    path = tmp_path / "song.m4a"
    shutil.copy(FIXTURES / "sine.m4a", path)
    formats.write_cover(path, png_bytes(62, 62))
    runner = ScanRunner(tmp_path)
    monkeypatch.setattr(gardener, "_owner", runner)
    finish = artwork_updates.finish_local
    ready = asyncio.Event()
    resume = threading.Event()

    async def run():
        loop = asyncio.get_running_loop()

        def paused(album):
            result = finish(album)
            loop.call_soon_threadsafe(ready.set)
            assert resume.wait(5)
            return result

        monkeypatch.setattr(artwork_updates, "finish_local", paused)
        runner.jobs.attach_loop()
        runner.attach_loop()
        try:
            await _await_scan(runner)
            before = runner.albums()[0]
            _start_flag_warm_up(runner)
            await asyncio.wait_for(ready.wait(), 5)
            formats.write_cover(path, png_bytes(79, 79))
            assert finish(before) is before
            assert await runner.refresh_album_async([tmp_path], notify=True)
            resume.set()
            await asyncio.wait_for(runner.jobs.wait_idle(), 5)
            assert runner.albums()[0].artwork_local == scanner.scan(tmp_path)[0].artwork_local
        finally:
            resume.set()
            await runner.close()
            await runner.jobs.close()

    asyncio.run(run())
