"""The address of an artist's image in their NFO (#1433). Navidrome's plugins
read `<thumb>` rather than `artist.jpg`, so the two have to name one image:
whoever puts a fanart.tv image beside an NFO, its address goes in too, and
Undo takes back both."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from unittest.mock import Mock

import pytest
from bs4 import BeautifulSoup

from harmonist import activity_store, artist_store, images, nfo_history, nfo_writer
from harmonist.activity_store import Level
from test.test_artist_create_nfo import undo as undo_event
from test.test_artist_fill_new import CAROL as NEW_CAROL
from test.test_artist_fill_new import _restarted, answer, library, outcomes
from test.test_artist_identify import fanart, flash, identify, identify_as, refresh, wikipedia
from test.test_artist_image_picker import (
    CAROL,
    CAROL_MB,
    FIRST,
    MINE,
    NFO,
    PNG,
    SECOND,
    STAGE,
    URL,
    address,
    after,
    artist_client,
    carol,
    id_of,
    notice,
    text,
)
from test.test_artist_image_queue import ON_COMMONS, THUMB, clock, looked_up, services
from test.test_artist_write_boundary import JPEG

__all__ = [
    "_restarted",
    "artist_client",
    "carol",
    "clock",
    "fanart",
    "identify",
    "library",
    "services",
    "wikipedia",
]

BANNER = '<thumb aspect="banner">https://a/banner.jpg</thumb>'
THEIRS = '<thumb aspect="thumb" preview="https://a/p.jpg">https://a/1.jpg</thumb>'

#: What Carol's NFO may say of her image before anyone chooses one.
NFOS = {
    "nothing": NFO,
    "plain": NFO.replace("</artist>", "\n  <thumb>https://a/1.jpg</thumb>\n</artist>"),
    "attributes": NFO.replace("</artist>", f"\n  {THEIRS}\n</artist>"),
    "several": NFO.replace("<name>", f"{THEIRS}\n{BANNER}\n\n{THEIRS}\n<name>"),
}


def nfo_of(carol) -> str:
    return (carol.folder / "artist.nfo").read_text()


def addresses(path: Path) -> list[str]:
    """What the NFO says the artist's portrait is."""
    return [p.address for p in nfo_writer.portraits(path.read_bytes())]


def addressed(carol) -> list[str]:
    return addresses(carol.folder / "artist.nfo")


def undo(carol, event_id: int | None = None) -> dict[str, str]:
    """Undo one write, or the newest, and return what the status bar says."""
    if event_id is None:
        return carol.undo()
    response = carol.client.post(f"/artist/{CAROL}/undo", data={"event_id": event_id})
    return json.loads(response.headers["HX-Trigger"])["harmonist-status"]


def state(carol) -> tuple[dict[str, bytes], str]:
    return carol.files, nfo_of(carol)


# --- An image someone chooses -------------------------------------------------


@pytest.mark.parametrize("nfo", NFOS.values(), ids=NFOS)
def test_each_image_applied_brings_its_own_address_and_undo_takes_back_both(carol, nfo):
    (carol.folder / "artist.nfo").write_text(nfo)
    (carol.folder / "artist.jpg").write_bytes(MINE)
    states = [state(carol)]
    writes = []
    for name, data in (("second.jpg", SECOND), ("first.jpg", FIRST)):
        section = carol.pick(name)
        assert state(carol) == states[-1]  # Choosing writes nothing.
        carol.apply(section)
        assert carol.files == {"artist.jpg": data}
        # The image itself, never a preview or the page that's credited.
        assert addressed(carol) == [address(name)]
        assert (BANNER in nfo_of(carol)) == (BANNER in nfo)
        states.append(state(carol))
        writes.append(carol.newest_write().event_id)
    # One entry each, with the one Undo.
    assert carol.outcomes() == ["Image replaced — artist.jpg from fanart.tv"] * 2

    for event_id in reversed(writes):
        states.pop()
        assert undo(carol, event_id)["verb"] == "Image put back"
        assert state(carol) == states[-1]


