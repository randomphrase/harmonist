"""An artist folder is renamed only on confirmation of that exact move (#1420)."""

from dataclasses import replace

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from harmonist import activity_store, id_registry, sidecar
from harmonist.activity_store import Level, Source
from harmonist.config import Config, PathsConfig
from harmonist.web.main import create_app
from test.test_artist_web import ALICE, BOB, RELEASE, SOLO, make_album

NAME = "Angélique Kidjo"
OLD = "Angelique Kidjo"
PAGE = f"/artist/{ALICE}"
RENAME = PAGE + "/rename-folder"
WARNING = PAGE + "/folder-warning"
LABEL = "Folder name mismatch"


@pytest.fixture
def library(tmp_path):
    root = tmp_path / "music"
    root.mkdir()
    cfg = Config(paths=PathsConfig(music_dir=root, config_dir=tmp_path / "config"))
    cfg.paths.config_dir.mkdir()
    return TestClient(create_app(cfg), headers={"HX-Request": "true"}), root


def album(root, folder=OLD, name=NAME):
    return make_album(root, f"{folder}/Celia", RELEASE, [name], [ALICE]).parent


def soup(response):
    assert response.status_code == 200, response.text
    return BeautifulSoup(response.text, "html.parser")


def preview(client, url=RENAME):
    dialog = soup(client.get(url)).select_one("dialog")
    assert dialog and dialog.select_one("form"), dialog
    return {i["name"]: i["value"] for i in dialog.select("input[type=hidden]")}


def warning_count(client, view="list"):
    response = client.get(f"/artists?nfo=mismatch&view={view}")
    markup = soup(response)
    facet = next(f for f in response.context["artists_view"]["facets"] if f["key"] == "nfo")
    count = next(c["count"] for c in facet["choices"] if c["label"] == LABEL)
    assert len(markup.select(".artist-card")) == count
    assert [b.text for b in markup.select(".artist-card .album-warning__badge")] == [LABEL] * count
    return count


@pytest.mark.parametrize("nfo", [False, True])
def test_mismatch_uses_the_credit_and_dismissal_is_for_one_spelling(library, nfo):
    client, root = library
    folder = album(root)
    if nfo:
        (folder / "artist.nfo").write_text(
            f"<artist><name>Kidjo</name><musicbrainzartistid>{ALICE}</musicbrainzartistid></artist>"
        )
    else:
        assert client.post(PAGE + "/leave-nfo", data={"leave": True}).status_code == 200
    for view in ("cards", "list"):
        assert warning_count(client, view) == 1
    page = soup(client.get(PAGE))
    assert page.select_one("h1").get_text(strip=True) == ("Kidjo" if nfo else NAME)
    assert page.select_one("#artist-identity .album-warning__badge").text == LABEL
    finding = page.select_one("#navidrome-nfo")
    assert OLD in finding.text and f"{NAME}/artist.nfo" in finding.text
    assert finding.select_one(f'[hx-get="{RENAME}"]')
    evidence = finding.select_one('[name="evidence"]')["value"]
    for hide in (True, False, True):
        assert client.post(WARNING, data={"evidence": evidence, "ignore": hide}).status_code == 200
        assert (ALICE in activity_store.left_without_nfo()) == (not nfo)
        assert warning_count(client) == int(not hide)
        page = soup(client.get(PAGE))
        assert page.select_one("#navidrome-nfo input[type=checkbox]").has_attr("checked") == hide
        assert (page.select_one("#artist-identity .album-warning__badge") is None) == hide
        assert (page.select_one(f'[hx-get="{RENAME}"]') is None) == hide
    folder.rename(root / "Angelique_Kidjo")
    assert warning_count(client) == 1
    assert client.post(WARNING, data={"evidence": evidence, "ignore": True}).status_code == 409


def test_a_changed_credit_invalidates_the_dismissal_and_confirmation(library):
    from mutagen.mp4 import MP4

    from harmonist.formats.m4a import ATOM_ALBUM_ARTISTS

    client, root = library
    folder = album(root)
    data = preview(client)
    evidence = soup(client.get(PAGE)).select_one("#navidrome-nfo [name=evidence]")["value"]
    for _ in range(2):
        assert client.post(WARNING, data={"evidence": evidence, "ignore": True}).status_code == 200
        assert warning_count(client) == 0
    tags = MP4(folder / "Celia" / "01.m4a")
    tags[ATOM_ALBUM_ARTISTS] = ["Angélique-Kidjo".encode()]
    tags.save()
    assert warning_count(client) == 1
    assert client.post(RENAME, data=data).status_code == 409
    assert folder.is_dir()


