"""Tests for the asyncio background scan runner (web/scan_runner.py)."""

from __future__ import annotations

import asyncio
import shutil
import threading
from pathlib import Path

import pytest

from harmonist.web.scan_runner import ScanRunner

FIXTURES_DIR = Path(__file__).parent / "fixtures"
SINE_M4A = FIXTURES_DIR / "sine.m4a"


def _album(root: Path, name: str) -> Path:
    d = root / "Artist" / name
    d.mkdir(parents=True)
    shutil.copy(SINE_M4A, d / "01 Track.m4a")
    return d


async def _await_scan(runner: ScanRunner) -> None:
    """Await the scan itself, not the first row or album it publishes: more
    database work follows those, and a loop closed under it strands the runner's
    storage (see `pytest_runtest_teardown`)."""
    task = runner._task
    assert task is not None
    await asyncio.wait_for(task, timeout=5)


async def _scan_to_completion(runner: ScanRunner) -> None:
    """Kick a scan in-loop and await the task itself, so "it finished" is
    certain rather than inferred from a status that a completed scan may no
    longer touch (see the seq test)."""
    previous = runner._task
    runner._kick()
    assert runner._task is not previous, "the requested scan did not start"
    await _await_scan(runner)


async def _wait(predicate, *, timeout_ticks: int = 300) -> None:
    for _ in range(timeout_ticks):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition did not become true before the polling limit")


def test_scan_runner_not_engaged_before_attach(tmp_path):
    runner = ScanRunner(tmp_path)
    assert runner.is_engaged() is False
    assert runner.albums() == []
    assert runner.status()["state"] == "idle"
    runner.request_scan()  # no-op without a loop, must not raise


def test_refresh_now_updates_snapshot_without_scanning_status(tmp_path):
    """refresh_now patches the snapshot from a synchronous cache-warm scan and
    never flips to 'scanning' — so a single-album mutation can reflect in one
    render with no async rescan (and no inbox busy-lock flash). See #11."""
    runner = ScanRunner(tmp_path)
    _album(tmp_path, "One")
    runner.refresh_now()
    assert {a.path.name for a in runner.albums()} == {"One"}
    assert runner.has_completed() is True
    assert runner.status()["state"] == "idle"  # never advertised a scan

    # A subsequent change shows up on the next refresh.
    _album(tmp_path, "Two")
    runner.refresh_now()
    assert {a.path.name for a in runner.albums()} == {"One", "Two"}


def test_request_scan_after_loop_close_is_noop(tmp_path):
    """A sync/reconcile thread can outlive the app's event loop (daemon thread,
    lifespan already torn down) and still call request_scan() as its last act.
    That must be a silent no-op, not 'RuntimeError: Event loop is closed'
    surfacing as a bogus 'reconcile run failed' (issue #52)."""
    runner = ScanRunner(tmp_path)

    async def go() -> None:
        runner.attach_loop()
        await _wait(runner.has_completed)

    asyncio.run(go())  # asyncio.run closes the loop on exit
    assert runner.is_engaged()  # still holds the (now closed) loop
    runner.request_scan()  # must not raise
    runner.reset_and_rescan()  # must not raise, must not clear the snapshot


def test_reset_and_rescan_no_loop_is_noop(tmp_path):
    """Before the runner is engaged, reset_and_rescan must be a safe no-op (the
    erase-sidecars handler may run before/without the background loop)."""
    runner = ScanRunner(tmp_path)
    runner._albums = ["stale"]  # type: ignore[list-item]
    runner.reset_and_rescan()  # no loop → must not raise, must not clear
    assert len(runner.albums()) == 1