def test_history_shows_the_address_before_and_after(carol):
    (carol.folder / "artist.nfo").write_text(NFOS["attributes"])
    carol.apply(carol.pick("first.jpg"))
    page = BeautifulSoup(carol.page().text, "html.parser")
    rows = page.select_one(".tag-changes")
    assert [text(dt) for dt in rows.select("dt")] == ["Image", "Image URL"]
    shown = rows.select("dd")[1]
    assert text(shown) == f"https://a/1.jpg → {address('first.jpg')}"
    carol.undo()
    undone = BeautifulSoup(carol.page().text, "html.parser").select_one(".tag-changes")
    assert text(undone.select("dd")[1]) == f"{address('first.jpg')} → https://a/1.jpg"


def test_an_image_from_commons_takes_the_address_out_and_undo_brings_it_back(carol):
    """An address on Commons can come to serve another image, so it isn't
    written, and the one there would name another image than the file."""
    carol.pictures = [STAGE]
    carol.serves[STAGE.url] = PNG
    carol.apply(carol.pick("first.jpg"))
    before = state(carol)
    carol.apply(carol.pick("stage"))
    assert carol.files == {"artist.png": PNG}
    assert addressed(carol) == []
    assert carol.undo()["verb"] == "Image put back"
    assert state(carol) == before
    # And an Undo can be undone.
    carol.undo()
    assert (carol.files, addressed(carol)) == ({"artist.png": PNG}, [])


@pytest.mark.parametrize("since", [False, True], ids=["as applied", "changed since"])
def test_an_address_over_an_empty_folder_comes_back_with_it(carol, since):
    """As it was before the image from Commons, but never over an image someone
    has put there since: it isn't that one's."""
    carol.pictures = [STAGE]
    carol.serves[STAGE.url] = PNG
    (carol.folder / "artist.nfo").write_text(NFOS["attributes"])
    carol.apply(carol.pick("stage"))
    assert (carol.files, addressed(carol)) == ({"artist.png": PNG}, [])
    if since:
        (carol.folder / "artist.png").write_bytes(MINE)
        applied = state(carol)
        assert not carol.newest_write().undoable
        assert carol.undo()["verb"] == "Nothing to undo"
        assert state(carol) == applied
    else:
        assert carol.undo()["verb"] == "Removed artist.png"
        assert state(carol) == ({}, NFOS["attributes"])


def test_undoing_an_image_added_where_there_was_none_takes_its_address_with_it(carol):
    carol.apply(carol.pick("first.jpg"))
    assert carol.undo()["verb"] == "Removed artist.jpg"
    assert state(carol) == ({}, NFO)
    # Nothing kept a copy of the image, so its address doesn't come back alone.
    assert not carol.newest_write().undoable


def test_an_image_changed_since_the_page_showed_it_leaves_the_address_too(carol):
    (carol.folder / "artist.nfo").write_text(NFOS["plain"])
    section = carol.pick("first.jpg")
    (carol.folder / "artist.jpg").write_bytes(MINE)
    before = state(carol)
    response = carol.apply(section)
    assert "nothing was written" in notice(BeautifulSoup(response.text, "html.parser"))
    assert state(carol) == before
    assert carol.outcomes() == []


def test_an_nfo_that_names_an_image_of_its_own_by_now_is_left_alone(carol):
    """It's shown whatever is beside it, so there's no choosing one here."""
    section = carol.pick("first.jpg")
    # The scan hasn't read it again, so the page still offers the choice.
    inventory = carol.client.app.state.scan_runner.scan_nfos_now()

    async def stale(_io):
        return inventory

    carol.client.app.state.scan_runner.nfo_inventory_async = stale
    (carol.folder / "artist.nfo").write_text(
        NFO.replace("</artist>", "<thumb>https://a/1.jpg</thumb><thumb>me.jpg</thumb></artist>")
    )
    before = state(carol)
    response = carol.apply(section)
    assert "Nothing was written" in notice(BeautifulSoup(response.text, "html.parser"))
    assert state(carol) == before


