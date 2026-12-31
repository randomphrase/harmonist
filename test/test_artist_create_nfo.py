"""Creating an artist's NFO from their page, in the folder named after them,
with History and an Undo that removes it (#1181)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import unicodedata
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from bs4 import BeautifulSoup

from harmonist import (
    activity_store,
    artist_fill,
    artist_nfo,
    artists,
    fanart_tv,
    mb_lookup,
    nfo_history,
    nfo_writer,
    scanner,
    wikimedia,
)
from harmonist.activity_store import Level, Source
from harmonist.models import AlbumState
from test.test_artist_web import artist_client, make_album

__all__ = ["artist_client"]

CAROL = "77777777-7777-4777-8777-777777777777"
DAVE = "88888888-8888-4888-8888-888888888888"
JPEG = b"\xff\xd8\xff\xe0" + b"jpeg" * 8
LIBRARY = {AlbumState.COMPLETE, AlbumState.INCOMPLETE}


def release(number):
    return f"66666666-6666-4666-8666-{number:012d}"


def places(root):
    """Each artist's place by key, from a scan of `root`."""
    albums = [a for a in scanner.scan(root) if a.state in LIBRARY]
    inventory = artist_nfo.scan(root)
    return artists.nfo_places(artists.build_index(albums, inventory), inventory, root)


def album(root, directory, number=1, names=("Low",), ids=(CAROL,), **kwargs):
    return make_album(root, directory, release(number), list(names), list(ids), **kwargs)


@pytest.mark.parametrize(
    ("directories", "folder"),
    [
        (["Low/Things We Lost"], "Low"),
        # A self-titled album's folder has the artist's name too.
        (["Low/Low"], "Low"),
        (["Kranky/Low/Things We Lost"], "Kranky/Low"),
        (["Low/2001/Things We Lost", "Low/Secret Name"], "Low"),
        # Albums elsewhere don't matter, while one is in the folder.
        (["Low/Things We Lost", "Various/Split"], "Low"),
        # The album's discs are in folders of their own.
        (["Low/Low/CD1"], "Low"),
        # Case doesn't count, except to choose between two.
        (["LOW/Things We Lost"], "LOW"),
        (["CDs/low/Things We Lost", "Downloads/Low/Secret Name"], "Downloads/Low"),
    ],
)
def test_the_place_is_the_folder_with_the_artists_name(tmp_path, directories, folder):
    for number, directory in enumerate(directories):
        album(tmp_path, directory, number)
    assert places(tmp_path)[CAROL].folder == tmp_path / folder


@pytest.mark.parametrize(
    ("directories", "why"),
    [
        (["Things We Lost"], "None of this artist's albums is in a folder named “Low”"),
        # The only folder of that name is the album's own.
        (["Low"], "The folder “Low” is an album's, not the artist's"),
        (["Low/CD1", "Low/CD2"], "The folder “Low” is an album's, not the artist's"),
        (["LOW"], "The folder “LOW” is an album's, not the artist's"),
        (
            ["CDs/Low/Things We Lost", "Downloads/Low/Secret Name"],
            "This artist's albums are in 2 folders named “Low”",
        ),
        (
            ["CDs/low/Things We Lost", "Downloads/LOW/Secret Name"],
            "This artist's albums are in 2 folders named “Low”",
        ),
    ],
)
def test_no_place_says_why(tmp_path, directories, why):
    for number, directory in enumerate(directories):
        album(tmp_path, directory, number)
    assert places(tmp_path)[CAROL] == artists.NfoPlace(why_not=why)


def test_a_folder_of_the_artists_name_without_their_albums_is_not_theirs(tmp_path):
    album(tmp_path, "Elsewhere/Things We Lost")
    album(tmp_path, "Low/Somebody else's", 2, ["Dave"], [DAVE])
    assert places(tmp_path)[CAROL].folder is None


@pytest.mark.parametrize("spelled", ["Sigur Rós", "SIGUR RÓS"])
def test_an_accent_stored_as_two_characters_is_the_same_name(tmp_path, spelled):
    """macOS and SMB can give a folder's name decomposed."""
    folder = unicodedata.normalize("NFD", spelled)
    album(tmp_path, f"{folder}/Takk", names=["Sigur Rós"])
    place = places(tmp_path)[CAROL]
    assert place.folder is not None
    assert unicodedata.normalize("NFC", place.folder.name) == spelled


