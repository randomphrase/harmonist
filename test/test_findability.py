"""The Inbox offers the same explicit Navidrome fixes as the artist page (#1437)."""

import json
import tomllib
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID

import pytest

from harmonist import activity_store, album_moves, artist_folders, config
from test.test_artist_folders import (
    ALICE,
    NAME,
    OLD,
    PAGE,
    RENAME,
    WARNING,
    album,
    library,
    preview,
    soup,
    warning_count,
)
from test.test_artist_image_selection import picture
from test.test_artist_inbox_create import Library, settings_form
from test.test_artist_web import make_album
from test.test_nfo_inventory import write_nfo

__all__ = ["library"]

MOVE = PAGE + "/move-albums"
RENAME_CARD = f"#artist-folder-{ALICE}"
MOVE_CARD = '[data-fix="album-move"]'
BOTH = ["artist-folder", "album-move"]


def save(client, choices):
    data = settings_form(gardener_findability_routing="1", gardener_findability_review=choices)
    return soup(client.post("/settings", data=data))


def inbox(client, count):
    tasks = soup(client.get("/tasks"))
    assert len(tasks.select("#group-FINDABILITY [data-fix]")) == count
    assert f"{count} need attention" in " ".join(tasks.get_text().split())
    assert client.get("/status").json()["counts"]["inbox"] == count
    assert client.get("/").context["nav_counts"]["inbox"] == count
    assert ("Inbox empty" in tasks.text) == (count == 0)
    return tasks


def setup_artist(root, *, outliers=1, artwork=True, name=NAME, folder=OLD):
    home = album(root, folder, name)
    write_nfo(root, folder, ALICE, name)
    if artwork:
        picture(home, "artist.jpg")
    for i in range(outliers):
        make_album(root, f"Label/Other {i}", str(UUID(int=i + 1)), [name], [ALICE])
    return home


def pick(card):
    box = card.select_one("input.update-pick")
    assert box["data-pick"] == box["value"]
    return box["value"]


def apply(client, *picks):
    library = Library(client, client.app.state.cfg)
    response = library.running(lambda b: b.post("/folder-fixes/apply", data={"album": picks}))
    assert response.status_code == 200
    return json.loads(response.headers["HX-Trigger"])["harmonist-status"]


def move_data(panel):
    button = panel.select_one(f'button[hx-post="{MOVE}"]')
    return json.loads(button["hx-vals"])


def test_independent_inbox_options_are_local_and_opt_in(library, monkeypatch):
    client, root = library
    home = setup_artist(root)
    inbox(client, 0)
    for choices in (BOTH, BOTH[:1], BOTH[1:], []):
        page = save(client, choices)
        assert [
            box["value"] for box in page.select('[name="gardener_findability_review"]:checked')
        ] == choices
        assert not page.select('[name="gardener_findability_apply"]')
        tasks = inbox(client, len(choices))
        assert [c["data-fix"] for c in tasks.select("#group-FINDABILITY [data-fix]")] == choices
        cfg = client.app.state.cfg
        assert cfg.gardener.level == "off"
        assert cfg.gardener.findability_review == choices
        saved = tomllib.loads((cfg.paths.config_dir / "harmonist.toml").read_text())
        assert saved["gardener"]["findability_review"] == choices
        # An older settings page cannot silently opt the user out.
        soup(client.post("/settings", data=settings_form()))
        assert client.app.state.cfg.gardener.findability_review == choices
        assert home.is_dir() and (root / "Label/Other 0").is_dir()
    monkeypatch.setenv("HARMONIST_GARDENER_FINDABILITY_REVIEW", "artist-folder, album-move")
    assert (
        config.GardenerConfig.model_validate(
            config._apply_env_overrides({})["gardener"]
        ).findability_review
        == BOTH
    )
    with pytest.raises(ValueError):
        config.GardenerConfig.model_validate({"findability_review": ["apply"]})


def test_rename_refreshes_the_move_and_old_selections_cannot_move_it(library):
    client, root = library
    home = setup_artist(root)
    save(client, BOTH)
    tasks = inbox(client, 2)
    group = tasks.select_one('form[hx-post="/folder-fixes/apply"]')
    assert group.select_one(".update-group__all") and group.select_one(".update-group__apply")
    line = group.select_one(".inbox-fold__line").text
    assert "Navidrome" in line and "artist artwork" in line
    assert "picture" not in group.text.lower()
    assert not group.select('[name=ignore], [hx-get$="/rename-folder"], [hx-post$="/move-albums"]')
    rename, move = group.select_one(RENAME_CARD), group.select_one(MOVE_CARD)
    assert rename.select_one(f'a[href="{PAGE}#navidrome-nfo"]')
    assert move.select_one('a[href$="#navidrome-artwork"]')
    assert OLD in rename.text and NAME in rename.text and "artist.nfo" in rename.text
    assert f"{OLD}/artist.jpg" in move.text and f"{OLD}/Other 0" in move.text
    old = pick(move)
    # Even All shown cannot authorise a destination that wasn't reviewed.
    started = apply(client, old, pick(rename))
    assert "review" in started["details"].lower()
    assert not any(
        e.message.startswith("Folder change skipped") for e in activity_store.artist_history(ALICE)
    )
    assert not home.exists() and (root / "Label/Other 0").is_dir()
    fresh = inbox(client, 1).select_one(MOVE_CARD)
    assert f"{NAME}/artist.jpg" in fresh.text and f"{NAME}/Other 0" in fresh.text
    assert pick(fresh) != old
    apply(client, old, pick(rename))
    assert (root / "Label/Other 0").is_dir()
    apply(client, pick(fresh))
    inbox(client, 0)
    assert (root / NAME / "Other 0/01.m4a").is_file()
    history = soup(client.get(PAGE)).select_one(".album-history")
    assert client.post(MOVE, data=move_data(history)).status_code == 200
    inbox(client, 1)
    undo = soup(client.get(PAGE)).find("button", string="Undo folder rename")
    assert client.post(RENAME, data=preview(client, undo["hx-get"])).status_code == 200
    inbox(client, 2)
    assert home.is_dir() and (root / "Label/Other 0").is_dir()