def refuse(monkeypatch, half: str) -> None:
    """Make one half of the next write fail."""
    if half == "image":
        monkeypatch.setattr(nfo_history, "_put", Mock(side_effect=OSError(28, "No space left")))
    else:
        failure = nfo_writer.NfoWriteError("Could not write artist.nfo: No space left")
        monkeypatch.setattr(nfo_writer, "_replace", Mock(side_effect=failure))


@pytest.mark.parametrize("half", ["image", "nfo"])
def test_neither_is_written_where_either_cant_be(carol, monkeypatch, half):
    (carol.folder / "artist.nfo").write_text(NFOS["attributes"])
    (carol.folder / "artist.jpg").write_bytes(MINE)
    section = carol.pick("first.jpg")
    before = state(carol)
    with monkeypatch.context() as broken:
        refuse(broken, half)
        response = carol.apply(section)
    assert "Nothing was written" in notice(BeautifulSoup(response.text, "html.parser"))
    assert state(carol) == before
    assert carol.outcomes() == []

    carol.apply(section)
    applied = state(carol)
    with monkeypatch.context() as broken:
        refuse(broken, half)
        assert carol.undo()["verb"] == "Couldn't undo"
    assert state(carol) == applied
    assert carol.undo()["verb"] == "Image put back"
    assert state(carol) == before


def test_what_a_write_is_about_to_do_is_said_before_either_file_is_touched(carol, monkeypatch):
    """One cut short leaves which copy to look for, and which address was there."""
    (carol.folder / "artist.nfo").write_text(NFOS["attributes"])
    (carol.folder / "artist.jpg").write_bytes(MINE)
    section = carol.pick("first.jpg")
    with monkeypatch.context() as broken:
        refuse(broken, "nfo")
        carol.apply(section)
    (intent,) = [
        e.message
        for e in activity_store.artist_history(CAROL)
        if e.message.startswith(nfo_history.REPLACE_EVENT)
    ]
    assert f"replaces=artist.jpg@{images.digest(MINE)}" in intent
    assert f"writes=artist.jpg@{images.digest(FIRST)}" in intent
    assert f"address=https://a/1.jpg->{address('first.jpg')}" in intent


def test_a_write_cut_short_can_be_applied_again(carol, monkeypatch):
    """Whichever file was written, the page has to offer the choice again: the
    image the artist has can't be applied over someone else's address."""
    (carol.folder / "artist.nfo").write_text(NFOS["attributes"])
    (carol.folder / "artist.jpg").write_bytes(MINE)
    section = carol.pick("first.jpg")
    replace = os.replace
    replaced: list[Path] = []

    def cut_short(source, target):
        if Path(target).parent == carol.folder:
            if replaced:
                raise SystemExit("the power went")
            replaced.append(target)
        replace(source, target)

    with monkeypatch.context() as broken, pytest.raises(SystemExit):
        broken.setattr(os, "replace", cut_short)
        nfo_history.write(
            carol.folder / "artist.nfo",
            root=carol.folder.parent,
            expected=(carol.folder / "artist.nfo").read_bytes(),
            wanted={},
            picture=nfo_history.NewPicture(
                FIRST, nfo_history.PictureCredit("fanart.tv", ""), address("first.jpg")
            ),
            replacing=nfo_history.Shown(carol.folder / "artist.jpg", images.digest(MINE)),
        )
    assert replaced
    section = carol.pick("first.jpg")
    carol.apply(section)
    assert (carol.files, addressed(carol)) == ({"artist.jpg": FIRST}, [address("first.jpg")])


def test_an_address_that_cant_be_put_back_is_recorded_as_it_was_left(carol, monkeypatch):
    """The image failed, and then the disk went read-only: the file says
    something new, so History has to, with an Undo."""
    (carol.folder / "artist.jpg").write_bytes(MINE)
    section = carol.pick("first.jpg")
    with monkeypatch.context() as broken:
        refuse(broken, "image")
        broken.setattr(nfo_writer, "_replace", once(nfo_writer._replace))
        response = carol.apply(section)
    status = json.loads(response.headers["HX-Trigger"])["harmonist-status"]
    assert status["level"] == Level.WARNING
    assert "couldn't write artist.jpg: No space left" in status["details"]
    assert (carol.files, addressed(carol)) == ({"artist.jpg": MINE}, [address("first.jpg")])
    carol.undo()
    assert state(carol) == ({"artist.jpg": MINE}, NFO)