def test_reset_and_rescan_drops_snapshot_and_reruns(tmp_path, monkeypatch):
    """After a nuke: reset_and_rescan clears the stale snapshot and runs a fresh
    scan, so the inbox shows 'Scanning…' then the rebuilt library."""
    music = tmp_path / "music"
    _album(music, "A")
    _album(music, "B")
    runner = ScanRunner(music)

    async def go() -> None:
        runner.attach_loop()
        await _await_scan(runner)
        assert len(runner.albums()) == 2
        entered = asyncio.Event()
        release = asyncio.Event()
        scan_once = runner._scan_once

        async def held_scan(*, visible: bool) -> None:
            entered.set()
            await release.wait()
            await scan_once(visible=visible)

        monkeypatch.setattr(runner, "_scan_once", held_scan)
        runner.reset_and_rescan()
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            # Observe the cleared snapshot before the rescan can refill it.
            assert runner.albums() == []
        finally:
            release.set()
        await _await_scan(runner)

    asyncio.run(go())
    assert len(runner.albums()) == 2  # repopulated by the fresh scan


def test_scan_now_is_synchronous_and_cache_backed(tmp_path):
    """scan_now() works off the loop (the sync runner's post-sync matching uses
    it) and populates/reuses the mtime cache so repeat scans are cheap."""
    music = tmp_path / "music"
    _album(music, "A")
    _album(music, "B")
    runner = ScanRunner(music)
    albums = runner.scan_now()  # no attach_loop needed
    assert {a.path.name for a in albums} == {"A", "B"}
    assert runner.cache_size() == 2  # cache populated
    assert len(runner.scan_now()) == 2  # second call (cache hits) still correct


def test_scan_runner_scans_and_reports(tmp_path):
    music = tmp_path / "music"
    _album(music, "A")
    _album(music, "B")
    runner = ScanRunner(music)

    async def go() -> None:
        runner.attach_loop()  # captures loop + kicks the initial scan
        await _wait(runner.has_completed)

    asyncio.run(go())

    assert runner.is_engaged()
    assert runner.has_completed()
    assert len(runner.albums()) == 2
    status = runner.status()
    assert status["state"] == "done"
    assert status["albums_found"] == 2
    assert status["dirs_scanned"] >= 2