def test_another_spelling_is_not_the_same_name(tmp_path):
    """Ignoring case isn't ignoring spelling: Navidrome's plugin wouldn't find
    a file there either."""
    album(tmp_path, "Strassenjungs/Dauerlutscher", names=["Straßenjungs"])
    assert places(tmp_path)[CAROL].why_not == (
        "None of this artist's albums is in a folder named “Straßenjungs”"
    )


def test_a_name_that_cannot_be_a_folders_says_so(tmp_path):
    album(tmp_path, "AC_DC/Powerage", names=["AC/DC"])
    assert places(tmp_path)[CAROL].why_not == "“AC/DC” can't be a folder's name"


@pytest.mark.parametrize("other", ["Air", "AIR"])
def test_two_artists_of_one_name_in_one_folder_have_no_place(tmp_path, other):
    album(tmp_path, "Air/Moon Safari", 1, ["Air"], [CAROL])
    album(tmp_path, "Air/Air Song", 2, [other], [DAVE])
    found = places(tmp_path)
    assert found[CAROL] == found[DAVE]
    assert found[CAROL].why_not == "The folder “Air” has albums by another artist of that name"


def test_two_artists_of_one_name_in_folders_of_their_own_each_have_a_place(tmp_path):
    album(tmp_path, "French/Air/Moon Safari", 1, ["Air"], [CAROL])
    album(tmp_path, "Jazz/Air/Air Song", 2, ["Air"], [DAVE])
    found = places(tmp_path)
    assert found[CAROL].folder == tmp_path / "French/Air"
    assert found[DAVE].folder == tmp_path / "Jazz/Air"


@pytest.mark.parametrize("folder", ["Low", "LOW"])
@pytest.mark.parametrize("name", ["artist.nfo", "Artist.NFO"])
def test_a_folder_with_an_nfo_is_taken(tmp_path, folder, name):
    """An empty one waits to be identified, which is how this artist gets it."""
    album(tmp_path, f"{folder}/Things We Lost")
    (tmp_path / folder / name).write_bytes(b"")
    assert places(tmp_path)[CAROL].why_not == (
        f"The folder “{folder}” has an NFO that isn't identified as this artist"
    )


def test_an_nfo_that_cannot_be_read_could_be_the_artists(tmp_path):
    album(tmp_path, "Low/Things We Lost")
    (tmp_path / "artist.nfo").write_text("<artist>")
    assert places(tmp_path)[CAROL] == artists.NfoPlace(
        why_not="An NFO or folder couldn't be read, and may be this artist's"
    )


def test_an_artist_with_an_nfo_needs_no_place(tmp_path):
    album(tmp_path, "Low/Things We Lost")
    (tmp_path / "artist.nfo").write_text(
        f"<artist><musicbrainzartistid>{CAROL}</musicbrainzartistid></artist>"
    )
    assert CAROL not in places(tmp_path)


# The file itself.


def test_create_writes_the_whole_file_and_leaves_nothing_else(tmp_path):
    path = tmp_path / "artist.nfo"
    data = nfo_writer.create(path, {"name": "Low", "gender": None})
    assert path.read_bytes() == data
    assert nfo_writer.values(data, {"name": None, "gender": None}) == {
        "name": "Low",
        "gender": None,
    }
    assert [p.name for p in tmp_path.iterdir()] == ["artist.nfo"]


@pytest.mark.parametrize("name", ["artist.nfo", "Artist.NFO"])
def test_create_never_replaces_a_file(tmp_path, name):
    (tmp_path / name).write_bytes(b"theirs")
    with pytest.raises(nfo_writer.NfoExistsError):
        nfo_writer.create(tmp_path / "artist.nfo", {"name": "Low"})
    assert [(p.name, p.read_bytes()) for p in tmp_path.iterdir()] == [(name, b"theirs")]


def test_a_failed_create_leaves_no_file(tmp_path, monkeypatch):
    monkeypatch.setattr(nfo_writer.os, "replace", Mock(side_effect=OSError(28, "No space left")))
    with pytest.raises(nfo_writer.NfoWriteError, match="No space left"):
        nfo_writer.create(tmp_path / "artist.nfo", {"name": "Low"})
    assert list(tmp_path.iterdir()) == []