@pytest.mark.parametrize(
    "reason", ["case", "different", "mixed", "multiple", "names", "disc", "album"]
)
def test_no_guessing_from_a_similar_name(library, reason):
    client, root = library
    if reason == "album":
        make_album(root, OLD, RELEASE, [NAME], [ALICE])
    elif reason == "disc":
        make_album(root, f"{OLD}/CD 1", RELEASE, [NAME], [ALICE])
    else:
        folder = album(root, {"case": NAME.upper(), "different": "Kidjo"}.get(reason, OLD))
        if reason == "mixed":
            make_album(folder, "Inbox", SOLO, ["Bob"], [BOB], confirmed=False)
        if reason == "multiple":
            make_album(root, f"Elsewhere/{NAME}/Album", SOLO, [NAME], [ALICE])
        if reason == "names":
            make_album(root, "Other", SOLO, [OLD], [ALICE])
    assert warning_count(client) == 0
    assert not soup(client.get(PAGE)).select_one("#navidrome-nfo")


def test_an_unreadable_album_below_the_artist_disqualifies_the_folder(library, monkeypatch):
    from pathlib import Path

    client, root = library
    folder = album(root)
    data = preview(client)
    other = make_album(folder, "Inbox", SOLO, ["Bob"], [BOB], confirmed=False)
    stat = Path.stat

    def denied(path, *args, **kwargs):
        if path == other / "01.m4a":
            raise PermissionError("cannot read the track")
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", denied)
    assert not soup(client.get(PAGE)).select_one("#navidrome-nfo button")
    assert client.post(RENAME, data=data).status_code == 409
    assert folder.is_dir()


@pytest.mark.parametrize(
    "folder,name",
    [
        ("AR", "*AR"),
        ("R.E.M_", "R.E.M."),
        ("Hunter_Game", "Hunter/Game"),
        ("C-O-N", "CON"),
        ("a_b", "a:b"),
        ("L-PT1", "LPT1"),
    ],
)
def test_unsafe_spelling_is_explained_without_a_rename(library, folder, name):
    client, root = library
    album(root, folder, name)
    detail = soup(client.get(PAGE))
    assert not detail.select("#navidrome-artwork")
    finding = detail.select_one("#navidrome-nfo")
    assert "safe" in finding.text
    assert not finding.select_one("button")
    assert warning_count(client) == 1


@pytest.mark.parametrize("problem", ["unidentified", "other", "empty", "case"])
def test_known_folder_but_unsafe_to_rename(library, problem):
    client, root = library
    folder = album(root)
    if problem in {"unidentified", "other"}:
        (folder / "artist.nfo").write_text(
            ""
            if problem == "unidentified"
            else f"<artist><musicbrainzartistid>{BOB}</musicbrainzartistid></artist>"
        )
    else:
        (root / (NAME if problem == "empty" else NAME.upper())).mkdir()
    finding = soup(client.get(PAGE)).select_one("#navidrome-nfo")
    assert ("NFO" if problem in {"unidentified", "other"} else "already") in finding.text
    assert not finding.select_one("button")
    assert folder.is_dir()


@pytest.mark.parametrize(
    "folder,name,before,after",
    [("Bjo\u0308rk", "Björk", "U+0308", "U+00F6"), ("SCSI-9", "SCSI‐9", "U+002D", "U+2010")],
)
def test_spelling_the_filesystem_actually_keeps(library, folder, name, before, after):
    client, root = library
    album(root, folder, name)
    for markup in (soup(client.get(PAGE)), soup(client.get(RENAME))):
        assert before in markup.text and after in markup.text
    assert client.post(RENAME, data=preview(client)).status_code == 200
    assert [p.name for p in root.iterdir()] == [name]
    assert warning_count(client) == 0


def with_inbox(root):
    folder = album(root)
    path = make_album(folder, "Inbox", SOLO, [NAME], [ALICE], confirmed=False)
    return path, id_registry.get_or_mint(path)