def test_a_scan_counts_artists_as_it_goes_and_ends_on_the_artists_total(tmp_path, monkeypatch):
    """Progress counts artists as it does albums (#997): those the Library
    albums read so far credit, then the Artists page's total, which has the
    artists known only from an NFO too."""
    from harmonist import scanner
    from test.test_artist_web import ALICE, BOB, RELEASE, SOLO, make_album
    from test.test_nfo_inventory import write_nfo

    music = tmp_path / "music"
    make_album(music, "First", RELEASE, ["Alice"], [ALICE])
    make_album(music, "Second", SOLO, ["Bob"], [BOB])
    write_nfo(music, "metadata/Carol", "77777777-7777-4777-8777-777777777777", "Carol")
    runner = ScanRunner(music)
    # Hold the walk as it starts reading the second album.
    entered, release = threading.Event(), threading.Event()
    resolve = scanner._read_dir
    calls = 0

    def held(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            entered.set()
            release.wait(5)
        return resolve(*args, **kwargs)

    monkeypatch.setattr(scanner, "_read_dir", held)

    async def go() -> None:
        runner.attach_loop()
        loop = asyncio.get_running_loop()
        try:
            assert await loop.run_in_executor(None, entered.wait, 5)
            # One album read: its artist, and not yet the NFO's.
            status = runner.status()
            assert (status["state"], status["artists_found"]) == ("scanning", 1)
        finally:
            release.set()
        await _await_scan(runner)

    asyncio.run(go())
    status = runner.status()
    assert (status["albums_found"], status["artists_found"]) == (2, 3)


def test_scan_seq_advances_for_a_new_snapshot_and_not_for_an_identical_one(tmp_path):
    """The counter is the client's "a fresh snapshot exists" signal, and it is
    keyed on the snapshot being *different*, not on a scan having finished.

    A scan too fast to observe mid-flight still advances it — that is why the
    client watches the counter rather than the scanning→done edge. But the
    library is now swept hourly whether or not anything happened (#151), and a
    counter that ticked on every one of those would re-render the inbox every
    hour over a library nobody touched."""
    music = tmp_path / "music"
    _album(music, "A")
    runner = ScanRunner(music)

    async def go() -> None:
        runner.attach_loop()
        await _wait(runner.has_completed)
        first = runner.status()["seq"]
        assert first >= 1

        # Nothing on disk changed: the scan runs to completion, and the counter
        # must not move. Kicked in-loop and awaited directly rather than polled,
        # so "it finished" is certain — the completion this asserts about is
        # deliberately no longer observable through the status.
        await _scan_to_completion(runner)
        assert runner.status()["state"] == "done"  # it really did run
        assert runner.status()["seq"] == first

        # A new album is a new snapshot, so it does.
        _album(music, "B")
        await _scan_to_completion(runner)

    asyncio.run(go())
    assert runner.status()["seq"] == 2
    assert len(runner.albums()) == 2


def test_scan_runner_fires_on_first_complete_once(tmp_path):
    """The on-first-complete hook (used to kick reconcile on startup) fires
    exactly once — after the first scan, not on subsequent rescans."""
    music = tmp_path / "music"
    _album(music, "A")
    runner = ScanRunner(music)
    calls: list[int] = []
    runner.set_on_first_complete(lambda: calls.append(1))

    async def go() -> None:
        runner.attach_loop()
        await _await_scan(runner)
        # An unchanged scan does not advance seq; await the work itself.
        await _scan_to_completion(runner)

    asyncio.run(go())
    assert calls == [1]


def test_scan_runner_rescan_picks_up_new_album(tmp_path):
    music = tmp_path / "music"
    _album(music, "A")
    runner = ScanRunner(music)

    async def go() -> None:
        runner.attach_loop()
        try:
            await _await_scan(runner)
            assert len(runner.albums()) == 1
            # Publication precedes discovery recording. Await the whole scan:
            # closing its loop as soon as the album appears can strand storage
            # completion for the teardown hook on a different loop.
            _album(music, "B")
            await _scan_to_completion(runner)
        finally:
            await runner.close()
            await runner.jobs.close()

    asyncio.run(go())
    assert {a.path.name for a in runner.albums()} == {"A", "B"}


def test_a_rescan_reports_exactly_the_albums_it_rebuilt(tmp_path):
    """What the update flags are re-judged from (#758). An album the scan
    served from its cache is the same object, flag and all, and re-reading it
    would be a whole-library pass on every rescan; an album it rebuilt starts
    with no flag, and is the one that needs looking at again. The first scan
    reports nothing, because the startup warm-up already looks at everything."""
    from mutagen.mp4 import MP4

    music = tmp_path / "music"
    edited = _album(music, "A")
    _album(music, "B")
    runner = ScanRunner(music)
    reported: list[list[Path]] = []
    runner.set_on_rebuilt(lambda albums: reported.append([a.path for a in albums]))

    async def go() -> None:
        runner.attach_loop()
        await _wait(runner.has_completed)
        assert reported == []
        audio = MP4(edited / "01 Track.m4a")
        audio["\xa9gen"] = ["Ambient"]
        audio.save()
        await _scan_to_completion(runner)
        await _scan_to_completion(runner)  # nothing changed since

    asyncio.run(go())
    assert reported == [[edited]]


# ---------- Discovery records (#107) ----------


def _discovery_rows() -> list:
    from harmonist import activity_store
    from harmonist.activity_store import Source

    return [
        e
        for e in activity_store.recent(200, source=Source.AUDIT)
        if e.message.startswith(activity_store.DISCOVERY_EVENT)
    ]


def test_untouched_albums_are_recorded_without_claiming_when_they_arrived(tmp_path):
    """A sidecar-less album might have turned up ten minutes ago or ten years
    ago, and Harmonist cannot tell which. So the entry says what it actually
    knows — when it started keeping records — and nothing about arrival (#116)."""
    from harmonist import activity, activity_store, id_registry

    music = tmp_path / "music"
    _album(music, "A")
    _album(music, "B")
    activity_store.init(tmp_path / "activity.db")
    activity_store.clear()
    id_registry.set_library_root(music)
    runner = ScanRunner(music)

    async def go() -> None:
        runner.attach_loop()
        await _wait(runner.has_completed)
        await _wait(lambda: len(_discovery_rows()) == 2)

    asyncio.run(go())

    # Exact, not a substring: the old wording ("…already in your library") also
    # contained this, and the whole point is that the sentence stops here.
    entries = [e.message for e in activity.recent(20)]
    assert "Started tracking 2 albums" in entries, entries


def test_an_album_with_a_sidecar_is_never_recorded_as_discovered(tmp_path):
    """A sidecar means Harmonist has written to this album before, so it already
    HAS history. Recording a discovery anyway put an `album.discovered` row above
    the album's own download and tagging rows, dated later (#116)."""
    from harmonist import activity, activity_store, id_registry
    from harmonist import sidecar as scmod
    from harmonist.models import Sidecar

    music = tmp_path / "music"
    known = _album(music, "AlreadyKnown")
    _album(music, "Untouched")
    activity_store.init(tmp_path / "activity.db")
    id_registry.set_library_root(music)
    scmod.write(known, Sidecar(mb_release_id="rel-known"))
    activity_store.clear()  # forget the sidecar.create the write just audited
    runner = ScanRunner(music)

    async def go() -> None:
        runner.attach_loop()
        await _wait(runner.has_completed)
        await _wait(lambda: len(_discovery_rows()) == 1)
        await asyncio.sleep(0.05)  # give a wrong second row time to appear

    asyncio.run(go())

    rows = _discovery_rows()
    assert len(rows) == 1, [r.message for r in rows]
    assert "Untouched" in rows[0].message
    assert not any("AlreadyKnown" in r.message for r in rows)
    entries = [(e.message, e.album_label) for e in activity.recent(20)]
    assert ("Started tracking", "Untouched") in entries, entries


def test_an_album_added_later_is_recorded_once_and_only_once(tmp_path):
    from harmonist import activity_store, id_registry

    music = tmp_path / "music"
    _album(music, "Existing")
    activity_store.init(tmp_path / "activity.db")
    activity_store.clear()
    id_registry.set_library_root(music)
    runner = ScanRunner(music)

    async def go() -> None:
        runner.attach_loop()
        await _await_scan(runner)
        assert len(_discovery_rows()) == 1
        _album(music, "Arrived")
        await _scan_to_completion(runner)
        assert len(_discovery_rows()) == 2
        # A third scan with nothing new must add nothing — the scan runs
        # constantly, so a per-scan repeat would bury the feed.
        await _scan_to_completion(runner)

    asyncio.run(go())

    assert len(_discovery_rows()) == 2


def test_a_discovered_album_reaches_its_own_history_page(tmp_path):
    """The point of the record: for an ADOPTED album — no download, no sidecar —
    this is the only thing that answers "where did this come from?"."""
    from harmonist import activity_store, id_registry

    music = tmp_path / "music"
    _album(music, "Adopted")
    activity_store.init(tmp_path / "activity.db")
    activity_store.clear()
    id_registry.set_library_root(music)
    runner = ScanRunner(music)

    async def go() -> None:
        runner.attach_loop()
        await _await_scan(runner)

    asyncio.run(go())

    album = runner.albums()[0]
    assert not (album.path / ".harmonist.json").exists()  # no sidecar: id is path-derived
    history = [e.message for e in activity_store.album_history(album.id)]
    assert any(m.startswith(activity_store.DISCOVERY_EVENT) for m in history), history


def test_the_discovery_entry_carries_its_albums_as_what_changed(tmp_path):
    """One activity entry per scan, audit rows inside its action scope — so the
    feed says "a scan found N" while each row lands on its own album's page."""
    from harmonist import activity, activity_store, id_registry

    music = tmp_path / "music"
    _album(music, "A")
    _album(music, "B")
    activity_store.init(tmp_path / "activity.db")
    activity_store.clear()
    id_registry.set_library_root(music)
    runner = ScanRunner(music)

    async def go() -> None:
        runner.attach_loop()
        await _await_scan(runner)

    asyncio.run(go())

    entry = next(e for e in activity.recent(20) if "Started tracking" in e.message)
    assert entry.action_id, "discovery entry ran outside an action scope"
    detail = activity_store.audit_by_action([entry.action_id])[entry.action_id]
    assert len(detail) == 2  # one line per album, not one entry per album
    assert all(r.message.startswith(activity_store.DISCOVERY_EVENT) for r in detail)
    assert entry.album_id is None and entry.album_label is None  # several: none is "the" album


@pytest.mark.parametrize(
    "trigger", ["request_scan", "request_quiet_rescan", "reset_and_rescan", "request_refresh"]
)
@pytest.mark.parametrize("from_thread", [False, True], ids=["async-request", "sync-request"])
def test_background_discoveries_have_their_own_action(tmp_path, trigger, from_thread):
    """Scheduling a scan from a request must not attach discoveries to its action."""
    from harmonist import activity, activity_store, audit, id_registry

    music = tmp_path / "music"
    music.mkdir()
    activity_store.init(tmp_path / "activity.db")
    id_registry.set_library_root(music)
    runner = ScanRunner(music)

    async def go() -> str:
        runner.attach_loop()
        await _await_scan(runner)
        album = _album(music, "Discovered")
        with activity_store.action() as request_action:
            activity.info("Request outcome")
            audit.record("request.write")

            def request() -> None:
                assert activity_store.current_action() == request_action
                if trigger == "request_refresh":
                    runner.request_refresh({album})  # An unknown directory needs a full scan.
                else:
                    getattr(runner, trigger)()

            if from_thread:
                await asyncio.to_thread(request)
            else:
                request()
            # FIFO barrier: the scheduled kick has created the task before we await it.
            kicked = asyncio.get_running_loop().create_future()
            asyncio.get_running_loop().call_soon(kicked.set_result, None)
            await kicked
            await _await_scan(runner)
            assert activity_store.current_action() == request_action
        return request_action

    request_action = asyncio.run(go())
    discovery = next(e for e in activity.recent(20) if "Started tracking" in e.message)
    assert discovery.action_id is not None and discovery.action_id != request_action
    detail = activity_store.audit_by_action([request_action, discovery.action_id])
    assert [e.message for e in detail[request_action]] == ["request.write"]
    assert len(detail[discovery.action_id]) == 1
    assert detail[discovery.action_id][0].message.startswith(activity_store.DISCOVERY_EVENT)
    assert detail[discovery.action_id][0].album_id == runner.albums()[0].id


def test_coalesced_scans_get_separate_discovery_actions(tmp_path, monkeypatch):
    """A queued pass is its own outcome, even while the initiating request is alive."""
    from harmonist import activity, activity_store, id_registry

    music = tmp_path / "music"
    _album(music, "First")
    activity_store.init(tmp_path / "activity.db")
    id_registry.set_library_root(music)
    runner = ScanRunner(music)
    first_done = asyncio.Event()
    release = asyncio.Event()
    scan_once = runner._scan_once
    passes = 0

    async def held_scan(*, visible: bool) -> None:
        nonlocal passes
        await scan_once(visible=visible)
        passes += 1
        if passes == 1:
            first_done.set()
            await release.wait()

    monkeypatch.setattr(runner, "_scan_once", held_scan)

    async def go() -> tuple[str, str]:
        try:
            with activity_store.action() as first_request:
                runner.attach_loop()
                await asyncio.wait_for(first_done.wait(), 5)
                _album(music, "Second")
            with activity_store.action() as second_request:
                runner.request_scan()
                kicked = asyncio.get_running_loop().create_future()
                asyncio.get_running_loop().call_soon(kicked.set_result, None)
                await kicked
                release.set()
                await _await_scan(runner)
        finally:
            release.set()
        return first_request, second_request

    request_actions = asyncio.run(go())
    entries = [e for e in activity.recent(20) if "Started tracking" in e.message]
    assert passes == 2
    assert len(entries) == 2
    actions = {e.action_id for e in entries}
    assert None not in actions and len(actions) == 2
    assert actions.isdisjoint(request_actions)
    for entry in entries:
        assert entry.action_id is not None
        detail = activity_store.audit_by_action([entry.action_id])[entry.action_id]
        assert len(detail) == 1 and detail[0].album_id == entry.album_id


def test_a_lone_discovered_album_is_named_in_the_feed(tmp_path):
    """#672: "Started tracking 1 album" named no album, while every other line
    in the feed beside it did. With exactly one there is an album to name, so
    the entry carries it in the album column and links to its page."""
    from harmonist import activity, activity_store, id_registry

    music = tmp_path / "music"
    _album(music, "Adopted")
    activity_store.init(tmp_path / "activity.db")
    activity_store.clear()
    id_registry.set_library_root(music)
    runner = ScanRunner(music)

    async def go() -> None:
        runner.attach_loop()
        await _await_scan(runner)

    asyncio.run(go())

    album = runner.albums()[0]
    entry = next(e for e in activity.recent(20) if e.message.startswith("Started tracking"))
    assert entry.message == "Started tracking"
    assert (entry.album_id, entry.album_label) == (album.id, album.label)


# ---------------------------------------------------------------------------
# Refreshing ONE album from disk (#151)
# ---------------------------------------------------------------------------


def _add_track(album_dir: Path, name: str = "02 Another.m4a") -> None:
    shutil.copy(SINE_M4A, album_dir / name)


def test_refresh_album_picks_up_a_change_without_walking_the_library(tmp_path):
    """The album page's guarantee: what you are looking at is what is on disk
    now. A track added outside Harmonist — no watcher event, no scan — shows up
    on the refreshed album.

    And ONLY that album is re-read: a second album added at the same time stays
    invisible, which is what makes this affordable per page view on a NAS. A
    refresh that quietly re-walked the library would find it."""
    music = tmp_path / "music"
    a = _album(music, "A")
    runner = ScanRunner(music)

    async def go() -> None:
        runner.attach_loop()
        await _wait(runner.has_completed)

    asyncio.run(go())
    assert [x.track_count for x in runner.albums()] == [1]
    seq_before = runner.status()["seq"]

    _add_track(a)
    _album(music, "B")  # arrives at the same time, in a directory we don't name
    runner.refresh_album([a])

    assert {x.path.name: x.track_count for x in runner.albums()} == {"A": 2}
    assert runner.status()["seq"] == seq_before  # no scan was run to do it


def test_refresh_album_drops_an_album_whose_audio_has_gone(tmp_path):
    """A directory that reads fine but holds no audio any more is dropped — the
    same conclusion a full scan would reach about it."""
    music = tmp_path / "music"
    a = _album(music, "A")
    _album(music, "B")
    runner = ScanRunner(music)

    async def go() -> None:
        runner.attach_loop()
        await _wait(runner.has_completed)

    asyncio.run(go())
    assert len(runner.albums()) == 2

    for f in a.glob("*.m4a"):
        f.unlink()
    runner.refresh_album([a])

    assert {x.path.name for x in runner.albums()} == {"B"}
    assert runner.cache_size() == 1  # its cache entry went with it


def test_refresh_album_leaves_an_unreadable_directory_alone(tmp_path, monkeypatch):
    """A network mount blinking is not evidence that an album is gone. When the
    directory can't be read at all, the snapshot keeps what it had — the
    alternative is albums vanishing from the library over a transient EIO."""
    from harmonist import scanner as scanner_mod

    music = tmp_path / "music"
    a = _album(music, "A")
    runner = ScanRunner(music)

    async def go() -> None:
        runner.attach_loop()
        await _wait(runner.has_completed)

    asyncio.run(go())

    def boom(album_dir, names=None):
        raise OSError("stale NFS file handle")

    monkeypatch.setattr(scanner_mod, "read_dir", boom)
    runner.refresh_album([a])

    assert {x.path.name for x in runner.albums()} == {"A"}
