"""Tests for the background reconciliation runner + auto-trigger on /tasks."""

from __future__ import annotations

import asyncio
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient
from mutagen.mp4 import MP4

from harmonist import background, scanner
from harmonist import sidecar as sc
from harmonist.config import (
    BandcampConfig,
    Config,
    MusicBrainzConfig,
    PathsConfig,
    ServerConfig,
    TestConfig,
)
from harmonist.tagger import ATOM_COMMENT, ATOM_MB_ALBUM_ID
from harmonist.web import dir_watcher
from harmonist.web.main import create_app
from harmonist.web.reconcile_runner import ReconcileRunner
from test.async_reconcile import reconcile_pending_orphans
from test.helpers import settle_startup

FIXTURES_DIR = Path(__file__).parent / "fixtures"
SINE_M4A = FIXTURES_DIR / "sine.m4a"


def _make_album(
    root: Path, name: str, *, mbid: str | None = None, comment: str | None = None
) -> Path:
    d = root / "Artist" / name
    d.mkdir(parents=True)
    f = d / "01 Track.m4a"
    shutil.copy(SINE_M4A, f)
    if mbid or comment:
        audio = MP4(f)
        if mbid:
            audio[ATOM_MB_ALBUM_ID] = [mbid.encode("utf-8")]
        if comment:
            audio[ATOM_COMMENT] = [comment]
        audio.save()
    return d


# ---------- ReconcileRunner unit ----------


def test_runner_starts_idle():
    async def idle(updater):
        return None

    runner = ReconcileRunner(runner_fn=idle)
    assert runner.is_running is False
    assert runner.status()["state"] == "idle"


def test_runner_runs_runner_fn():
    called = []

    async def fn(updater):
        called.append(True)

    async def run():
        jobs = background.Jobs()
        jobs.attach_loop()
        runner = ReconcileRunner(runner_fn=fn, jobs=jobs)
        try:
            assert runner.start() is True
            await asyncio.wait_for(jobs.wait_idle(), 5)
            assert called == [True]
            assert runner.status()["state"] == "idle"
        finally:
            await jobs.close()

    asyncio.run(run())


def test_runner_refuses_concurrent_start():
    async def run():
        jobs = background.Jobs()
        jobs.attach_loop()
        release = asyncio.Event()

        async def slow_fn(updater):
            await release.wait()

        runner = ReconcileRunner(runner_fn=slow_fn, jobs=jobs)
        try:
            assert runner.start() is True
            assert runner.start() is False
        finally:
            release.set()
            await jobs.close()

    asyncio.run(run())


def test_runner_debounces_back_to_back_starts():
    async def run():
        jobs = background.Jobs()
        jobs.attach_loop()

        async def work(updater):
            pass

        runner = ReconcileRunner(runner_fn=work, jobs=jobs)
        try:
            assert runner.start() is True
            await asyncio.wait_for(jobs.wait_idle(), 5)
            assert runner.start() is False
            runner._status.finished_at = datetime.now(UTC) - timedelta(seconds=10)
            assert runner.start() is True
            await asyncio.wait_for(jobs.wait_idle(), 5)
        finally:
            await jobs.close()

    asyncio.run(run())


def test_runner_captures_exception_in_status():
    async def boom(updater):
        raise RuntimeError("kaboom")

    async def run():
        jobs = background.Jobs()
        jobs.attach_loop()
        runner = ReconcileRunner(runner_fn=boom, jobs=jobs)
        try:
            runner.start()
            await asyncio.wait_for(jobs.wait_idle(), 5)
            assert "kaboom" in runner.status()["last_error"]
        finally:
            await jobs.close()

    asyncio.run(run())


def test_runner_status_updater_propagates_to_status():
    async def fn(updater):
        updater(total=3)
        updater(current_item="Album A", completed=1)
        updater(current_item="Album B", completed=2)

    async def run():
        jobs = background.Jobs()
        jobs.attach_loop()
        runner = ReconcileRunner(runner_fn=fn, jobs=jobs)
        try:
            runner.start()
            await asyncio.wait_for(jobs.wait_idle(), 5)
            s = runner.status()
            assert s["total"] == 3
            assert s["completed"] == 2
        finally:
            await jobs.close()

    asyncio.run(run())


