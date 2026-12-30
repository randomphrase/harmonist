"""The scan owns NFO discovery, including directories without audio."""

import os
import shutil
from unittest.mock import Mock

import pytest

from harmonist import artist_nfo, formats, scanner
from harmonist.web.scan_runner import ScanRunner
from test.helpers import refresh_changed
from test.test_artist_web import ALICE, BOB, artist_client
from test.test_scan_runner import _album

__all__ = ["artist_client"]


def write_nfo(root, directory, mbid=None, name="Local artist"):
    path = root / directory / "artist.nfo"
    path.parent.mkdir(parents=True, exist_ok=True)
    identity = f"<musicbrainzartistid>{mbid}</musicbrainzartistid>" if mbid else ""
    path.write_text(f"<artist><name>{name}</name>{identity}</artist>")
    return path


def test_global_inventory_finds_nfos_away_from_albums(artist_client):
    client, cfg, network = artist_client
    root = cfg.paths.music_dir
    match = write_nfo(root, "metadata/nested/unrelated name", BOB, "Alice")
    write_nfo(root, "metadata/no-id")
    write_nfo(root, "metadata/uncredited", "77777777-7777-4777-8777-777777777777")
    detail = client.get(f"/artist/{BOB}")
    assert detail.context["artist"].nfo_paths == (match,)
    assert detail.context["nfo"].profile.path == match
    network.assert_not_called()


def test_duplicate_ids_are_conflicts_even_when_a_source_is_requested(artist_client):
    client, cfg, _ = artist_client
    first = write_nfo(cfg.paths.music_dir, "metadata/one", BOB)
    second = write_nfo(cfg.paths.music_dir, "metadata/two", BOB)
    import hashlib

    selection = hashlib.sha256(str(first).encode()).hexdigest()[:24]
    detail = client.get(f"/artist/{BOB}?nfo={selection}")
    assert detail.context["nfo"].profile is None
    assert detail.context["nfo"].candidates == (first, second)
    assert detail.context["nfo"].errors
    assert str(first) in detail.text and str(second) in detail.text
    assert [
        a.mbid for a in client.get("/artists?nfo=conflict").context["artists_view"]["rows"]
    ] == [BOB]


def test_inventory_is_served_from_the_scan_without_request_time_discovery(
    artist_client, monkeypatch
):
    client, cfg, _ = artist_client
    path = write_nfo(cfg.paths.music_dir, "deep/metadata", BOB)
    runner = client.app.state.scan_runner
    runner.refresh_now()
    monkeypatch.setattr(runner, "is_engaged", lambda: True)
    read = Mock(side_effect=AssertionError("requests must use the inventory"))
    monkeypatch.setattr(artist_nfo, "read", read)
    monkeypatch.setattr(scanner, "iter_album_dirs", read)
    assert client.get(f"/artist/{BOB}").context["nfo"].profile.path == path
    assert client.get("/artists").status_code == 200
    read.assert_not_called()


def test_targeted_nfo_events_change_the_inventory_without_walking_or_reading_audio(
    tmp_path, monkeypatch
):
    path = write_nfo(tmp_path, "metadata", ALICE, "First")
    _album(tmp_path, "Unchanged audio")
    runner = ScanRunner(tmp_path)
    runner.refresh_now()
    seq = runner.status()["seq"]
    no_walk = Mock(side_effect=AssertionError("a settled NFO path needs no library walk"))
    monkeypatch.setattr(scanner, "iter_album_dirs", no_walk)
    monkeypatch.setattr(formats, "read_scan_fields", no_walk)
    original = path.stat()
    write_nfo(tmp_path, "metadata", ALICE, "Other")
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert refresh_changed(runner, {path})
    assert runner.nfo_inventory().for_artist(ALICE).profile.name == "Other"
    assert runner.status()["seq"] == seq + 1
    assert refresh_changed(runner, {path})
    assert runner.status()["seq"] == seq + 1
    path.write_text("<artist>")
    assert refresh_changed(runner, {path})
    assert runner.nfo_inventory().errors
    assert runner.nfo_inventory().for_artist(ALICE).profile is None
    path.unlink()
    assert refresh_changed(runner, {path})
    assert runner.nfo_inventory().paths == ()
    assert runner.nfo_inventory().errors == ()
    no_walk.assert_not_called()


def _linked_folder(root):
    """An NFO, and its path through a link to its folder. The walk follows no
    such link, but a watcher does. For one edit, polling reports both paths and
    Linux's native watcher reports only the link's (#1421)."""
    nfo = write_nfo(root, "Hunter_Game", ALICE)
    link = root / "Hunter" / "Game"
    link.parent.mkdir()
    link.symlink_to("../Hunter_Game", target_is_directory=True)
    return nfo, link / nfo.name