def test_a_failed_create_leaves_what_another_program_put_there(tmp_path, monkeypatch):
    path = tmp_path / "artist.nfo"

    def overtaken(_source, _target):
        path.write_bytes(b"theirs")
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(nfo_writer.os, "replace", overtaken)
    with pytest.raises(nfo_writer.NfoWriteError):
        nfo_writer.create(path, {"name": "Low"})
    assert path.read_bytes() == b"theirs"


# The page.


@pytest.fixture
def carol(artist_client, monkeypatch):
    """Carol, with an album in a folder of her name and no NFO, linked on
    MusicBrainz to a Wikipedia article, and with a picture on fanart.tv."""
    client, cfg, _network = artist_client
    music = cfg.paths.music_dir
    album(music, "Carol/First", 1, ["Carol"], [CAROL])
    answer = {
        "id": CAROL,
        "name": "Carol",
        "sort-name": "Carol, The",
        "type": "Group",
        "life-span": {"begin": "1999"},
        "url-relation-list": [
            {
                "type": "wikidata",
                "target": "https://www.wikidata.org/wiki/Q123",
                "direction": "forward",
            }
        ],
    }
    lookup = Mock(side_effect=lambda mbid: dict(answer))
    monkeypatch.setattr(mb_lookup, "fetch_artist", lookup)
    monkeypatch.setattr(
        wikimedia,
        "biography",
        AsyncMock(
            return_value=wikimedia.Biography(
                text="Carol are a band.",
                language="en",
                url="https://en.wikipedia.org/wiki/Carol_(band)",
                revision="42",
            )
        ),
    )
    monkeypatch.setattr(fanart_tv, "PROJECT_KEY", "project")
    monkeypatch.setattr(
        fanart_tv,
        "artist_thumb",
        AsyncMock(
            return_value=fanart_tv.Thumb(
                url="https://assets.fanart.tv/fanart/carol.jpg",
                page=f"https://fanart.tv/artist/{CAROL}/",
                copyright="",
            )
        ),
    )
    monkeypatch.setattr(artist_fill, "download_picture", AsyncMock(return_value=JPEG))
    return client, music / "Carol", lookup


def page_of(client, key=CAROL):
    return BeautifulSoup(client.get(f"/artist/{key}").text, "html.parser")


def create(client, key=CAROL):
    return client.post(f"/artist/{key}/create-nfo")


def flash(response):
    return json.loads(response.headers["HX-Trigger"])["harmonist-status"]


def creation(client, key=CAROL):
    page = client.get(f"/artist/{key}")
    writes = page.context["history_writes"]
    entry = next(e for e in page.context["history"] if e.message.startswith("Created NFO"))
    return writes[entry.id]


def undo(client, event_id, key=CAROL):
    return client.post(f"/artist/{key}/undo", data={"event_id": event_id})


def test_the_page_offers_create_and_says_where(carol):
    client, _folder, lookup = carol
    button = page_of(client).select_one("#artist-create-nfo")
    assert button is not None
    assert not button.has_attr("disabled")
    assert button["hx-post"] == f"/artist/{CAROL}/create-nfo"
    assert button["title"] == "Create Carol/artist.nfo from MusicBrainz"
    lookup.assert_not_called()


def test_an_artist_without_a_place_has_the_button_disabled_with_the_reason(carol):
    client, folder, _lookup = carol
    folder.rename(folder.with_name("Carole"))
    button = page_of(client).select_one("#artist-create-nfo")
    assert button is not None
    assert button.has_attr("disabled") and not button.has_attr("hx-post")
    assert button["title"] == "None of this artist's albums is in a folder named “Carol”"


