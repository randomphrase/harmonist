"""Only the displayed group of album folders moves for Navidrome (#1430)."""

import json
import shutil
from pathlib import Path
from uuid import UUID

import pytest

from harmonist import activity_store, scanner
from test.test_artist_image_selection import picture
from test.test_artist_web import make_album
from test.test_navidrome import (
    ARTIST,
    ARTIST_ID,
    DISRUPTIVE_TILE,
    FIRST,
    OUTLIER,
    SECOND,
    artists,
    library,
    page,
)
from test.test_nfo_inventory import write_nfo

ARTIST_PAGE = f"/artist/{ARTIST_ID}"
MOVE = ARTIST_PAGE + "/move-albums"
FOURTH = "Other Records/Twoism"
MOVE_BUTTON = f'#navidrome-artwork button[hx-post="{MOVE}"]'


@pytest.fixture
def music(tmp_path):
    root = tmp_path / "music"
    write_nfo(root, ARTIST, ARTIST_ID, ARTIST)
    picture(root / ARTIST, "artist.jpg")
    return root


def action(button):
    assert button and button["hx-post"] == MOVE and "hx-confirm" not in button.attrs
    fields = json.loads(button["hx-vals"])
    assert set(fields) <= {"token", "event_id"}
    return fields


def move_data(client):
    return action(page(client.get(ARTIST_PAGE)).select_one(MOVE_BUTTON))


def test_move_together_from_either_page_and_undo(music):
    client = library(music, FIRST, SECOND, OUTLIER, FOURTH)
    (music / OUTLIER / "notes.txt").write_text("keep this")
    original = page(client.get(ARTIST_PAGE))
    assert original.select_one(MOVE_BUTTON).get_text(strip=True) == "Move 2 albums"
    links = [t.a["href"] for t in original.select(DISRUPTIVE_TILE)]
    assert len(links) == 2
    for url in links:
        assert page(client.get(url)).select_one(MOVE_BUTTON).text == "Move 2 albums"
    paths = [Path(OUTLIER), Path(FOURTH)]
    before = {p: {f.name: f.read_bytes() for f in (music / p).iterdir()} for p in paths}
    evidence = original.select_one("#navidrome-artwork .navidrome-evidence")
    details = evidence.select("details")[-1]
    assert details.summary.text == "Why moving these albums helps"
    assert "the top of your library" in details.text
    button = evidence.select_one("button")
    assert details.find_next_sibling() and details.find_next_sibling().find("button") == button

    def preview(panel):
        return {
            tuple(dd.get_text(strip=True) for dd in pair.select("dd"))
            for pair in panel.select("dl")
        }

    expected = {(str(p), str(Path(ARTIST) / p.name)) for p in paths}
    assert preview(details) == expected
    data = action(button)
    for url in links:
        album_page = page(client.get(url))
        assert action(album_page.select_one(MOVE_BUTTON)) == data
        assert preview(album_page.select_one("#navidrome-artwork details")) == expected
    assert all((music / p).exists() for p in paths)
    assert client.post(MOVE, data=data).status_code == 200
    for path in paths:
        assert not (music / path).exists()
        new = music / ARTIST / path.name
        assert {f.name: f.read_bytes() for f in new.iterdir()} == before[path]
    assert artists(client) == []
    assert client.post(MOVE, data=data).status_code == 409
    for url in links:
        album = page(client.get(url))
        assert not album.select_one("#navidrome-artwork")
        assert "album.folder.moved" in album.text
    detail = page(client.get(ARTIST_PAGE))
    undo = detail.select_one(f'.album-history button[hx-post="{MOVE}"]')
    assert undo and "album-history__audit" not in undo.find_parent("li")["class"]
    params = action(undo)
    for url in links:
        album_undo = page(client.get(url)).select_one(f'.album-history button[hx-post="{MOVE}"]')
        assert action(album_undo) == params
        assert "2 albums" in album_undo.text
    (music / FOURTH).mkdir()
    assert client.post(MOVE, data=params).status_code == 409
    assert not (music / OUTLIER).exists()
    (music / FOURTH).rmdir()
    assert client.post(MOVE, data=params).status_code == 200
    assert client.post(MOVE, data=params).status_code == 409
    assert artists(client) == [ARTIST_ID]
    assert (music / OUTLIER / "notes.txt").read_text() == "keep this"
    assert not page(client.get(ARTIST_PAGE)).select_one(f'.album-history button[hx-post="{MOVE}"]')
    history = activity_store.artist_history(ARTIST_ID)
    assert len({e.action_id for e in history if e.message.startswith("album.folder.moved ")}) == 2