def test_selecting_one_then_several_moves_only_those_albums_and_each_has_undo(library):
    client, root = library
    home = setup_artist(root, outliers=3)
    save(client, BOTH[1:])
    cards = inbox(client, 3).select(MOVE_CARD)
    assert len({pick(c) for c in cards}) == 3
    for i, card in enumerate(cards):
        assert f"Label/Other {i}" in card.text and f"{OLD}/Other {i}" in card.text
        assert card.select_one('a[href^="/album/"][href$="#navidrome-artwork"]')
    apply(client, pick(cards[1]))
    assert (home / "Other 1").is_dir()
    left = inbox(client, 2).select(MOVE_CARD)
    assert [pick(c) for c in left] == [pick(cards[0]), pick(cards[2])]
    apply(client, pick(left[0]), pick(left[1]), pick(left[0]))
    inbox(client, 0)
    assert all((home / f"Other {i}/01.m4a").is_file() for i in range(3))
    events = activity_store.artist_history(ALICE)
    assert len({e.action_id for e in events if e.message.startswith("album.folder.moved ")}) == 3
    for count in range(1, 4):
        history = soup(client.get(PAGE)).select_one(".album-history")
        assert client.post(MOVE, data=move_data(history)).status_code == 200
        inbox(client, count)


def test_a_stale_row_leaves_its_files_alone_and_other_selections_proceed(library, monkeypatch):
    client, root = library
    home = setup_artist(root, outliers=2)
    save(client, BOTH[1:])
    cards = inbox(client, 2).select(MOVE_CARD)
    runner = client.app.state.scan_runner
    original_scan = runner.scan_for_move
    checked: list[Path] = []

    def after_admission():
        source = root / f"Label/Other {len(checked)}"
        assert runner.jobs.writes.writing([source])
        assert runner.jobs.writes.writing([home / source.name])
        if not checked:
            (source / "booklet.pdf").write_bytes(b"changed")
        checked.append(source)
        return original_scan()

    monkeypatch.setattr(runner, "scan_for_move", after_admission)
    apply(client, *(pick(c) for c in cards))
    assert len(checked) == 2 and not runner.jobs.writes.any_writing()
    assert (root / "Label/Other 0/booklet.pdf").is_file() and (home / "Other 1").is_dir()
    assert pick(inbox(client, 1).select_one(MOVE_CARD)) != pick(cards[0])
    assert any(
        e.message.startswith("Folder change skipped") for e in activity_store.artist_history(ALICE)
    )


def test_disabling_an_option_with_an_open_inbox_removes_authority_to_bulk_apply(library):
    client, root = library
    home = setup_artist(root)
    save(client, BOTH)
    cards = inbox(client, 2).select("[data-fix]")
    save(client, BOTH[1:])
    apply(client, *(pick(c) for c in cards))
    assert (home / "Other 0/01.m4a").is_file()
    assert not (root / NAME).exists()
    inbox(client, 0)


def test_dismissals_on_detail_pages_invalidate_open_reviews(library):
    client, root = library
    home = setup_artist(root)
    save(client, BOTH)
    tasks = inbox(client, 2)
    reviewed = preview(client)
    detail = soup(client.get(PAGE))
    move = move_data(detail)
    for selector, path, remaining in (
        (RENAME_CARD, WARNING, 1),
        (MOVE_CARD, PAGE + "/navidrome-warning", 0),
    ):
        form = detail.select_one(f'form:has([hx-post="{path}"])')
        evidence = form.select_one("[name=evidence]")["value"]
        assert client.post(path, data={"evidence": evidence, "ignore": True}).status_code == 200
        assert not inbox(client, remaining).select_one(selector)
    apply(client, *(pick(c) for c in tasks.select("[data-fix]")))
    assert client.post(RENAME, data=reviewed).status_code == 409
    assert client.post(MOVE, data=move).status_code == 409
    assert home.is_dir() and (root / "Label/Other 0").is_dir()
    assert warning_count(client) == 0
    detail = soup(client.get(PAGE))
    assert len(detail.select('.album-notice [name="ignore"]:checked')) == 2
    evidence = detail.select_one("#navidrome-nfo [name=evidence]")["value"]
    assert client.post(WARNING, data={"evidence": evidence}).status_code == 200
    assert inbox(client, 1).select_one(RENAME_CARD)