def once(replace):
    """`replace`, for a disk that goes read-only after the first."""
    written: list[Path] = []

    def replacing(path, data):
        if written:
            raise nfo_writer.NfoWriteError("Could not write artist.nfo: Read-only")
        written.append(path)
        replace(path, data)

    return replacing


def test_undo_leaves_an_address_changed_since_alone_and_says_so(carol):
    (carol.folder / "artist.jpg").write_bytes(MINE)
    carol.apply(carol.pick("first.jpg"))
    path = carol.folder / "artist.nfo"
    path.write_text(nfo_of(carol).replace(address("first.jpg"), "https://mine/1.jpg"))
    edited = nfo_of(carol)
    status = carol.undo()
    assert status["details"] == "left alone, changed since: Image URL"
    assert state(carol) == ({"artist.jpg": MINE}, edited)


def test_an_image_put_there_as_undo_begins_never_gets_the_old_ones_address(carol, monkeypatch):
    carol.pictures = [STAGE]
    carol.serves[STAGE.url] = PNG
    carol.apply(carol.pick("first.jpg"))
    carol.apply(carol.pick("stage"))
    plan = nfo_history.undo_plan

    def then_replaced(record, **found):
        planned = plan(record, **found)
        (carol.folder / "artist.png").write_bytes(MINE)
        return planned

    monkeypatch.setattr(nfo_history, "undo_plan", then_replaced)
    before = nfo_of(carol)
    carol.undo()
    assert state(carol) == ({"artist.png": MINE}, before)


def test_undo_takes_the_address_back_where_the_image_has_changed_since(carol):
    (carol.folder / "artist.nfo").write_text(NFOS["attributes"])
    (carol.folder / "artist.jpg").write_bytes(MINE)
    carol.apply(carol.pick("first.jpg"))
    (carol.folder / "artist.jpg").write_bytes(SECOND)
    status = carol.undo()
    assert (status["verb"], status["details"]) == (
        "Image URL put back",
        "left alone, changed since: artist.jpg",
    )
    assert state(carol) == ({"artist.jpg": SECOND}, NFOS["attributes"])


def test_an_address_already_right_goes_after_a_banner_and_back_once(carol):
    """One of the plugins takes the last `<thumb>` for the artist, whatever
    it's of. The address says the same before and after, so only where it is
    tells whether it's back."""
    nfo = NFO.replace("</artist>", f"<thumb>{address('first.jpg')}</thumb>{BANNER}</artist>")
    (carol.folder / "artist.nfo").write_text(nfo)
    (carol.folder / "artist.jpg").write_bytes(MINE)
    carol.apply(carol.pick("first.jpg"))
    assert nfo_of(carol).index(BANNER) < nfo_of(carol).index(address("first.jpg"))
    applied = carol.newest_write().event_id
    carol.undo()
    assert state(carol) == ({"artist.jpg": MINE}, nfo)
    writes = carol.page().context["history_writes"].values()
    assert not next(w for w in writes if w.event_id == applied).undoable


def test_undo_knows_the_address_however_another_program_has_written_it(carol):
    """As Kodi would when it saves the artist."""
    carol.apply(carol.pick("first.jpg"))
    path = carol.folder / "artist.nfo"
    path.write_text(nfo_of(carol).replace("<thumb>", '<thumb preview="" aspect="thumb">'))
    assert carol.undo()["verb"] == "Removed artist.jpg"
    assert state(carol) == ({}, NFO)


def test_undo_restores_the_address_around_someone_elses_edit(carol):
    (carol.folder / "artist.nfo").write_text(NFOS["several"])
    carol.apply(carol.pick("first.jpg"))
    path = carol.folder / "artist.nfo"
    path.write_text(nfo_of(carol).replace("<name>Carol", "<genre>Pop</genre><name>Carole"))
    carol.undo()
    assert nfo_of(carol) == NFOS["several"].replace("<name>Carol", "<genre>Pop</genre><name>Carole")