def _inventory_without_a_walk(root, monkeypatch, change, events):
    """What the events of `change` make of a scanned library, having checked
    that a scan afterwards says the same."""
    runner = ScanRunner(root)
    runner.refresh_now()
    change()
    with monkeypatch.context() as patch:
        patch.setattr(
            scanner,
            "iter_album_dirs",
            Mock(side_effect=AssertionError("a settled NFO path needs no library walk")),
        )
        assert refresh_changed(runner, events)
    inventory = runner.nfo_inventory()
    scanned = ScanRunner(root)
    scanned.refresh_now()
    assert inventory == scanned.nfo_inventory()
    return inventory


@pytest.mark.parametrize("reported", ["file", "link", "both"])
def test_an_edit_reported_through_a_folder_link_is_one_nfo(tmp_path, monkeypatch, reported):
    nfo, linked = _linked_folder(tmp_path)
    inventory = _inventory_without_a_walk(
        tmp_path,
        monkeypatch,
        lambda: write_nfo(tmp_path, "Hunter_Game", ALICE, "Edited"),
        {"file": {nfo}, "link": {linked}, "both": {nfo, linked}}[reported],
    )
    result = inventory.for_artist(ALICE)
    assert result.errors == ()
    assert result.profile is not None
    assert (result.profile.path, result.profile.name) == (nfo, "Edited")


@pytest.mark.parametrize("removed", ["file", "folder"])
def test_a_removal_reported_through_a_folder_link_leaves_nothing_listed(
    tmp_path, monkeypatch, removed
):
    nfo, linked = _linked_folder(tmp_path)
    inventory = _inventory_without_a_walk(
        tmp_path,
        monkeypatch,
        nfo.unlink if removed == "file" else lambda: shutil.rmtree(nfo.parent),
        {linked},
    )
    assert inventory.paths == ()
    assert inventory.errors == ()


def test_separate_nfos_still_conflict_when_one_is_reported_through_a_link(tmp_path, monkeypatch):
    nfo, linked = _linked_folder(tmp_path)
    other = tmp_path / "Other" / "artist.nfo"
    inventory = _inventory_without_a_walk(
        tmp_path, monkeypatch, lambda: write_nfo(tmp_path, "Other", ALICE), {linked, other}
    )
    assert inventory.for_artist(ALICE).candidates == (nfo, other)
    assert inventory.for_artist(ALICE).errors


def test_an_nfo_that_is_itself_a_link_is_listed_as_the_scan_lists_it(tmp_path, monkeypatch):
    # The walk lists a file by its name in the folder, wherever its data is.
    nfo = write_nfo(tmp_path, "Hunter_Game", ALICE)
    link = tmp_path / "Hunter" / "artist.nfo"
    link.parent.mkdir()
    inventory = _inventory_without_a_walk(
        tmp_path, monkeypatch, lambda: link.symlink_to(nfo), {link}
    )
    assert inventory.paths == (link, nfo)


def test_an_nfo_through_a_link_out_of_the_library_is_not_the_librarys(tmp_path, monkeypatch):
    root = tmp_path / "library"
    nfo = write_nfo(root, "Hunter_Game", ALICE)
    outside = write_nfo(tmp_path, "elsewhere", ALICE)
    link = root / "link"
    link.symlink_to(outside.parent, target_is_directory=True)
    inventory = _inventory_without_a_walk(
        root,
        monkeypatch,
        lambda: write_nfo(tmp_path, "elsewhere", ALICE, "Edited"),
        {link / outside.name},
    )
    assert inventory.paths == (nfo,)
    assert inventory.identities_complete


def test_an_edit_reported_under_the_librarys_real_path_is_one_nfo(tmp_path, monkeypatch):
    real = tmp_path / "real"
    nfo = write_nfo(real, "Hunter_Game", ALICE)
    root = tmp_path / "library"
    root.symlink_to(real, target_is_directory=True)
    inventory = _inventory_without_a_walk(
        root, monkeypatch, lambda: write_nfo(real, "Hunter_Game", ALICE, "Edited"), {nfo}
    )
    assert inventory.paths == (root / "Hunter_Game" / "artist.nfo",)
    assert inventory.for_artist(ALICE).errors == ()


@pytest.mark.parametrize("reported", ["library", "real"])
def test_a_change_to_the_library_folder_itself_requests_a_scan(tmp_path, reported):
    (tmp_path / "real").mkdir()
    (tmp_path / "library").symlink_to("real", target_is_directory=True)
    runner = ScanRunner(tmp_path / "library")
    runner.refresh_now()
    assert not refresh_changed(runner, {tmp_path / reported})


def test_full_rescan_discovers_and_removes_nfos_in_non_album_directories(tmp_path):
    runner = ScanRunner(tmp_path)
    runner.refresh_now()
    path = write_nfo(tmp_path, "new/tree", ALICE)
    runner.refresh_now()
    assert runner.nfo_inventory().paths == (path,)
    path.unlink()
    runner.refresh_now()
    assert runner.nfo_inventory().paths == ()