def test_confirm_and_undo_preserve_files_links_and_history(library):
    client, root = library
    path, old_id = with_inbox(root)
    audio = (path / "01.m4a").read_bytes()
    disk = path.parent / "Celia"
    info = sidecar.read(disk)
    assert info is not None
    sidecar.write(disk, replace(info, bandcamp_downloaded=True))
    activity_store.append(
        message="Found", album_id=old_id, source=Source.ACTIVITY, level=Level.INFO
    )
    modal = soup(client.get(RENAME)).select_one("dialog")
    for what in (OLD, NAME, "2 albums", "2 tracks", "Playlists", "Bandcamp"):
        assert what in modal.get_text()
    data = preview(client)
    assert path.exists()
    assert client.post(RENAME, data=data).status_code == 200
    moved = root / NAME / "Inbox"
    assert (moved / "01.m4a").read_bytes() == audio and not path.exists()
    assert warning_count(client) == 0
    assert soup(client.get(PAGE)).select_one("#artist-create-nfo[hx-post]")
    new_id = id_registry.get_or_mint(moved)
    assert activity_store.resolve_alias(old_id) == new_id
    assert client.get(f"/album/{old_id}").status_code == 200
    assert any(e.message == "Found" for e in activity_store.album_history(new_id))
    assert client.post(RENAME, data=data).status_code == 409
    undo = soup(client.get(PAGE)).find("button", string="Undo folder rename")
    assert "album-history__audit" not in undo.find_parent("li")["class"]
    params = preview(client, undo["hx-get"])
    path.parent.mkdir()
    assert not soup(client.get(PAGE)).find("button", string="Undo folder rename")
    assert client.post(RENAME, data=params).status_code == 409
    assert moved.exists()
    path.parent.rmdir()
    assert client.post(RENAME, data=params).status_code == 200
    assert (path / "01.m4a").read_bytes() == audio
    assert warning_count(client) == 1
    assert activity_store.resolve_alias(new_id) == old_id
    assert activity_store.resolve_alias(old_id) is None
    assert client.post(RENAME, data=params).status_code == 409
    events = activity_store.artist_history(ALICE)
    intents = [e for e in events if e.message.startswith("artist.folder.rename ")]
    assert len(intents) == 2
    for intent in intents:
        assert intent.action_id and OLD in intent.message and NAME in intent.message
        assert any(e.action_id == intent.action_id and e.source == Source.ACTIVITY for e in events)


@pytest.mark.parametrize(
    "race", ["destination", "mixed", "busy", "replacement", "changed", "wrong token"]
)
def test_stale_or_busy_does_not_touch_files_or_aliases(library, race):
    client, root = library
    path, old_id = with_inbox(root)
    data = preview(client)
    reservation = None
    if race == "destination":
        (root / NAME).mkdir()
    elif race == "mixed":
        make_album(path.parent, "Other", BOB, ["Bob"], [BOB])
    elif race == "busy":
        reservation = client.app.state.scan_runner.jobs.writes.reserve([path])
    elif race == "replacement":
        path.parent.rename(root / "Elsewhere")
        with_inbox(root)
    elif race == "changed":
        make_album(path.parent, "Extra", BOB, [NAME], [ALICE])
    else:
        data["token"] = "bad"
    try:
        assert client.post(RENAME, data=data).status_code == 409
    finally:
        if reservation:
            reservation.release()
    assert path.is_dir() and not (root / NAME / "Celia").exists()
    assert activity_store.resolve_alias(old_id) is None
    assert not soup(client.get(PAGE)).find("button", string="Undo folder rename")


def test_even_a_destination_created_at_the_last_instant_is_preserved(library, monkeypatch):
    from harmonist import folder_ops

    client, root = library
    path, old_id = with_inbox(root)
    data = preview(client)
    exclusive = folder_ops.rename
    created = []

    def race(parent, src, other, dst):
        (root / NAME).mkdir()
        created.append((root / NAME).stat().st_ino)
        exclusive(parent, src, other, dst)

    monkeypatch.setattr(folder_ops, "rename", race)
    assert client.post(RENAME, data=data).status_code == 409
    assert path.exists()
    assert created == [(root / NAME).stat().st_ino]
    assert activity_store.resolve_alias(old_id) is None
    history = activity_store.artist_history(ALICE)
    intent = next(e for e in history if e.message.startswith("artist.folder.rename "))
    assert any(
        e.action_id == intent.action_id and e.message.startswith("Folder not renamed")
        for e in history
    )
    assert not soup(client.get(PAGE)).find("button", string="Undo folder rename")