@pytest.mark.parametrize(("folder", "name"), [("REM", "R.E.M."), ("HunterGame", "Hunter/Game")])
def test_unsafe_names_and_missing_pictures_stay_on_the_artist_page(library, folder, name):
    client, root = library
    setup_artist(root, name=name, folder=folder, artwork=False)
    save(client, BOTH)
    inbox(client, 0)
    assert warning_count(client) == 1
    assert "safe folder name" in soup(client.get(PAGE)).select_one("#navidrome-nfo").text
    assert len(soup(client.get("/artists?artwork=missing")).select(".artist-card")) == 1


def test_blocked_plans_are_excluded_independently(library):
    client, root = library
    home = setup_artist(root)
    save(client, BOTH)
    (root / NAME).mkdir()
    assert inbox(client, 1).select_one(MOVE_CARD)
    (home / "Other 0").mkdir()
    inbox(client, 0)
    assert "already exists" in soup(client.get(PAGE)).select_one("#navidrome-artwork").text


def test_an_unreadable_preference_only_blocks_its_own_kind(library, monkeypatch):
    client, root = library
    setup_artist(root)
    save(client, BOTH)

    async def unavailable():
        raise activity_store.StoreUnavailableError("unavailable")

    monkeypatch.setattr(client.app.state.scan_runner.jobs.store, "folder_ignores", unavailable)
    tasks = inbox(client, 1)
    assert tasks.select_one(MOVE_CARD)
    assert "Couldn’t check" in tasks.select_one('[role="alert"]').text
    artist = soup(client.get(PAGE))
    assert not artist.select_one(f'[hx-get="{RENAME}"]')
    assert move_data(artist) and pick(tasks.select_one(MOVE_CARD))


def test_lone_album_links_to_the_artist_explanation(library):
    client, root = library
    setup_artist(root, outliers=0, folder=NAME)
    (root / NAME / "Celia").rename(root / "Celia")
    save(client, BOTH)
    card = inbox(client, 1).select_one(MOVE_CARD)
    assert card.select_one(f'a[href="{PAGE}#navidrome-artwork"]')
    assert not card.select_one('a[href^="/album/"]')["href"].endswith("#navidrome-artwork")
    apply(client, pick(card))
    assert (root / NAME / "Celia/01.m4a").is_file()
    inbox(client, 0)


def test_an_old_card_cannot_open_a_different_rename(library):
    client, root = library
    setup_artist(root, outliers=0)
    save(client, BOTH)
    old = pick(inbox(client, 1).select_one(RENAME_CARD))
    make_album(root, f"{OLD}/New", str(UUID(int=2)), [NAME], [ALICE])
    apply(client, old)
    assert (root / OLD).exists()
    assert pick(inbox(client, 1).select_one(RENAME_CARD)) != old


def test_polling_the_same_snapshot_does_not_recheck_folders(library, monkeypatch):
    client, root = library
    setup_artist(root)
    save(client, BOTH)
    runner = client.app.state.scan_runner
    runner.refresh_now()
    monkeypatch.setattr(runner, "is_engaged", lambda: True)
    rename, move = Mock(wraps=artist_folders.plan), Mock(wraps=album_moves.plan)
    monkeypatch.setattr(artist_folders, "plan", rename)
    monkeypatch.setattr(album_moves, "plan", move)
    inbox(client, 2)
    inbox(client, 2)
    assert rename.call_count == move.call_count == 1
    (root / OLD / "Other 0").mkdir()
    runner.refresh_now()
    assert inbox(client, 1).select_one(RENAME_CARD)


def test_refused_move_refreshes_untracked_folder_contents(library, monkeypatch):
    client, root = library
    setup_artist(root)
    save(client, BOTH)
    runner = client.app.state.scan_runner
    runner.refresh_now()
    monkeypatch.setattr(runner, "is_engaged", lambda: True)
    old = move_data(soup(client.get(PAGE)))
    before = pick(inbox(client, 2).select_one(MOVE_CARD))
    # A booklet changes the move but doesn't change the album or artist scan.
    extra = root / "Label/Other 0/booklet.pdf"
    extra.write_bytes(b"added during review")
    assert client.post(MOVE, data=old).status_code == 409
    assert extra.is_file()
    assert pick(inbox(client, 2).select_one(MOVE_CARD)) != before


def test_retry_after_an_unreadable_folder_without_a_new_scan(library, monkeypatch):
    client, root = library
    setup_artist(root)
    save(client, BOTH)
    runner = client.app.state.scan_runner
    runner.refresh_now()
    monkeypatch.setattr(runner, "is_engaged", lambda: True)
    with monkeypatch.context() as m:
        m.setattr(artist_folders, "plan", Mock(side_effect=PermissionError()))
        tasks = inbox(client, 1)
        assert tasks.select_one(MOVE_CARD)
        assert "Couldn’t check" in tasks.select_one('[role="alert"]').text
    assert inbox(client, 2).select_one(RENAME_CARD)