def test_a_banner_kept_on_disk_isnt_taken_for_the_portrait(carol):
    """Its file would be shown in place of the image just applied, and the
    page would offer no other."""
    (carol.folder / "banner.jpg").write_bytes(MINE)
    (carol.folder / "artist.nfo").write_text(
        NFO.replace("</artist>", '<thumb aspect="banner">banner.jpg</thumb></artist>')
    )
    carol.apply(carol.pick("first.jpg"))
    assert carol.client.get(f"/artist/{CAROL}/image").content == FIRST
    assert carol.section().select_one(".art-compare") is not None


# --- The image the artist has already -----------------------------------------


def test_the_image_an_artist_has_can_be_given_its_address(carol):
    """As one applied or filled in before addresses were written has none."""
    picture = carol.folder / "artist.jpg"
    picture.write_bytes(FIRST)
    was = picture.stat()
    facts = carol.client.get(
        f"{URL}/{id_of('first.jpg')}/facts", params={"showing": images.digest(FIRST)}
    )
    assert "data-current" not in facts.text
    section = carol.pick("first.jpg")
    assert after(section).endswith("adds image URL")

    status = json.loads(carol.apply(section).headers["HX-Trigger"])["harmonist-status"]
    assert (status["verb"], status["details"]) == ("Image URL added", "artist.jpg from fanart.tv")
    assert addressed(carol) == [address("first.jpg")]
    now = picture.stat()
    assert (now.st_ino, now.st_mtime_ns) == (was.st_ino, was.st_mtime_ns)
    write = carol.newest_write()
    assert write.picture is None and write.undoable
    page = BeautifulSoup(carol.page().text, "html.parser")
    button = page.select_one('.album-history button[aria-label^="Undo"]')
    assert text(button) == "Undo image URL"

    # Now it has one, there's nothing left to apply.
    assert carol.pick("first.jpg").select_one(".artwork-apply") is None
    recorded = activity_store.artist_history(CAROL)
    assert "HX-Trigger" not in carol.apply(section).headers
    assert activity_store.artist_history(CAROL) == recorded

    assert carol.undo()["verb"] == "Image URL removed"
    assert state(carol) == ({"artist.jpg": FIRST}, NFO)


def test_an_address_added_since_the_scan_stands(carol, monkeypatch):
    (carol.folder / "artist.jpg").write_bytes(FIRST)
    section = carol.pick("first.jpg")
    runner = carol.client.app.state.scan_runner
    scanned, read_again = runner.scan_nfos_now(), Mock(wraps=runner.refresh_nfo)
    rescan = runner.nfo_inventory_async

    async def inventory(io):
        return await rescan(io) if read_again.called else scanned

    monkeypatch.setattr(runner, "refresh_nfo", read_again)
    monkeypatch.setattr(runner, "nfo_inventory_async", inventory)
    (carol.folder / "artist.nfo").write_text(NFOS["attributes"])
    response = carol.apply(section)
    assert state(carol) == ({"artist.jpg": FIRST}, NFOS["attributes"])
    assert carol.outcomes() == []
    # And the answer has nothing left to apply.
    answered = BeautifulSoup(response.text, "html.parser")
    assert answered.select_one("[data-current]") is not None


def test_an_empty_thumb_counts_as_no_address(carol):
    nfo = NFO.replace("</artist>", '<thumb aspect="thumb" /></artist>')
    (carol.folder / "artist.nfo").write_text(nfo)
    (carol.folder / "artist.jpg").write_bytes(FIRST)
    carol.apply(carol.pick("first.jpg"))
    assert addressed(carol) == [address("first.jpg")]
    carol.undo()
    assert nfo_of(carol) == nfo