def test_create_writes_what_identify_would_and_records_it(carol):
    client, folder, lookup = carol
    response = create(client)
    lookup.assert_called_once_with(CAROL)
    assert flash(response) == {
        "verb": "Created NFO",
        "details": "Carol/artist.nfo; added artist.jpg",
        "level": Level.INFO,
        "album": "Carol",
    }
    assert response.headers["HX-Redirect"] == f"/artist/{CAROL}"
    profile = artist_nfo.read(folder / "artist.nfo")
    assert (profile.mbid, profile.name, profile.sort_name) == (CAROL, "Carol", "Carol, The")
    assert artist_nfo.with_biography(profile, folder).biography == "Carol are a band."
    assert ("Formed", "1999") in profile.facts
    assert (folder / "artist.jpg").read_bytes() == JPEG
    assert profile.image_ref == "https://assets.fanart.tv/fanart/carol.jpg"

    write = creation(client)
    assert write.undoable and write.created
    assert all(c.before is None for c in write.changes)
    events = activity_store.artist_history(CAROL)
    audit = [e for e in events if e.source is Source.AUDIT and e.message.startswith("nfo.write")]
    assert len(audit) == 1 and "created=True" in audit[0].message
    outcome = next(e for e in events if e.message.startswith("Created NFO"))
    assert outcome.action_id == audit[0].action_id
    page = page_of(client)
    assert page.select_one("#artist-create-nfo") is None
    assert page.select_one("#artist-biography") is not None


def test_undo_removes_the_file_and_its_picture_and_offers_create_again(carol):
    client, folder, _lookup = carol
    create(client)
    response = undo(client, creation(client).event_id)
    assert flash(response)["verb"] == "Removed NFO"
    assert flash(response)["details"] == "Carol/artist.nfo; removed artist.jpg"
    assert [p.name for p in folder.iterdir()] == ["First"]
    page = page_of(client)
    button = page.select_one("#artist-create-nfo")
    assert button is not None and not button.has_attr("disabled")
    assert "Removed NFO" in page.get_text()
    # What was created is gone, so there's nothing left for either to undo.
    assert not any(
        w.undoable for w in client.get(f"/artist/{CAROL}").context["history_writes"].values()
    )
    create(client)
    assert (folder / "artist.nfo").exists()


def test_undo_removes_the_created_file_from_a_renamed_folder(carol):
    """#1425: what was created is still known by its artist's MusicBrainz ID."""
    client, folder, _lookup = carol
    create(client)
    write = creation(client)
    folder = folder.rename(folder.with_name("Carol, The"))
    assert creation(client).undoable
    response = undo(client, write.event_id)
    assert flash(response)["details"] == "Carol, The/artist.nfo; removed artist.jpg"
    assert [p.name for p in folder.iterdir()] == ["First"]


def test_undo_of_a_removed_file_leaves_the_artists_other_nfo_alone(carol):
    """Neither entry is about it: one made a file that has gone, and the other
    took that file away."""
    client, folder, _lookup = carol
    create(client)
    written = (folder / "artist.nfo").read_text()
    undo(client, creation(client).event_id)
    other = folder.with_name("Carol, The") / "artist.nfo"
    other.parent.mkdir()
    other.write_text(written.replace("<name>Carol</name>", "<name>Mine</name>"))
    (other.parent / "artist.jpg").write_bytes(JPEG)
    before = other.read_bytes()
    writes = client.get(f"/artist/{CAROL}").context["history_writes"].values()
    assert len(writes) == 2
    assert not any(write.undoable for write in writes)
    for write in writes:
        assert flash(undo(client, write.event_id))["verb"] == "Couldn't undo"
    assert other.read_bytes() == before
    assert (other.parent / "artist.jpg").read_bytes() == JPEG


def test_undo_leaves_a_file_changed_since(carol):
    """Any change: a media server adding a field of its own is enough, though
    every field Harmonist wrote still holds what it wrote."""
    client, folder, _lookup = carol
    create(client)
    write = creation(client)
    path = folder / "artist.nfo"
    edited = path.read_text().replace("</artist>", "<mood>Wistful</mood></artist>")
    path.write_text(edited)
    assert not creation(client).undoable
    response = undo(client, write.event_id)
    assert flash(response)["verb"] == "Couldn't undo"
    assert "has changed since it was created" in flash(response)["details"]
    assert path.read_text() == edited
    assert (folder / "artist.jpg").exists()