@pytest.mark.parametrize(("mismatch", "outlier"), [(True, False), (False, True), (True, True)])
def test_folder_and_artwork_warnings_are_independent(library, mismatch, outlier):
    from test.test_artist_image_selection import picture
    from test.test_nfo_inventory import write_nfo

    client, root = library
    folder = album(root, OLD if mismatch else NAME)
    write_nfo(root, folder.name, ALICE, NAME)
    picture(folder, "artist.jpg")
    if outlier:
        make_album(root, "Label/Other", SOLO, [NAME], [ALICE])

    def check(nfo, artwork):
        detail = soup(client.get(PAGE))
        badges = [b.text for b in detail.select("#artist-identity .album-warning__badge")]
        assert (LABEL in badges) == nfo
        assert ("Inaccessible artwork" in badges) == artwork
        for query, expected in (("nfo=mismatch", nfo), ("artwork=inaccessible", artwork)):
            assert len(soup(client.get(f"/artists?{query}")).select(".artist-card")) == int(
                expected
            )
        return detail

    detail = check(mismatch, outlier)
    if mismatch and outlier:

        def toggle(panel, ignore):
            form = detail.select_one(f"#navidrome-{panel} form")
            response = client.post(
                form.select_one("[hx-post]")["hx-post"],
                data={"evidence": form.select_one("[name=evidence]")["value"], "ignore": ignore},
            )
            assert response.status_code == 200

        toggle("nfo", True)
        check(False, True)
        toggle("artwork", True)
        check(False, False)
        toggle("nfo", False)
        check(True, False)
        toggle("artwork", False)
        check(True, True)


def test_earlier_nfo_write_follows_the_rename(library):
    from harmonist import nfo_history
    from test.test_nfo_inventory import write_nfo

    client, root = library
    album(root)
    path = write_nfo(root, OLD, ALICE, "Original name")
    with activity_store.action():
        assert nfo_history.write(
            path, root=root, expected=path.read_bytes(), wanted={"name": "Changed name"}
        )
    assert client.post(RENAME, data=preview(client)).status_code == 200
    moved = root / NAME / "artist.nfo"
    assert "Changed name" in moved.read_text()
    [write] = client.get(PAGE).context["history_writes"].values()
    assert write.undoable
    assert client.post(PAGE + "/undo", data={"event_id": write.event_id}).status_code == 200
    assert "Original name" in moved.read_text()
    assert not path.exists()


def test_recheck_under_the_claim_catches_an_album_added_after_admission(library, monkeypatch):
    client, root = library
    folder = album(root)
    runner = client.app.state.scan_runner
    scan = runner.scan_for_move

    def changed():
        assert runner.jobs.writes.writing([folder / "Celia"])
        assert runner.jobs.writes.writing([root / NAME / "Celia"])
        make_album(folder, "Other", SOLO, ["Bob"], [BOB])
        return scan()

    monkeypatch.setattr(runner, "scan_for_move", changed)
    assert client.post(RENAME, data=preview(client)).status_code == 409
    assert (folder / "Other").is_dir()
    assert not (root / NAME).exists()
    assert not runner.jobs.writes.any_writing()


def test_replacing_the_renamed_directory_blocks_undo(library):
    client, root = library
    album(root)
    assert client.post(RENAME, data=preview(client)).status_code == 200
    undo = soup(client.get(PAGE)).find("button", string="Undo folder rename")
    data = preview(client, undo["hx-get"])
    folder = root / NAME
    folder.rename(root / "First")
    folder.mkdir()
    (root / "First" / "Celia").rename(folder / "Celia")
    assert not soup(client.get(PAGE)).find("button", string="Undo folder rename")
    assert client.post(RENAME, data=data).status_code == 409
    assert folder.is_dir() and not (root / OLD).exists()


def test_complete_scan_and_all_discs_are_required(library):
    client, root = library
    make_album(root, f"{OLD}/Celia/CD1", RELEASE, [NAME], [ALICE])
    assert warning_count(client) == 1
    data = preview(client)
    (root / "artist.nfo").write_text("<broken")
    page = soup(client.get(PAGE))
    assert "NFO scan incomplete" in page.get_text()
    assert not page.select_one("#navidrome-nfo")
    assert client.post(RENAME, data=data).status_code == 409
    assert (root / OLD).exists()
