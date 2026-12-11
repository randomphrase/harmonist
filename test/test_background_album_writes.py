"""Accepted album writes outlive HTTP, while review refusals stay immediate."""

import copy
import threading

import pytest

from harmonist import (
    activity_store,
    album_artwork,
    artwork_store,
    formats,
    mb_lookup,
    retag,
    tagger,
)
from test import test_web
from test.helpers import finish_writes, finished_message, start_file_write

cfg = test_web.cfg
client = test_web.client


def _apply(client, cfg, monkeypatch):
    release = test_web._release_for_match("rel-background", n_tracks=2)
    folder = test_web._release_backed_album_with_art(
        cfg, "Background", release["id"], covers=[None, None]
    )
    monkeypatch.setattr("harmonist.mb_lookup.fetch_release", lambda mbid: release)
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **k: None)
    aid = test_web._id_for(cfg, folder)
    return aid, folder, release


def _operation(kind, client, cfg, monkeypatch):
    if kind == "apply":
        aid, folder, _ = _apply(client, cfg, monkeypatch)
        return aid, folder, f"/retag/{aid}", {}, retag, "tag_with_release"
    if kind == "artwork":
        folder = test_web._album_with_art(
            cfg, "Background", covers=[test_web._png(1), None], folder=test_web._png(2)
        )
        aid = test_web._id_for(cfg, folder)
        plan = test_web._form_value(client.get(f"/album/{aid}/artwork").text, "plan")
        return aid, folder, f"/album/{aid}/artwork/update", {"plan": plan}, album_artwork, "apply"
    if kind == "undo-tags":
        aid, folder, anchor = test_web._tagging_with_tag_changes(cfg, "Background")
        return aid, folder, f"/tags/restore/{aid}", {"event_id": anchor}, tagger, "revert_tags"
    artwork_store.configure(cfg.paths.config_dir / "artwork")
    aid, folder, anchor, _ = test_web._tagging_with_artwork_change(cfg, "Background")
    return aid, folder, f"/artwork/restore/{aid}", {"event_id": anchor}, tagger, "restore_artwork"


@pytest.mark.parametrize("kind", ["apply", "artwork", "undo-tags", "undo-artwork"])
def test_album_actions_answer_while_held_and_exclude_sidecar_actions(
    kind, client, cfg, monkeypatch
):
    aid, folder, url, data, module, method = _operation(kind, client, cfg, monkeypatch)
    entered, release = threading.Event(), threading.Event()
    original = getattr(module, method)

    def held(*args, **kwargs):
        entered.set()
        assert release.wait(5), "the HTTP request waited for the write"
        return original(*args, **kwargs)

    monkeypatch.setattr(module, method, held)
    try:
        response = client.post(url, data=data)
        assert response.status_code == 200
        assert "album-write-accepted" in response.headers["HX-Trigger"]
        assert entered.wait(5)
        assert client.get(f"/album/{aid}/revision").json()["writing"]
        refusal = client.post(f"/forget/{aid}")
        assert "already being written" in refusal.text
        assert folder not in client.app.state.forgotten_paths
    finally:
        release.set()
        finish_writes(client.app)
    assert not client.app.state.scan_runner.jobs.writes.any_writing()
    assert "Write failed" not in finished_message()


@pytest.mark.parametrize("changed", ["release", "files"])
def test_page_apply_rechecks_its_review_after_waiting_for_capacity(
    changed, client, cfg, monkeypatch, tmp_path
):
    aid, folder, release = _apply(client, cfg, monkeypatch)
    jobs = client.app.state.scan_runner.jobs
    jobs.writes._capacity = 1
    entered, proceed = threading.Event(), threading.Event()

    def blocker():
        entered.set()
        assert proceed.wait(5)

    try:
        assert jobs.sync(lambda: start_file_write(jobs, [tmp_path / "unrelated"], blocker)) is None
        assert entered.wait(5)
        response = client.post(f"/retag/{aid}")
        assert "album-write-accepted" in response.headers["HX-Trigger"]
        assert jobs.writes.writing([folder])
        if changed == "release":
            newer = copy.deepcopy(release)
            newer["title"] = "A different answer"
            activity_store.store_release(
                release["id"], "+".join(sorted(mb_lookup.RELEASE_INCLUDES)), newer
            )
        else:
            path = next(folder.glob("*.m4a"))
            formats.write_owned(path, {**formats.read_owned(path), "title": "Edited elsewhere"})
        before = {p: p.read_bytes() for p in folder.iterdir() if p.is_file()}
    finally:
        proceed.set()
        finish_writes(client.app)
    assert {p: p.read_bytes() for p in before} == before
    assert "Not applied" in finished_message()


def test_reservation_survives_pending_history_and_publication(client, cfg, monkeypatch):
    aid, folder, _ = _apply(client, cfg, monkeypatch)
    entered, release = threading.Event(), threading.Event()
    original = activity_store.record_tag_changes
    actions = []

    def pending_history(*args, **kwargs):
        actions.append(activity_store.current_action())
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(activity_store, "record_tag_changes", pending_history)
    try:
        response = client.post(f"/retag/{aid}")
        assert "album-write-accepted" in response.headers["HX-Trigger"]
        assert entered.wait(5)
        assert client.app.state.scan_runner.jobs.writes.writing([folder])
        assert "already being written" in client.post(f"/forget/{aid}").text
    finally:
        release.set()
        finish_writes(client.app)
    events = activity_store.album_history(aid)
    completed = next(e for e in events if e.message.startswith("Re-tagged"))
    assert actions and all(action == completed.action_id for action in actions)
    assert completed.action_id is not None
    assert not client.app.state.scan_runner.jobs.writes.any_writing()