# ---------- reconcile_pending_orphans ----------


def test_reconcile_pending_skips_exempt_paths(tmp_path):
    """Albums in exempt_paths must be left alone — respects user Forget intent."""
    music = tmp_path / "music"
    exempt_orphan = _make_album(music, "ExemptOrphan", mbid="rel-1")
    normal_orphan = _make_album(
        music, "NormalOrphan", mbid="rel-2", comment="https://x.bandcamp.com"
    )

    stats = reconcile_pending_orphans(
        music,
        fetch_urls=lambda mbid: ["https://x.bandcamp.com/album/y"],
        exempt_paths={exempt_orphan},
    )
    # Exempt one untouched, normal one reconciled
    assert not sc.has_sidecar(exempt_orphan)
    assert sc.has_sidecar(normal_orphan)
    assert stats["total"] == 1  # only the non-exempt counted


def test_reconcile_pending_walks_only_orphans(tmp_path):
    music = tmp_path / "music"
    orphan_with_mbid = _make_album(
        music,
        "OrphanWithMBID",
        mbid="rel-1",
        comment="Visit https://x.bandcamp.com",
    )
    orphan_without_mbid = _make_album(music, "OrphanNoMBID")
    held = _make_album(music, "Held", mbid="rel-h")
    sc.write(held, sc_for_held())

    seen = []
    stats = reconcile_pending_orphans(
        music,
        fetch_urls=lambda mbid: ["https://x.bandcamp.com/album/y"] if mbid == "rel-1" else [],
        status_updater=lambda **kw: seen.append(kw),
    )
    # The orphan-with-MBID got a sidecar with bandcamp store_url
    loaded = sc.read(orphan_with_mbid)
    assert loaded is not None
    assert loaded.store_url == "https://x.bandcamp.com/album/y"
    # Without an MBID or purchase evidence, reconciliation writes no sidecar.
    assert not sc.has_sidecar(orphan_without_mbid)
    # Held wasn't touched
    assert sc.read(held).store_url is None

    assert stats["total"] == 2  # two orphans
    assert stats["reconciled_bandcamp"] == 1
    assert stats["skipped"] == 1


def test_reconcile_records_transitions_to_activity(tmp_path):
    """Reconcile narrates to the Activity feed: a start line, a per-album line
    for each real transition (→ Needs Linking, → Library), and a closing summary.
    Skips are NOT posted per-album (they'd flood a large untagged library) —
    they show up in the summary's 'unchanged' count."""
    from harmonist import activity

    music = tmp_path / "music"
    _make_album(music, "BandcampOrphan", mbid="rel-bc", comment="https://x.bandcamp.com")
    _make_album(music, "ManualOrphan", mbid="rel-man")  # no bandcamp comment → Library
    _make_album(music, "NoMBID")  # no MBID → stays New (skipped)

    activity.clear()
    reconcile_pending_orphans(
        music,
        fetch_urls=lambda mbid: ["https://x.bandcamp.com/album/y"] if mbid == "rel-bc" else [],
    )
    msgs = [e.message for e in activity.recent(20)]
    assert any("Reconcile started" in m for m in msgs)
    assert any("Needs Linking (reconciled" in m for m in msgs)
    assert any("Library (reconciled" in m for m in msgs)
    # The skipped (no-MBID) album is in the summary, not a per-album feed line.
    assert not any("New (no MusicBrainz Id" in m for m in msgs)
    assert any("Reconcile done" in m and "1 unchanged" in m for m in msgs)


def test_reconcile_reuses_snapshot_without_rescanning(tmp_path, monkeypatch):
    """When handed an album snapshot, reconcile must NOT re-walk the library —
    that second scan was the multi-minute silent gap on a large tree."""
    music = tmp_path / "music"
    _make_album(music, "ManualOrphan", mbid="rel-man")  # → Library
    snapshot = scanner.scan(music)  # build it once, up front

    def _boom(*a, **k):
        raise AssertionError("reconcile must not re-scan when given a snapshot")

    monkeypatch.setattr(scanner, "scan", _boom)
    stats = reconcile_pending_orphans(music, fetch_urls=lambda m: [], albums=snapshot)
    assert stats["reconciled_manual"] == 1  # reconciled from the snapshot, no scan