def test_undo_leaves_a_file_changed_after_the_undo_was_planned(carol, monkeypatch):
    client, folder, _lookup = carol
    create(client)
    write = creation(client)
    path = folder / "artist.nfo"
    plan = nfo_history.undo_plan

    def then_edited(record, **found):
        planned = plan(record, **found)
        path.write_bytes(b"<artist/>")
        return planned

    monkeypatch.setattr(nfo_history, "undo_plan", then_edited)
    assert flash(undo(client, write.event_id))["verb"] == "Couldn't undo"
    assert path.read_bytes() == b"<artist/>"


def test_undo_keeps_a_picture_replaced_since(carol):
    client, folder, _lookup = carol
    create(client)
    (folder / "artist.jpg").write_bytes(JPEG + b"another")
    response = undo(client, creation(client).event_id)
    assert flash(response)["verb"] == "Removed NFO"
    assert not (folder / "artist.nfo").exists()
    assert (folder / "artist.jpg").read_bytes() == JPEG + b"another"


def test_a_file_that_appeared_meanwhile_is_left_alone(carol, monkeypatch):
    """After the page was drawn and the place was checked, while MusicBrainz
    was answering."""
    client, folder, lookup = carol
    # The running app's inventory hasn't seen the file, and the page drawn
    # again from it would offer the same thing.
    refreshed = Mock()
    monkeypatch.setattr(client.app.state.scan_runner, "refresh_nfo", refreshed)
    answer = lookup.side_effect

    def slowly(mbid):
        (folder / "artist.nfo").write_bytes(b"")
        return answer(mbid)

    lookup.side_effect = slowly
    response = create(client)
    assert flash(response)["verb"] == "Couldn't create the NFO"
    assert flash(response)["details"] == "Carol/artist.nfo is there already"
    # The page is drawn again, since what it offers has changed.
    assert "tasks-changed" in response.headers["HX-Trigger"]
    refreshed.assert_called_once_with(folder / "artist.nfo")
    assert (folder / "artist.nfo").read_bytes() == b""
    assert not (folder / "artist.jpg").exists()


def test_creating_twice_writes_once(carol):
    """From a page drawn before the first, in another tab."""
    client, folder, lookup = carol
    create(client)
    written = (folder / "artist.nfo").read_bytes()
    response = create(client)
    assert flash(response)["details"] == "This artist has an NFO already"
    assert (folder / "artist.nfo").read_bytes() == written
    lookup.assert_called_once()
    writes = [e for e in activity_store.artist_history(CAROL) if e.message.startswith("nfo.write")]
    assert len(writes) == 1


def test_create_writes_into_the_folder_as_it_is_capitalised(carol):
    client, folder, _lookup = carol
    folder = folder.rename(folder.with_name("CAROL"))
    assert client.get(f"/artist/{CAROL}").context["nfo_place"].folder == folder
    assert flash(create(client))["details"] == "CAROL/artist.nfo; added artist.jpg"
    assert [p.name for p in folder.parent.iterdir() if p.name.lower() == "carol"] == ["CAROL"]
    assert artist_nfo.read(folder / "artist.nfo").name == "Carol"


def test_create_is_refused_where_it_would_not_be_offered(carol):
    client, folder, lookup = carol
    folder.rename(folder.with_name("Carole"))
    response = create(client)
    assert flash(response)["verb"] == "Couldn't create the NFO"
    assert "folder named “Carol”" in flash(response)["details"]
    lookup.assert_not_called()
    assert create(client, DAVE).status_code == 404


def test_create_holds_the_file_until_its_outcome_is_published(carol, monkeypatch):
    """A synchronous writer waits for Activity and the inventory too, not only
    for the file, as it does for Identify and Undo."""
    client, folder, _lookup = carol
    path = folder / "artist.nfo"
    free = []

    def another_writer():
        lock = nfo_history._locks.get(path.resolve())
        if lock is None or lock.acquire(blocking=False):
            free.append(lock)

    def publish(_file):
        writer = threading.Thread(target=another_writer)
        writer.start()
        writer.join(5)

    published = Mock(side_effect=publish)
    monkeypatch.setattr(client.app.state.scan_runner, "refresh_nfo", published)
    assert flash(create(client))["verb"] == "Created NFO"
    published.assert_called_once_with(path)
    assert free == []


