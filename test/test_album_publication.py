"""Library readers keep one coherent view while assessments finish elsewhere."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event, current_thread

import pytest

from harmonist import contributions, gardener, mb_cache, sidecar
from harmonist.models import Album
from harmonist.transforms import TaggingChoices, TagTransform
from harmonist.web.scan_runner import ScanRunner
from test.test_gardener import _named_updates, _release, _store, _tagged


def test_assessing_an_album_does_not_change_a_readers_snapshot(tmp_path):
    _tagged(tmp_path, _release())
    runner = ScanRunner(tmp_path)
    runner.refresh_now()
    reading = runner.albums()[0]

    assessment = gardener.refresh_flag(reading, _release("A different title"))

    assert assessment.verdict is not None
    assert not reading.update_available
    assert reading.mb_version is None


def test_a_contribution_fetch_does_not_change_a_readers_snapshot(tmp_path):
    _tagged(tmp_path, _release())
    runner = ScanRunner(tmp_path)
    runner.refresh_now()
    reading = runner.albums()[0]
    before = reading.contribution_observation
    fetched = _release()
    fetched["barcode"] = "123456789012"

    contributions.observe(reading, fetched, None)

    assert reading.contribution_observation is before


def test_publishing_an_assessment_preserves_readers_and_unchanged_scans(tmp_path):
    _tagged(tmp_path, _release())
    runner = ScanRunner(tmp_path)
    runner.refresh_now()
    gardener.configure(None, owner=runner)
    reading = runner.albums()[0]
    sequence = runner.seq

    result = gardener.refresh_flag(reading, _release("A different title"))

    assert result.accepted
    assert runner.albums()[0].update_available
    assert not reading.update_available
    assert runner.seq > sequence
    published = runner.albums()[0]
    runner.refresh_now()
    assert runner.albums()[0] is published


@pytest.mark.parametrize("folders", [1, 2])
def test_a_refresh_overtaking_an_assessment_requeues_current_reading(
    tmp_path, monkeypatch, folders
):
    tagged = _tagged(tmp_path, _release(tracks=folders), tracks=folders)
    if folders == 2:
        second = tagged.path.parent / "Second folder"
        second.mkdir()
        (tagged.path / "02 Track 2.m4a").rename(second / "02 Track 2.m4a")
        assert tagged.sidecar is not None
        sidecar.write(second, tagged.sidecar)
    runner = ScanRunner(tmp_path)
    runner.refresh_now()
    gardener.configure(None, owner=runner)
    reading = runner.albums()[0]
    assert len(runner.albums()) == 1
    assert len(reading.folders) == folders
    entered, release = Event(), Event()
    plan = gardener.plan_for
    rechecks: list[Album] = []
    runner.set_on_rebuilt(rechecks.extend)

    def held(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return plan(*args, **kwargs)

    monkeypatch.setattr(gardener, "plan_for", held)
    with ThreadPoolExecutor(max_workers=1) as worker:
        pending = worker.submit(
            gardener.refresh_flag, reading, _release("A different title", tracks=folders)
        )
        try:
            assert entered.wait(5)
            assert reading.sidecar is not None
            changed = reading.folders[-1]
            sidecar.write(changed, replace(reading.sidecar, notes="Changed during assessment"))
            runner.refresh_album((changed,))
            current = runner.albums()[0]
            rechecks.clear()
        finally:
            release.set()
        result = pending.result(5)

    assert not result.accepted
    assert runner.albums()[0] is current
    assert not current.update_available
    assert rechecks == [current]


def test_settings_change_overtaking_assessment_requeues_without_publishing(tmp_path, monkeypatch):
    _tagged(tmp_path, _release())
    runner = ScanRunner(tmp_path)
    runner.refresh_now()
    choices = TaggingChoices()
    gardener.configure(lambda: choices, owner=runner)
    reading = runner.albums()[0]
    entered, release = Event(), Event()
    plan = gardener.plan_for
    rechecks: list[Album] = []
    runner.set_on_rebuilt(rechecks.extend)

    def held(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return plan(*args, **kwargs)

    monkeypatch.setattr(gardener, "plan_for", held)
    with ThreadPoolExecutor(max_workers=1) as worker:
        pending = worker.submit(gardener.refresh_flag, reading, _release("A different title"))
        try:
            assert entered.wait(5)
            choices = replace(choices, transforms=frozenset({TagTransform.ALBUM_DISAMBIGUATION}))
        finally:
            release.set()
        result = pending.result(5)

    assert not result.accepted
    assert runner.albums()[0] is reading
    assert rechecks == [reading]


def test_new_cached_payload_overtaking_assessment_cannot_publish_old_verdict(tmp_path, monkeypatch):
    _tagged(tmp_path, _release())
    older = _release("Older title")
    _store(older)
    runner = ScanRunner(tmp_path)
    runner.refresh_now()
    gardener.configure(None, owner=runner)
    reading = runner.albums()[0]
    entered, release = Event(), Event()
    plan = gardener.plan_for
    rechecks: list[Album] = []
    runner.set_on_rebuilt(rechecks.extend)

    def held(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return plan(*args, **kwargs)

    monkeypatch.setattr(gardener, "plan_for", held)
    with ThreadPoolExecutor(max_workers=1) as worker:
        pending = worker.submit(gardener.refresh_flag, reading, older)
        try:
            assert entered.wait(5)
            _store(_release("Latest title"))
        finally:
            release.set()
        result = pending.result(5)

    assert not result.accepted
    assert runner.albums()[0] is reading
    assert rechecks == [reading]


def test_an_unrelated_album_refresh_does_not_invalidate_a_result(tmp_path):
    _tagged(tmp_path, _release(), name="First")
    _tagged(tmp_path, _release(mbid="rel-bbb"), name="Second")
    runner = ScanRunner(tmp_path)
    runner.refresh_now()
    first, second = sorted(runner.albums(), key=lambda a: a.path.name)
    result = gardener.refresh_flag(first, _release("Updated title"))

    assert second.sidecar is not None
    sidecar.write(second.path, replace(second.sidecar, notes="Unrelated edit"))
    runner.refresh_album(second.folders)
    assert runner.publish_observations(first, result.album)
    assert runner.current(first).update_available
    assert not first.update_available


@pytest.mark.parametrize("second_mbid", ["rel-bbb", "rel-aaa"])
def test_a_blocked_assessment_does_not_delay_another_local_copy(tmp_path, monkeypatch, second_mbid):
    _tagged(tmp_path, _release(), name="First")
    _tagged(tmp_path, _release(mbid=second_mbid), name="Second")
    runner = ScanRunner(tmp_path)
    runner.refresh_now()
    gardener.configure(None, owner=runner)
    first, second = sorted(runner.albums(), key=lambda a: a.path.name)
    entered, release = Event(), Event()
    plan = gardener.plan_for

    def held(album, *args, **kwargs):
        if album.path == first.path:
            entered.set()
            assert release.wait(10)
        return plan(album, *args, **kwargs)

    monkeypatch.setattr(gardener, "plan_for", held)
    with ThreadPoolExecutor(max_workers=2) as workers:
        pending = workers.submit(gardener.refresh_flag, first, _release("First update"))
        try:
            assert entered.wait(5)
            other = workers.submit(
                gardener.refresh_flag, second, _release("Second update", mbid=second_mbid)
            ).result(5)
            assert other.accepted
            assert runner.current(second).update_available
            assert not pending.done()
        finally:
            release.set()
        assert pending.result(5).accepted


@pytest.mark.parametrize("case", ["newer", "unchanged", "same"])
def test_newer_assessment_wins_the_gap_after_cache_validation(tmp_path, monkeypatch, case):
    baseline = _release()
    older = _release("Latest title" if case == "same" else "Older title")
    newer = _release("Latest title")
    already_current = case == "unchanged"
    _tagged(tmp_path, baseline)
    _store(older)
    runner = ScanRunner(tmp_path)
    runner.refresh_now()
    gardener.configure(None, owner=runner)
    reading = runner.albums()[0]
    if already_current:
        _store(newer)
        checked_at = mb_cache.fetched_at(str(newer["id"]))
        monkeypatch.setattr(mb_cache, "fetched_at", lambda _: checked_at)
        reading = gardener.refresh_flag(reading, newer).album
        _store(older)
    sequence = runner.seq
    entered, release = Event(), Event()
    stored = mb_cache.stored_release
    rechecks: list[Album] = []
    runner.set_on_rebuilt(rechecks.extend)

    def held(mbid):
        cached = stored(mbid)
        if cached == older and not entered.is_set():
            entered.set()
            assert release.wait(10)
        return cached

    monkeypatch.setattr(mb_cache, "stored_release", held)
    with ThreadPoolExecutor(max_workers=2) as workers:
        pending = workers.submit(gardener.refresh_after_fetch, reading, older, before=baseline)
        try:
            assert entered.wait(5)
            _store(newer)
            winner = workers.submit(
                gardener.refresh_after_fetch, reading, newer, before=baseline
            ).result(5)
            assert winner.accepted
            assert winner.news is not already_current
            if already_current:
                assert runner.seq == sequence
            current = runner.albums()[0]
        finally:
            release.set()
        loser = pending.result(5)

    assert loser.accepted is (case == "same")
    assert not loser.news
    assert runner.albums()[0] == current
    assert current.mb_version == gardener.release_version(newer)
    assert rechecks == ([] if case == "same" else [current])
    assert _named_updates() == (
        []
        if already_current
        else [(reading.id, reading.label, "Update available from MusicBrainz (identity)")]
    )


@pytest.mark.parametrize(
    ("older_title", "newer_title", "news", "flagged"),
    [
        ("Test Album", "Latest title", True, True),
        ("Older title", "Latest title", False, True),
        ("Older title", "Test Album", False, False),
    ],
)
def test_publication_retry_uses_the_accepted_verdict_without_replanning(
    tmp_path, monkeypatch, older_title, newer_title, news, flagged
):
    baseline = _release()
    older, newer = _release(older_title), _release(newer_title)
    _tagged(tmp_path, baseline)
    _store(older)
    runner = ScanRunner(tmp_path)
    runner.refresh_now()
    gardener.configure(None, owner=runner)
    reading = runner.albums()[0]
    old_checked, new_checked, finish_old, finish_new = Event(), Event(), Event(), Event()
    stored = mb_cache.stored_release
    plan = gardener.plan_for
    newer_plans: list[str] = []

    def held(mbid):
        cached = stored(mbid)
        if current_thread().name.startswith("older"):
            old_checked.set()
            assert finish_old.wait(10)
        elif not new_checked.is_set():
            new_checked.set()
            assert finish_new.wait(10)
        return cached

    def counted(album, release, **kwargs):
        if current_thread().name.startswith("newer"):
            newer_plans.append(release["title"])
        return plan(album, release, **kwargs)

    monkeypatch.setattr(mb_cache, "stored_release", held)
    monkeypatch.setattr(gardener, "plan_for", counted)
    with (
        ThreadPoolExecutor(max_workers=1, thread_name_prefix="older") as old_worker,
        ThreadPoolExecutor(max_workers=1, thread_name_prefix="newer") as new_worker,
    ):
        first = old_worker.submit(gardener.refresh_after_fetch, reading, older, before=baseline)
        try:
            assert old_checked.wait(5)
            _store(newer)
            second = new_worker.submit(
                gardener.refresh_after_fetch, reading, newer, before=baseline
            )
            assert new_checked.wait(5)
            finish_old.set()
            assert first.result(5).accepted
        finally:
            finish_old.set()
            finish_new.set()
        result = second.result(5)

    assert result.accepted
    assert result.news is news
    assert result.album.update_available is flagged
    assert runner.albums()[0] is result.album
    assert result.album.mb_version == gardener.release_version(newer)
    assert newer_plans == (["Test Album", newer_title] if flagged else ["Test Album"])
    assert len(_named_updates()) == 1


def test_acceptance_claims_news_before_activity_io(tmp_path, monkeypatch):
    baseline, newer = _release(), _release("Latest title")
    _tagged(tmp_path, baseline)
    _store(newer)
    runner = ScanRunner(tmp_path)
    runner.refresh_now()
    gardener.configure(None, owner=runner)
    reading = runner.albums()[0]
    entered, release = Event(), Event()
    record = gardener._record_updates

    def held(albums):
        entered.set()
        assert release.wait(10)
        record(albums)

    monkeypatch.setattr(gardener, "_record_updates", held)
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(gardener.refresh_after_fetch, reading, newer, before=baseline)
        try:
            assert entered.wait(5)
            second = workers.submit(
                gardener.refresh_after_fetch, reading, newer, before=baseline
            ).result(5)
            assert second.accepted and not second.news
        finally:
            release.set()
        assert first.result(5).news

    assert len(_named_updates()) == 1


def test_failed_read_preserves_a_concurrently_accepted_verdict(tmp_path, monkeypatch, caplog):
    baseline, newer = _release(), _release("Latest title")
    _tagged(tmp_path, baseline)
    _store(newer)
    runner = ScanRunner(tmp_path)
    runner.refresh_now()
    gardener.configure(None, owner=runner)
    reading = runner.albums()[0]
    entered, release = Event(), Event()
    plan = gardener.plan_for

    def unreadable(album, payload, **kwargs):
        if current_thread().name.startswith("unreadable") and payload == newer:
            entered.set()
            assert release.wait(10)
            raise OSError("NAS unavailable")
        return plan(album, payload, **kwargs)

    monkeypatch.setattr(gardener, "plan_for", unreadable)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="unreadable") as worker:
        pending = worker.submit(gardener.refresh_after_fetch, reading, newer, before=baseline)
        try:
            assert entered.wait(5)
            winner = gardener.refresh_after_fetch(reading, newer, before=baseline)
            assert winner.accepted and winner.news
        finally:
            release.set()
        result = pending.result(5)

    assert result.accepted and not result.news
    assert result.plan is None and result.verdict is None
    assert result.album == winner.album
    assert runner.albums()[0] == winner.album
    assert "NAS unavailable" in caplog.text
    assert len(_named_updates()) == 1