@pytest.mark.parametrize(
    "change", ["collision", "nested", "replaced", "new_album", "artwork", "link"]
)
def test_stale_group_never_moves_even_the_first_album(music, change):
    client = library(music, FIRST, SECOND, OUTLIER, FOURTH)
    data = move_data(client)
    if change == "collision":
        (music / ARTIST / "TWOISM").mkdir()
    if change == "nested":
        make_album(music, FOURTH + "/Other", "unrelated", ["Other"], [], confirmed=False)
    if change == "replaced":
        (music / FOURTH).rename(music.parent / "original")
        shutil.copytree(music.parent / "original", music / FOURTH)
    if change == "new_album":
        make_album(music, "Elsewhere/Another", "another", [ARTIST], [ARTIST_ID])
    if change == "artwork":
        (music / ARTIST / "artist.jpg").unlink()
    if change == "link":
        (music / FOURTH / "link").symlink_to(music.parent)
    assert client.post(MOVE, data=data).status_code == 409
    for path in (OUTLIER, FOURTH):
        assert (music / path / "01.m4a").is_file()


def test_one_album_and_a_real_destination_can_move_even_without_a_tile_badge(music):
    client = library(music, OUTLIER)
    detail = page(client.get(ARTIST_PAGE))
    assert not detail.select(DISRUPTIVE_TILE)
    assert detail.select_one(MOVE_BUTTON).text == "Move album"
    data = move_data(client)
    assert client.post(MOVE, data={**data, "token": "wrong"}).status_code == 409
    with client.app.state.scan_runner.jobs.writes.reserve([music / OUTLIER]).executing():
        assert client.post(MOVE, data=data).status_code == 409
    assert client.post(MOVE, data=data).status_code == 200
    assert (music / ARTIST / Path(OUTLIER).name / "01.m4a").exists()
    assert artists(client) == []


def test_collision_explains_why_there_is_no_move(music):
    client = library(music, FIRST, SECOND, OUTLIER)
    (music / ARTIST / Path(OUTLIER).name).mkdir()
    detail = page(client.get(ARTIST_PAGE))
    assert not detail.select_one(MOVE_BUTTON)
    assert "already exists" in detail.select_one("#navidrome-artwork").text
    assert client.post(MOVE, data={"token": "stale"}).status_code == 409


def test_second_rename_failure_restores_the_first_and_keeps_audit(music, monkeypatch):
    from harmonist import album_moves

    client = library(music, FIRST, SECOND, OUTLIER, FOURTH)
    data = move_data(client)
    actual = album_moves.rename
    calls = []

    def fail_second(root, move):
        calls.append(move.source)
        if len(calls) == 2:
            raise OSError("busy")
        actual(root, move)

    monkeypatch.setattr(album_moves, "rename", fail_second)
    assert client.post(MOVE, data=data).status_code == 409
    assert len(calls) == 3
    for path in (OUTLIER, FOURTH):
        assert (music / path / "01.m4a").is_file()
    assert any(
        e.message.startswith("album.folder.move ") for e in activity_store.artist_history(ARTIST_ID)
    )
    assert not page(client.get(ARTIST_PAGE)).select_one(f'.album-history button[hx-post="{MOVE}"]')


def test_a_shared_target_is_not_an_artist_folder(music):
    client = library(music, FIRST, OUTLIER)
    make_album(music, ARTIST + "/Other", "mixed", ["Other"], [], confirmed=False)
    panel = page(client.get(ARTIST_PAGE)).select_one("#navidrome-artwork")
    assert panel and "another artist" in panel.text and not panel.select_one("button")
    assert "Why moving" not in panel.text and "Proposed folder" not in panel.text
    assert client.post(MOVE, data={"token": "stale"}).status_code == 409


def test_a_dismissed_or_ambiguous_finding_cannot_authorize_a_move(music):
    client = library(music, FIRST, OUTLIER)
    data = move_data(client)
    form = page(client.get(ARTIST_PAGE)).select_one("#navidrome-artwork form")
    assert (
        client.post(
            form.select_one("input[type=checkbox]")["hx-post"],
            data={"evidence": form.input["value"], "ignore": "true"},
        ).status_code
        == 200
    )
    assert client.post(MOVE, data=data).status_code == 409
    (music / "Warp Records/artist.jpg").symlink_to(music / ARTIST / "artist.jpg")
    assert not page(client.get(ARTIST_PAGE)).select_one(MOVE_BUTTON)
    assert client.post(MOVE, data={"token": "stale"}).status_code == 409


def test_no_replace_even_if_an_empty_folder_appears_after_listing(music, monkeypatch):
    from harmonist import folder_ops

    client = library(music, FIRST, OUTLIER)
    data = move_data(client)
    actual = folder_ops._RENAME
    assert actual is not None
    target = music / ARTIST / Path(OUTLIER).name
    made = []

    def race(*args):
        target.mkdir()
        made.append(target.stat().st_ino)
        return actual(*args)

    monkeypatch.setattr(folder_ops, "_RENAME", race)
    assert client.post(MOVE, data=data).status_code == 409
    assert made == [target.stat().st_ino] and not list(target.iterdir())
    assert (music / OUTLIER / "01.m4a").is_file()