def test_create_says_so_when_harmonist_is_stopping(carol):
    """Its workers have closed by then, so the answer can't need one."""
    client, folder, lookup = carol
    app = client.app

    async def run():
        async with app.router.lifespan_context(app):
            await app.state.artist_work.close()
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1",
                headers={"HX-Request": "true"},
            ) as browser:
                return await browser.post(f"/artist/{CAROL}/create-nfo")

    response = asyncio.run(run())
    assert flash(response)["details"] == "Harmonist is stopping"
    assert not (folder / "artist.nfo").exists()
    lookup.assert_not_called()


def test_musicbrainz_failing_writes_nothing(carol):
    client, folder, lookup = carol
    lookup.side_effect = mb_lookup.MBError("down")
    response = create(client)
    assert flash(response)["level"] == Level.WARNING
    assert [p.name for p in folder.iterdir()] == ["First"]


def test_wikipedia_failing_still_creates_and_says_so(carol, monkeypatch):
    client, folder, _lookup = carol
    monkeypatch.setattr(
        wikimedia, "biography", AsyncMock(side_effect=wikimedia.WikimediaError("down"))
    )
    response = create(client)
    assert (flash(response)["verb"], flash(response)["level"]) == ("Created NFO", Level.WARNING)
    assert artist_nfo.read(folder / "artist.nfo").name == "Carol"


def test_a_merged_artist_lands_on_the_one_musicbrainz_names_and_undo_returns(carol):
    """The tags still carry the old ID, as they do until the album's own update."""
    client, folder, lookup = carol
    answer = lookup.side_effect
    lookup.side_effect = lambda mbid: {**answer(mbid), "id": DAVE}
    response = create(client)
    assert response.headers["HX-Redirect"] == f"/artist/{DAVE}"
    assert artist_nfo.read(folder / "artist.nfo").mbid == DAVE
    response = undo(client, creation(client, DAVE).event_id, DAVE)
    assert response.headers["HX-Redirect"] == f"/artist/{CAROL}"
    assert not (folder / "artist.nfo").exists()


def test_the_artists_page_finds_those_an_nfo_can_be_created_for(carol):
    client, _folder, _lookup = carol

    def listed(nfo):
        view = client.get("/artists", params={"nfo": nfo}).context["artists_view"]
        return [a.name for a in view["rows"]]

    # Bob's only album is loose in the library.
    assert listed("missing") == ["Bob", "Carol"]
    assert listed("creatable") == ["Carol"]
    create(client)
    assert listed("creatable") == []


def test_migrates_a_v17_database_in_place_keeping_its_nfo_writes(tmp_path):
    """The 17 -> 18 upgrade. A row without the new column is a write into a
    file that was there, whether from before it or from an older build since."""
    db = tmp_path / "v17.db"
    conn = sqlite3.connect(db, isolation_level=None)
    for statements in activity_store._MIGRATIONS[:17]:
        for sql in statements:
            conn.execute(sql)
    older = (
        "INSERT INTO nfo_changes (event_id, file, key_before, changes, sources, picture) "
        "VALUES (?, 'Carol/artist.nfo', 'path-1', '{\"name\": [null, \"Carol\"]}', NULL, NULL)"
    )
    for _ in (1, 2):
        conn.execute(
            "INSERT INTO events (ts, level, source, message, artist_id) "
            "VALUES ('2026-12-01T00:00:00+00:00', 'info', 'audit', 'nfo.write', 'art-1')"
        )
    conn.execute(older, (1,))
    conn.execute("PRAGMA user_version = 17")
    conn.close()
    try:
        activity_store.init(db)
        with sqlite3.connect(db) as conn:
            conn.execute(older, (2,))
        records = activity_store.nfo_changes_for([1, 2])
        assert [records[i].created for i in (1, 2)] == [None, None]
        assert records[1].changes == {"name": [None, "Carol"]}
        event = activity_store.append(message="nfo.write", level=Level.INFO, source=Source.AUDIT)
        assert event is not None
        assert activity_store.record_nfo_changes(
            event,
            file="Carol/artist.nfo",
            key_before="art-1",
            changes={"name": [None, "Carol"]},
            created="abc",
        )
        assert activity_store.nfo_changes_for([event])[event].created == "abc"
    finally:
        activity_store.init_memory()