@pytest.mark.parametrize("why", ["an address is there", "from Commons"])
def test_the_image_an_artist_has_is_unchanged_where_no_address_would_be_added(carol, why):
    name = "first.jpg"
    if why == "from Commons":
        carol.pictures = [STAGE]
        carol.serves[STAGE.url] = FIRST
        name = "stage"
    else:
        (carol.folder / "artist.nfo").write_text(NFOS["plain"])
    (carol.folder / "artist.jpg").write_bytes(FIRST)
    assert carol.pick(name).select_one(".artwork-apply") is None
    facts = carol.client.get(f"{URL}/{id_of(name)}/facts", params={"showing": images.digest(FIRST)})
    assert "data-current" in facts.text


def test_an_address_alone_is_no_image_of_harmonists(carol):
    """What's removed by hand afterwards was never one Harmonist added, and
    its credit isn't the write's to give."""
    (carol.folder / "artist.jpg").write_bytes(FIRST)
    carol.apply(carol.pick("first.jpg"))

    async def recorded():
        store = artist_store.ArtistStore()
        try:
            return await store.recorded_images({CAROL: "Carol/artist.nfo"})
        finally:
            await store.close()

    found = asyncio.run(recorded())[CAROL]
    assert not found.had_image
    assert carol.page().context["picture_credit"] is None


@pytest.mark.parametrize("left", [True, False], ids=["update left", "put right by hand"])
@pytest.mark.parametrize("current", [True, False], ids=["address alone", "with the image"])
def test_undoing_an_image_leaves_an_ignored_update_ignored(carol, current, left):
    """Neither the image nor its address is what MusicBrainz's update is about."""
    activity_store.store_artist(CAROL, {**CAROL_MB, "sort-name": "Carol, The"})
    carol.client.post(f"/artist/{CAROL}/ignore-update", data={"ignore": "true"})
    ignored = activity_store.ignored_artist_updates()
    assert CAROL in ignored
    if not left:
        sort_name = "<sortname>Carol, The</sortname></artist>"
        (carol.folder / "artist.nfo").write_text(NFO.replace("</artist>", sort_name))
    if current:
        (carol.folder / "artist.jpg").write_bytes(FIRST)
    carol.apply(carol.pick("first.jpg"))
    assert activity_store.ignored_artist_updates() == ignored
    status = carol.undo()
    assert "fields" not in status["verb"] and "ignored" not in status["details"]
    assert activity_store.ignored_artist_updates() == ignored


# --- An image Harmonist fills in ----------------------------------------------


def test_identify_writes_the_address_with_the_image_and_one_undo_takes_back_all(fanart):
    client, path, key, thumb = fanart
    before = b"<artist><name>Carol</name></artist>"
    path.write_bytes(before)
    client.app.state.scan_runner.refresh_nfo(path)
    identify_as(client, key, key)
    assert addresses(path) == [thumb.return_value.url]
    page = client.get(f"/artist/{CAROL}")
    (write,) = page.context["history_writes"].values()
    assert "thumb" not in [c.field for c in write.changes]
    client.post(f"/artist/{CAROL}/undo", data={"event_id": write.event_id})
    assert not (path.parent / "artist.jpg").exists()
    assert path.read_bytes() == before