def test_unrecorded_move_is_rolled_back(music, monkeypatch):
    client = library(music, FIRST, OUTLIER)
    data = move_data(client)

    async def unavailable(*args):
        raise activity_store.StoreUnavailableError("History unavailable")

    monkeypatch.setattr(client.app.state.scan_runner.jobs.store, "record_album_move", unavailable)
    assert client.post(MOVE, data=data).status_code == 409
    assert (music / OUTLIER / "01.m4a").exists()
    assert not (music / ARTIST / Path(OUTLIER).name).exists()
    assert not page(client.get(ARTIST_PAGE)).select_one(f'.album-history button[hx-post="{MOVE}"]')


def test_a_file_added_since_the_page_was_drawn_requires_a_refresh(music):
    client = library(music, FIRST, OUTLIER)
    data = move_data(client)
    (music / OUTLIER / "extra.txt").write_text("not reviewed")
    assert client.post(MOVE, data=data).status_code == 409
    assert client.post(MOVE, data=move_data(client)).status_code == 200
    assert (music / ARTIST / Path(OUTLIER).name / "extra.txt").read_text() == "not reviewed"


def test_background_artwork_read_concurrent_with_move_reports_a_stale_album(music, monkeypatch):
    from harmonist.web import main

    client = library(music, FIRST, OUTLIER)
    original = main.album_artwork_mod.view

    def moved(album, *args, **kwargs):
        album.path.rename(music / ARTIST / album.path.name)
        return original(album, *args, **kwargs)

    monkeypatch.setattr(main.album_artwork_mod, "view", moved)
    response = client.get(f"/album/{UUID(int=2)}/artwork")
    assert response.status_code == 409
    assert "folder" in response.text


@pytest.mark.parametrize("watcher_first", [True, False])
def test_scan_finishing_during_move_or_undo_cannot_restore_the_old_path(
    music, monkeypatch, watcher_first
):
    client = library(music, FIRST, OUTLIER)
    runner = client.app.state.scan_runner
    runner.refresh_now()
    monkeypatch.setattr(runner, "is_engaged", lambda: True)
    read = scanner.scan_dirs
    source = music / OUTLIER
    destination = music / ARTIST / source.name

    def apply_with_scan(params, before, after):
        # The watcher has already walked the old paths. It finishes while
        # the completed move is preparing its own snapshot (#1437).
        baseline = runner._baseline()
        earlier = read(music, album_cache=runner._cache)
        published: list[bool] = []

        def finish_watcher():
            runner._publish_scan(earlier, baseline, baseline.inventory, notify=True)
            published.append(True)

        def overtaken(*args, **kwargs):
            scanned = read(*args, **kwargs)
            if watcher_first and not before.exists() and not published:
                assert runner.jobs.writes.writing([before])
                finish_watcher()
            return scanned

        with monkeypatch.context() as m:
            m.setattr(scanner, "scan_dirs", overtaken)
            assert client.post(MOVE, data=params).status_code == 200
        if not watcher_first:
            finish_watcher()
        assert published and after.is_dir()
        assert {a.path for a in runner.albums()} == {music / FIRST, after}
        assert runner.nfo_inventory().album_dirs == {music / FIRST, after}
        assert client.get(f"/album/{UUID(int=2)}").status_code == 200

    apply_with_scan(move_data(client), source, destination)
    undo = page(client.get(ARTIST_PAGE)).select_one(f'.album-history button[hx-post="{MOVE}"]')
    apply_with_scan(action(undo), destination, source)


def test_new_evidence_under_reservation_blocks_the_move(music, monkeypatch):
    client = library(music, FIRST, OUTLIER)
    data = move_data(client)
    runner = client.app.state.scan_runner
    original_scan = runner.scan_for_move
    visited = []

    def after_admission():
        for path in (music / OUTLIER, music / ARTIST / Path(OUTLIER).name):
            assert runner.jobs.writes.writing([path])
        visited.append(True)
        (music / ARTIST / "artist.jpg").unlink()
        return original_scan()

    monkeypatch.setattr(runner, "scan_for_move", after_admission)
    assert client.post(MOVE, data=data).status_code == 409
    assert visited and not runner.jobs.writes.any_writing()
    assert (music / OUTLIER / "01.m4a").exists()


@pytest.mark.parametrize("split", [False, True])
def test_duplicate_or_split_release_keeps_the_finding_without_a_move(music, split):
    from mutagen.mp4 import MP4

    first = OUTLIER + "/Part 1"
    client = library(music, FIRST, first)
    second = make_album(music, OUTLIER + "/Part 2", str(UUID(int=2)), [ARTIST], [ARTIST_ID])
    if split:
        for number, disc in enumerate((music / first, second), start=1):
            audio = MP4(disc / "01.m4a")
            audio["disk"] = [(number, 2)]
            audio.save()
    detail = page(client.get(ARTIST_PAGE))
    assert detail.select_one(DISRUPTIVE_TILE)
    assert not detail.select_one(MOVE_BUTTON)
    reason = "several folders" if split else "unique release ID"
    assert reason in detail.select_one("#navidrome-artwork").text
    assert client.post(MOVE, data={"token": "stale"}).status_code == 409