def test_every_count_is_classed_as_a_write_or_not(tmp_path):
    """A pass without a snapshot relies on these counts to request a scan
    after any write (#891, #1337)."""
    from harmonist.web.reconcile_runner import _WRITE_COUNTS

    stats = reconcile_pending_orphans(tmp_path, fetch_urls=lambda mbid: [], albums=[])
    assert set(stats) == {*_WRITE_COUNTS, "total", "skipped", "errors"}


def test_reconcile_reports_live_inbox_library_counts(tmp_path):
    """As it files each orphan, reconcile reports live counts = base (0 here,
    all orphans) + the running tallies: → Library, → Needs Linking, → stuck New."""
    music = tmp_path / "music"
    _make_album(music, "BC", mbid="rel-bc", comment="Visit https://x.bandcamp.com")
    _make_album(music, "Manual", mbid="rel-man")  # no bandcamp comment → Library
    _make_album(music, "NoMBID")  # no MBID → stays New

    seen: list[dict] = []
    reconcile_pending_orphans(
        music,
        fetch_urls=lambda mbid: ["https://x.bandcamp.com/album/y"] if mbid == "rel-bc" else [],
        status_updater=lambda **kw: seen.append(kw),
    )
    final: dict[str, int] = {}
    for kw in seen:
        for k in ("inbox", "library", "new", "needs_sync"):
            if k in kw:
                final[k] = kw[k]
    assert final == {"library": 1, "needs_sync": 1, "new": 1, "inbox": 2}


def sc_for_held():
    from harmonist.models import Sidecar

    return Sidecar(mb_release_id="rel-h")


# ---------- web integration ----------


@pytest.fixture
def client(tmp_path):
    cfg = Config(
        paths=PathsConfig(config_dir=tmp_path / "cfg", music_dir=tmp_path / "music"),
        bandcamp=BandcampConfig(),
        musicbrainz=MusicBrainzConfig(),
        server=ServerConfig(),
        test=TestConfig(mode="fixture"),
    )
    cfg.paths.config_dir.mkdir(parents=True, exist_ok=True)
    cfg.paths.music_dir.mkdir(parents=True, exist_ok=True)
    return TestClient(create_app(cfg), headers={"HX-Request": "true"})


def test_reconcile_status_endpoint_returns_json(client):
    r = client.get("/reconcile/status")
    assert r.status_code == 200
    body = r.json()
    assert body["state"] == "idle"
    assert "current_item" in body
    assert "completed" in body
    assert "total" in body


def test_tasks_kicks_reconcile_runner_when_orphans_present(client, tmp_path, monkeypatch):
    from harmonist import mb_cache, mb_lookup

    # Exercise the real worker without making network requests for the fake MBID.
    monkeypatch.setattr(mb_cache, "fetch_release_urls", lambda mbid: [])
    monkeypatch.setattr(mb_lookup, "fetch_video_media", lambda mbid: ())
    music_dir = tmp_path / "music"
    _make_album(music_dir, "Orphan", mbid="rel-1", comment="https://x.bandcamp.com")

    # Spy on .start() to verify it gets called
    started = []
    orig_start = client.app.state.reconcile_runner.start

    def spy():
        started.append(True)
        return orig_start()

    monkeypatch.setattr(client.app.state.reconcile_runner, "start", spy)
    client.get("/tasks")
    assert started == [True]


def test_tasks_does_not_kick_when_no_orphans(client, tmp_path, monkeypatch):
    """No orphans = no need to reconcile."""
    started = []

    def fake_start():
        started.append(True)
        return False

    monkeypatch.setattr(client.app.state.reconcile_runner, "start", fake_start)
    client.get("/tasks")
    assert started == []


def test_manual_post_reconcile_starts_runner(client, tmp_path):
    _make_album(tmp_path / "music", "Orphan", mbid="rel-1")
    r = client.post("/reconcile")
    assert r.status_code == 200
    assert "Reconcile started" in r.text or "already running" in r.text