def test_an_image_undo_cant_remove_keeps_its_address_while_the_fields_go_back(fanart, monkeypatch):
    client, path, key, thumb = fanart
    path.write_bytes(b"<artist><name>Someone</name></artist>")
    client.app.state.scan_runner.refresh_nfo(path)
    identify_as(client, key, key)
    (write,) = client.get(f"/artist/{CAROL}").context["history_writes"].values()
    unlink = Path.unlink

    def refused(target, *args, **kwargs):
        if target.name == "artist.jpg":
            raise PermissionError(13, "Permission denied")
        return unlink(target, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", refused)
    response = client.post(f"/artist/{CAROL}/undo", data={"event_id": write.event_id})
    status = flash(response)
    assert (status["verb"], status["level"]) == ("NFO fields put back", Level.WARNING)
    assert "couldn't remove artist.jpg: Permission denied" in status["details"]
    assert (path.parent / "artist.jpg").exists()
    assert addresses(path) == [thumb.return_value.url]
    assert "<name>Someone</name>" in path.read_text()


def test_a_reread_writes_the_address_of_the_image_it_fills_in(fanart):
    client, path, key, thumb = fanart
    found, thumb.return_value = thumb.return_value, None
    identify_as(client, key, key)
    thumb.return_value = found
    response = refresh(client, CAROL, key)
    assert flash(response)["details"] == "Carol/artist.nfo; added artist.jpg"
    assert addresses(path) == [found.url]


def test_a_reread_works_on_a_file_with_several_thumbs(fanart):
    """As Kodi writes them."""
    client, path, key, thumb = fanart
    found, thumb.return_value = thumb.return_value, None
    identify_as(client, key, key)
    path.write_text(path.read_text().replace("</artist>", f"{THEIRS}{BANNER}{THEIRS}</artist>"))
    client.app.state.scan_runner.refresh_nfo(path)
    before = path.read_text()
    thumb.return_value = found
    assert flash(refresh(client, CAROL, key))["level"] == Level.INFO
    # An address someone else put there stays, though the image is now ours.
    assert (path.parent / "artist.jpg").exists()
    assert path.read_text() == before


def test_an_image_filled_in_from_commons_brings_no_address(library, services):
    _thumb, commons = services
    commons.return_value = ON_COMMONS
    path = library.create()
    library.run()
    assert (path.parent / "artist.jpg").exists()
    assert addresses(path) == []


@pytest.mark.parametrize("why", ["one has appeared", "it can't be written"])
def test_an_image_that_wasnt_placed_leaves_no_address(library, services, monkeypatch, why):
    thumb, _commons = services
    thumb.return_value = THUMB
    path = library.create()
    placed = Mock(return_value=None)
    if why != "one has appeared":
        placed.side_effect = PermissionError(13, "denied")
    monkeypatch.setattr(nfo_history, "_place", placed)
    library.run()
    placed.assert_called_once()
    assert addresses(path) == []


def test_an_image_is_filled_in_where_its_address_cant_be(library, services, monkeypatch):
    """It's worth having without, and is said and looked up once."""
    thumb, _commons = services
    thumb.return_value = THUMB
    path = library.create()
    write = nfo_writer.write

    def no_address(path, *, portraits=None, **kwargs):
        if portraits is not None:
            raise nfo_writer.NfoWriteError("Could not write artist.nfo: denied")
        return write(path, **kwargs)

    monkeypatch.setattr(nfo_writer, "write", no_address)
    library.run(ticks=3)
    assert (path.parent / "artist.jpg").read_bytes() == JPEG
    assert addresses(path) == []
    assert [m for m, _artist in outcomes() if "artist.jpg" in m] == [
        "Filled in — Carol/artist.nfo; added artist.jpg; couldn't add its image URL"
    ]
    assert looked_up(thumb) == [NEW_CAROL]


def test_an_address_filled_in_moves_no_update(library, services):
    """A waiting update is judged from the fields, which it isn't one of."""
    thumb, _commons = services
    path = library.create(sortname="Carol")
    activity_store.store_artist(NEW_CAROL, answer(NEW_CAROL, "Carol"))

    def waiting():
        page = library.client.get(f"/artist/{NEW_CAROL}")
        (update,) = page.context["nfo_updates"].values()
        return update.token

    before = waiting()
    thumb.return_value = THUMB
    library.run()
    assert addresses(path) == [THUMB.url]
    library.client.app.state.scan_runner.refresh_nfo(path)
    assert waiting() == before


# --- The Undo of a file Harmonist created --------------------------------------


@pytest.fixture
def created(library, services, monkeypatch):
    """Carol's NFO, created and filled in, with an image added since by the
    background pass, or by a person choosing one."""
    thumb, _commons = services

    def make(how: str) -> tuple[Path, bytes]:
        path = library.create()
        library.run()  # Filled in, with no image anywhere yet.
        filled = path.read_bytes()
        assert b"<sortname>" in filled
        thumb.return_value = THUMB
        if how == "filled in":
            activity_store._ensure().execute("UPDATE mb_artist_cache SET picture = NULL")
            activity_store._ensure().commit()
            library.run()
        else:
            apply(path)
        assert addresses(path) == [THUMB.url]
        return path, filled

    def apply(path: Path) -> None:
        with activity_store.action():
            assert nfo_history.write(
                path,
                root=library.root,
                expected=path.read_bytes(),
                wanted={},
                picture=nfo_history.NewPicture(
                    JPEG, nfo_history.PictureCredit("fanart.tv", THUMB.page), THUMB.url
                ),
                replacing=nfo_history.Shown(),
            )

    return make


def undoable(library) -> list[tuple[bool, int]]:
    """The writes History offers an Undo for, oldest first: whether each would
    remove the whole file, and its event."""
    library.client.app.state.scan_runner.refresh_now()
    writes = library.page().context["history_writes"].values()
    return sorted(
        ((w.created, w.event_id) for w in writes if w.undoable), key=lambda write: write[1]
    )


@pytest.mark.parametrize("how", ["filled in", "chosen"])
def test_an_image_added_since_leaves_the_creations_undo_and_has_its_own(library, created, how):
    path, filled = created(how)
    creation, image = undoable(library)
    assert (creation[0], image[0]) == (True, False)

    # The image first: what's left is what was created, and can go too.
    undo_event(library.client, image[1])
    assert path.read_bytes() == filled
    assert not (path.parent / "artist.jpg").exists()
    assert undoable(library) == [creation]
    undo_event(library.client, creation[1])
    assert not path.exists()


@pytest.mark.parametrize("how", ["filled in", "chosen"])
def test_the_creation_can_be_undone_first(library, created, how):
    path, _filled = created(how)
    creation, _image = undoable(library)
    response = undo_event(library.client, creation[1])
    assert flash(response)["verb"] == "Removed NFO"
    assert not path.exists()
    # The image came with another write, which has no file left to undo it in.
    assert (path.parent / "artist.jpg").exists()
    assert undoable(library) == []


def test_the_creations_undo_survives_an_image_taken_back_and_applied_again(library, created):
    path, _filled = created("chosen")
    creation, image = undoable(library)
    undo_event(library.client, image[1])
    with activity_store.action():
        nfo_history.write(
            path,
            root=library.root,
            expected=path.read_bytes(),
            wanted={},
            picture=nfo_history.NewPicture(
                JPEG, nfo_history.PictureCredit("fanart.tv", THUMB.page), THUMB.url
            ),
            replacing=nfo_history.Shown(),
        )
    assert creation in undoable(library)
    undo_event(library.client, creation[1])
    assert not path.exists()


@pytest.mark.parametrize("when", ["before the image", "after the image"])
def test_someone_elses_edit_ends_the_creations_undo_until_its_taken_back(
    library, created, services, when
):
    """What they put there would go with the file."""
    path, filled = created("chosen")
    creation, image = undoable(library)
    if when == "before the image":
        undo_event(library.client, image[1])
    whole = path.read_bytes()
    path.write_bytes(whole.replace(b"</artist>", b"<genre>Pop</genre></artist>"))
    if when == "before the image":
        with activity_store.action():
            nfo_history.write(
                path,
                root=library.root,
                expected=path.read_bytes(),
                wanted={},
                picture=nfo_history.NewPicture(
                    JPEG, nfo_history.PictureCredit("fanart.tv", THUMB.page), THUMB.url
                ),
                replacing=nfo_history.Shown(),
            )
    edited = path.read_bytes()
    assert creation not in undoable(library)
    response = undo_event(library.client, creation[1])
    assert flash(response)["verb"] == "Couldn't undo"
    assert path.read_bytes() == edited

    path.write_bytes(filled)
    assert creation in undoable(library)
    undo_event(library.client, creation[1])
    assert not path.exists()


def test_a_damaged_address_offers_no_undo_of_the_creation_it_would_vouch_for(library, created):
    _path, _filled = created("chosen")
    creation, image = undoable(library)
    store = activity_store._ensure()
    store.execute("UPDATE nfo_changes SET thumb = '{' WHERE event_id = ?", (image[1],))
    store.commit()
    # The image's own Undo still takes the image away.
    assert undoable(library) == [image]
    assert creation[1] != image[1]