def _count_scans(client, monkeypatch) -> list[int]:
    """Collect one entry per rescan requested, with MusicBrainz stubbed out."""
    from harmonist import mb_cache, mb_lookup

    monkeypatch.setattr(mb_cache, "fetch_release_urls", lambda mbid: [])
    monkeypatch.setattr(mb_lookup, "fetch_video_media", lambda mbid: ())
    scans: list[int] = []
    monkeypatch.setattr(client.app.state.scan_runner, "request_scan", lambda: scans.append(1))
    return scans


def _run_pass(client) -> None:
    """One reconcile pass, in this thread, exactly as the runner would run it."""

    async def run():
        jobs = client.app.state.scan_runner.jobs
        jobs.attach_loop()
        try:
            with background.using(jobs):
                await client.app.state.reconcile_runner._runner_fn(lambda **kw: None)
        finally:
            await jobs.close()

    asyncio.run(run())


def test_pass_that_wrote_nothing_does_not_rescan(client, tmp_path, monkeypatch):
    """#891: an untagged album gives reconcile nothing to write, so the snapshot
    is already right — rescanning walks and stats the whole library for nothing."""
    d = _make_album(tmp_path / "music", "Untagged")
    scans = _count_scans(client, monkeypatch)
    writes = client.app.state.scan_runner.jobs.writes
    before = writes.ended()
    _run_pass(client)
    assert not sc.has_sidecar(d)  # the pass really did write nothing...
    assert scans == []  # ...so the snapshot was left alone
    assert writes.ended() == before  # no folder reservation or targeted refresh either


def test_write_without_a_scan_snapshot_requests_a_scan(client, tmp_path, monkeypatch):
    """Before the first scan completes there is no snapshot to refresh in place."""
    d = _make_album(tmp_path / "music", "Tagged", mbid="rel-1")
    scans = _count_scans(client, monkeypatch)
    _run_pass(client)
    assert sc.has_sidecar(d)
    assert scans == [1]


@pytest.mark.parametrize("refresh", ["success", "incomplete", "error"])
def test_startup_retag_only_rescans_if_targeted_refresh_fails(
    client, tmp_path, monkeypatch, refresh
):
    """#1337: count walks, since a redundant scan leaves the snapshot sequence unchanged."""
    from test.test_external_retag import _album

    app = client.app
    runner = app.state.scan_runner
    written = datetime.now(UTC).replace(microsecond=0)
    folder = _album(tmp_path / "music", tagged_at=written - timedelta(days=1), files_at=written)
    monkeypatch.setattr(dir_watcher, "watch_music_dir", AsyncMock())
    walks = Mock(wraps=scanner.iter_album_dirs)
    monkeypatch.setattr(scanner, "iter_album_dirs", walks)
    targeted = AsyncMock(wraps=runner.refresh_album_async)
    if refresh == "incomplete":
        targeted.return_value = False
    elif refresh == "error":
        targeted.side_effect = OSError("refresh failed")
    monkeypatch.setattr(runner, "refresh_album_async", targeted)

    async def run():
        async with app.router.lifespan_context(app):
            await settle_startup(app)
            targeted.assert_awaited_once_with((folder,), notify=True)
            (album,) = runner.albums()
            assert album.sidecar.tagged_at == written
            assert walks.call_count == (1 if refresh == "success" else 2)

    asyncio.run(run())


def test_pass_that_dies_partway_still_rescans(client, monkeypatch):
    """A pass that raises returns no counts, so what it wrote before dying is
    unknown — the snapshot is refreshed rather than left stale on a guess."""
    from harmonist.web import main

    async def dies(*args, **kwargs):
        raise RuntimeError("mid-pass")

    monkeypatch.setattr(main, "reconcile_pending_orphans_async", dies)
    scans = _count_scans(client, monkeypatch)
    with pytest.raises(RuntimeError, match="mid-pass"):
        _run_pass(client)
    assert scans == [1]


def test_post_reconcile_returns_warning_when_in_debounce(client, monkeypatch):
    # Force the runner to refuse start
    monkeypatch.setattr(client.app.state.reconcile_runner, "start", lambda: False)
    r = client.post("/reconcile")
    assert r.status_code == 200
    assert "already running" in r.text.lower() or "just finished" in r.text.lower()
