"""Choosing an artist's image on their page (#1400): what the Image section
offers, what Apply writes, and Undo."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import Mock

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from harmonist import (
    activity_store,
    artist_choices,
    artist_fill,
    artwork_store,
    demo,
    fanart_tv,
    formats,
    images,
    mb_lookup,
    nfo_history,
    nfo_writer,
    wikimedia,
)
from harmonist.activity_store import Level
from test.test_artist_identify import one
from test.test_artist_web import ALICE, RELEASE, artist_client, make_album

__all__ = ["artist_client"]

CAROL = "77777777-7777-4777-8777-777777777777"
CAROL_MB = {
    "id": CAROL,
    "name": "Carol",
    "url-relation-list": [{"type": "wikidata", "target": "https://www.wikidata.org/wiki/Q123"}],
}
NFO = f"<artist><name>Carol</name><musicbrainzartistid>{CAROL}</musicbrainzartistid></artist>"
URL = f"/artist/{CAROL}/images"


def asset(name: str) -> bytes:
    return (demo.ASSETS_DIR / name).read_bytes()


FIRST, SECOND, PNG, MINE = map(asset, ("cover-1.jpg", "cover-2.jpg", "wyld.png", "cover-3.jpg"))


def address(name: str) -> str:
    return f"https://assets.fanart.tv/{name}"


def id_of(name: str) -> str:
    credit = nfo_history.PictureCredit("fanart.tv", "")
    return artist_choices.Candidate(address(name), credit).id


#: One of her on Wikimedia Commons.
STAGE = wikimedia.CommonsPicture(
    url=address("stage"),
    page="https://commons.wikimedia.org/wiki/File:Stage.jpg",
    author="Jo Bloggs",
    licence="CC BY-SA 4.0",
    licence_url="https://creativecommons.org/licenses/by-sa/4.0",
)


@dataclass
class Carol:
    """An identified artist without albums, and the services her page asks."""

    client: TestClient
    folder: Path
    lookup: Mock
    #: What each address serves; one not here can't be fetched.
    serves: dict[str, bytes]
    thumbs: list[str] = field(default_factory=lambda: ["first.jpg", "second.jpg", "third.png"])
    pictures: list[wikimedia.CommonsPicture] = field(default_factory=list)
    down: set[str] = field(default_factory=set)
    asked: list[str] = field(default_factory=list)

    @property
    def files(self) -> dict[str, bytes]:
        """The pictures in her folder."""
        return {
            p.name: p.read_bytes()
            for p in sorted(self.folder.iterdir())
            if p.is_file() and p.name != "artist.nfo"
        }

    def section(self, **params):
        response = self.client.get(URL, params=params)
        assert response.status_code == 200
        return BeautifulSoup(response.text, "html.parser")

    def pick(self, name: str):
        return self.section(candidate=id_of(name), pick="1")

    def apply(self, section, **changed):
        """Press the Apply a section shows."""
        form = section.select_one(".artwork-apply")
        assert form is not None and form["hx-post"] == URL
        sent = {i["name"]: i["value"] for i in form.select("input")}
        return self.client.post(URL, data=sent | changed)

    def page(self):
        return self.client.get(f"/artist/{CAROL}")

    def outcomes(self) -> list[str]:
        """What her History says, newest first."""
        return [
            e.message
            for e in activity_store.artist_history(CAROL)
            if e.source is activity_store.Source.ACTIVITY
        ]

    def newest_write(self) -> nfo_history.HistoryWrite:
        writes = self.page().context["history_writes"].values()
        return max(writes, key=lambda write: write.event_id)

    def undo(self) -> dict[str, str]:
        """Undo her newest write, and return what the status bar says."""
        event_id = self.newest_write().event_id
        response = self.client.post(f"/artist/{CAROL}/undo", data={"event_id": event_id})
        return json.loads(response.headers["HX-Trigger"])["harmonist-status"]


@pytest.fixture
def carol(artist_client, monkeypatch):
    client, cfg, _network = artist_client
    folder = cfg.paths.music_dir / "Carol"
    folder.mkdir()
    (folder / "artist.nfo").write_text(NFO)
    lookup = Mock(return_value=CAROL_MB)
    monkeypatch.setattr(mb_lookup, "fetch_artist", lookup)
    serves = {address("first.jpg"): FIRST, address("second.jpg"): SECOND, address("third.png"): PNG}
    found = Carol(client, folder, lookup, serves)

    async def thumbs(mbid, **_kwargs):
        assert mbid == CAROL
        found.asked.append(artist_choices.FANART)
        if artist_choices.FANART in found.down:
            raise fanart_tv.FanartError("503")
        return [fanart_tv.Thumb(address(n), fanart_tv.page_for(CAROL)) for n in found.thumbs]

    async def pictures(item, **_kwargs):
        assert item == "Q123"
        found.asked.append(artist_choices.COMMONS)
        if artist_choices.COMMONS in found.down:
            raise wikimedia.WikimediaError("503")
        return found.pictures

    async def download(url, **_kwargs):
        if url not in found.serves:
            raise artist_fill.PictureFetchError(f"{url}: 503")
        return found.serves[url]

    monkeypatch.setattr(fanart_tv, "artist_thumbs", thumbs)
    monkeypatch.setattr(wikimedia, "pictures", pictures)
    monkeypatch.setattr(artist_fill, "download_picture", download)
    return found


def text(node) -> str:
    assert node is not None
    return " ".join(node.get_text(" ").split())


def notice(section) -> str:
    """What the section says about the last press, or "" for nothing."""
    found = section.select_one(".notice")
    return text(found) if found is not None else ""


def offered(section) -> list[str]:
    """The candidates' IDs, in order."""
    return [i["value"] for i in section.select('input[name="candidate"]')]


def now(section) -> str:
    """The image the section says the artist has."""
    return text(section.select_one(".art-rows .art-row__side:not(.art-row__side--after)"))


def after(section) -> str:
    return text(section.select_one(".art-row__side--after"))


# The page, and what the section offers.


def test_the_page_has_a_folded_section_that_reads_nothing_until_opened(carol):
    (carol.folder / "artist.jpg").write_bytes(MINE)
    page = BeautifulSoup(carol.page().text, "html.parser")
    section = page.select_one("#artist-image-section")
    assert section is not None and not section.has_attr("open")
    assert text(section.summary) == "Image artist.jpg"
    body = one(page, "#artist-images")
    assert body["hx-get"] == URL and body["hx-trigger"] == "toggle from:closest details once"
    assert carol.asked == []
    carol.lookup.assert_not_called()


def test_an_artist_without_an_image_has_the_section_too(carol):
    page = BeautifulSoup(carol.page().text, "html.parser")
    assert text(page.select_one("#artist-image-section > summary")) == "Image no image"


@pytest.mark.parametrize(
    "nfo",
    [
        "<artist><name>Carol</name></artist>",
        NFO.replace("</artist>", "<thumb>Carol.jpg</thumb></artist>"),
    ],
    ids=["unidentified", "names its own image"],
)
def test_an_nfo_whose_image_cant_be_chosen_here_has_no_section(carol, nfo):
    """Nobody knows whose images to offer, or the NFO names a file and that's
    what is shown whatever is put beside it."""
    (carol.folder / "Carol.jpg").write_bytes(MINE)
    (carol.folder / "artist.nfo").write_text(nfo)
    page = carol.client.get("/artists", params={"artist_q": "Carol"})
    row = BeautifulSoup(page.text, "html.parser").select_one('[aria-label="Artists"] a')
    assert row is not None
    path = row["href"].partition("?")[0]
    opened = BeautifulSoup(carol.client.get(path).text, "html.parser")
    assert opened.select_one("#artist-identity") is not None
    assert opened.select_one("#artist-image-section") is None
    assert carol.client.get(f"{path}/images").status_code == 404


def test_an_artist_without_an_nfo_has_no_section(carol):
    """There's no folder to put one in."""
    bob = "22222222-2222-4222-8222-222222222222"
    page = BeautifulSoup(carol.client.get(f"/artist/{bob}").text, "html.parser")
    assert page.select_one("#artist-image-section") is None
    assert carol.client.get(f"/artist/{bob}/images").status_code == 404


def test_opening_shows_the_artists_image_and_asks_for_the_rest_behind_it(carol):
    (carol.folder / "artist.jpg").write_bytes(MINE)
    section = carol.section()
    assert now(section).startswith("artist.jpg 400×400 · JPEG")
    assert carol.asked == []
    check = section.select_one(f'[hx-get="{URL}?check=1"]')
    assert check is not None and check["hx-trigger"].startswith("load")
    # Not "No images": nobody has been asked yet.
    assert section.select_one(".art-pick__none") is None

    checked = carol.section(check="1")
    assert carol.asked == [artist_choices.FANART, artist_choices.COMMONS]
    assert checked.select_one('[hx-get$="check=1"]') is None


def test_every_image_is_offered_each_with_where_it_is_from(carol):
    carol.pictures = [STAGE]
    section = carol.section(check="1")
    assert offered(section) == [id_of(n) for n in ("first.jpg", "second.jpg", "third.png", "stage")]
    captions = [text(f) for f in section.select(".art-pick__slide .art-row__facts")]
    assert captions == [
        "fanart.tv",
        "fanart.tv",
        "fanart.tv",
        "Wikimedia Commons Jo Bloggs · CC BY-SA 4.0",
    ]
    # Each is fetched, through Harmonist, once it's shown.
    slide = section.select(".art-pick__slide")[1]
    assert slide.img["src"] == f"{URL}/{id_of('second.jpg')}" and slide.img["loading"] == "lazy"
    assert slide.select_one("[hx-get]")["hx-trigger"] == "intersect once"


def test_nothing_anywhere_says_so(carol):
    carol.thumbs = []
    section = carol.section(check="1")
    none = section.select_one(".art-pick__none")
    assert text(none) == "No images on fanart.tv or Wikimedia Commons"
    assert offered(section) == [] and section.select_one(".art-embiggen") is None


@pytest.mark.parametrize(
    ("thumbs", "pictures", "down", "params"),
    [
        (["first.jpg"], [], set(), {"check": "1"}),
        ([], [STAGE], set(), {"check": "1"}),
        ([], [], set(), {"check": "1"}),
        ([], [], {artist_choices.FANART}, {"check": "1"}),
        (["first.jpg"], [], set(), {}),
    ],
    ids=["on fanart.tv", "only on Commons", "nowhere", "fanart.tv down", "before asking"],
)
def test_an_image_can_be_added_on_fanart_tv_whatever_there_is(
    carol, thumbs, pictures, down, params
):
    """None of those there may be any good, and one that's only on Commons is
    missing from fanart.tv for everyone else."""
    carol.thumbs, carol.pictures, carol.down = thumbs, pictures, down
    link = one(carol.section(**params), 'a[href^="https://fanart.tv/"]')
    assert link["href"] == f"https://fanart.tv/artist/{CAROL}/"
    assert text(link) == "Add on fanart.tv ↗"


@pytest.mark.parametrize(
    ("down", "said"),
    [
        ({artist_choices.FANART}, "Couldn't read fanart.tv Try again"),
        (
            {artist_choices.FANART, artist_choices.COMMONS},
            "Couldn't read fanart.tv or Wikimedia Commons Try again",
        ),
    ],
)
def test_a_service_that_cant_be_read_is_never_no_images(carol, down, said):
    carol.down = down
    section = carol.section(check="1")
    none = section.select_one(".art-pick__none")
    assert text(none) == said
    retry = none.button
    assert (retry["type"], retry["name"], retry["value"]) == ("submit", "reread", "1")


def test_what_one_service_has_is_offered_while_the_other_cant_be_read(carol):
    carol.down = {artist_choices.COMMONS}
    section = carol.section(check="1")
    assert len(offered(section)) == 3
    assert "Couldn't read Wikimedia Commons just now." in text(section)


def test_musicbrainz_that_cant_be_read_is_said_too(carol):
    """What it links says which Commons images are the artist's."""
    carol.lookup.side_effect = mb_lookup.MBError("503")
    section = carol.section(check="1")
    assert len(offered(section)) == 3
    assert carol.asked == [artist_choices.FANART]
    assert "Couldn't read MusicBrainz just now." in text(section)


# The images themselves.


def test_an_image_is_served_and_revalidated(carol):
    served = carol.client.get(f"{URL}/{id_of('second.jpg')}")
    assert (served.content, served.headers["content-type"]) == (SECOND, "image/jpeg")
    etag = served.headers["etag"]
    again = carol.client.get(f"{URL}/{id_of('second.jpg')}", headers={"If-None-Match": etag})
    assert again.status_code == 304


def test_only_an_image_listed_for_this_artist_is_fetched(carol):
    assert carol.client.get(f"{URL}/{id_of('someone-elses.jpg')}").status_code == 404
    assert carol.client.get(f"{URL}/{id_of('someone-elses.jpg')}/facts").status_code == 404


def test_an_image_that_cant_be_fetched_is_an_error_and_its_facts_say_so(carol):
    carol.serves.clear()
    assert carol.client.get(f"{URL}/{id_of('first.jpg')}").status_code == 502
    facts = carol.client.get(f"{URL}/{id_of('first.jpg')}/facts")
    assert text(BeautifulSoup(facts.text, "html.parser")) == "couldn't be fetched"


#: Her NFO once it gives an address for her image (#1433). Until then the image
#: she has can be used again, for its address (test_artist_image_address.py).
ADDRESSED = NFO.replace("</artist>", "<thumb>https://a/1.jpg</thumb></artist>")


def test_an_images_facts_say_whether_the_artist_has_it(carol):
    (carol.folder / "artist.nfo").write_text(ADDRESSED)

    def facts(showing):
        response = carol.client.get(
            f"{URL}/{id_of('first.jpg')}/facts", params={"showing": showing}
        )
        return BeautifulSoup(response.text, "html.parser").span

    assert facts(images.digest(FIRST)).has_attr("data-current")
    other = facts(images.digest(MINE))
    assert not other.has_attr("data-current")
    assert text(other).startswith("400×400 · JPEG")


# Use, and Apply.


def test_use_shows_what_applying_would_do_and_writes_nothing(carol):
    (carol.folder / "artist.jpg").write_bytes(MINE)
    section = carol.pick("first.jpg")
    assert now(section).startswith("artist.jpg")
    assert after(section).startswith("fanart.tv 400×400 · JPEG")
    assert carol.files == {"artist.jpg": MINE}
    assert carol.outcomes() == []

    # The picker's other presses keep it, until × takes it back.
    use = id_of("first.jpg")
    kept = carol.section(use=use, candidate=id_of("second.jpg"), reread="1")
    assert after(kept).startswith("fanart.tv")
    checked = kept.select_one('input[name="candidate"][checked]')
    assert checked["value"] == id_of("second.jpg")
    dropped = carol.section(use=use, candidate=id_of("second.jpg"), drop="image")
    assert dropped.select_one(".artwork-apply") is None


def test_the_image_the_artist_has_cant_be_used_again(carol):
    (carol.folder / "artist.nfo").write_text(ADDRESSED)
    (carol.folder / "artist.jpg").write_bytes(FIRST)
    section = carol.pick("first.jpg")
    assert section.select_one(".artwork-apply") is None
    assert notice(section) == ""


def test_an_image_that_cant_be_fetched_isnt_used(carol):
    del carol.serves[address("first.jpg")]
    section = carol.pick("first.jpg")
    assert notice(section) == "Couldn't fetch that image from fanart.tv."
    assert section.select_one(".artwork-apply") is None


def test_an_image_no_longer_listed_isnt_used(carol):
    section = carol.section(use=id_of("gone.jpg"))
    assert notice(section) == "That image isn't listed any more."
    assert section.select_one(".artwork-apply") is None


def test_apply_puts_the_image_in_a_folder_without_one(carol):
    response = carol.apply(carol.pick("second.jpg"))
    assert carol.files == {"artist.jpg": SECOND}
    status = json.loads(response.headers["HX-Trigger"])["harmonist-status"]
    assert (status["verb"], status["details"], status["level"]) == (
        "Image added",
        "artist.jpg from fanart.tv",
        Level.INFO,
    )
    assert carol.outcomes() == ["Image added — artist.jpg from fanart.tv"]
    # The answer is the section as it is now, showing the image it was showing.
    section = BeautifulSoup(response.text, "html.parser")
    assert "from fanart.tv" in now(section)
    assert section.select_one(".artwork-apply") is None
    assert one(section, 'input[name="candidate"][checked]')["value"] == id_of("second.jpg")
    # And the page credits it as one filled in is.
    page = BeautifulSoup(carol.page().text, "html.parser")
    assert text(page.select_one("#artist-picture-credit")) == "From fanart.tv ↗"
    # The NFO gives its address, and is otherwise as it was.
    nfo = (carol.folder / "artist.nfo").read_text()
    added = f"\n    <thumb>{address('second.jpg')}</thumb>"
    assert nfo == NFO.replace("</artist>", f"{added}</artist>")


def test_undo_puts_back_the_image_apply_replaced_and_can_itself_be_undone(carol):
    (carol.folder / "artist.jpg").write_bytes(MINE)
    carol.apply(carol.pick("first.jpg"))
    assert carol.files == {"artist.jpg": FIRST}

    page = BeautifulSoup(carol.page().text, "html.parser")
    button = one(page, '.album-history button[aria-label^="Undo"]')
    assert text(button) == "Undo image change"
    assert button["title"] == "Put back the image this artist had before this write"
    assert "artist.jpg replaced" in text(page.select_one(".album-history"))

    assert carol.undo()["verb"] == "Image put back"
    assert carol.files == {"artist.jpg": MINE}
    carol.undo()
    assert carol.files == {"artist.jpg": FIRST}
    assert [m.partition(" — ")[0] for m in carol.outcomes()] == [
        "Image put back",
        "Image put back",
        "Image replaced",
    ]


def test_an_image_of_another_type_takes_the_place_of_the_old_file(carol):
    """`artist.png` beside an `artist.jpg` would leave players to choose."""
    (carol.folder / "artist.jpg").write_bytes(MINE)
    section = carol.pick("third.png")
    assert after(section).endswith("as artist.png")
    carol.apply(section)
    assert carol.files == {"artist.png": PNG}
    history = text(BeautifulSoup(carol.page().text, "html.parser").select_one(".album-history"))
    assert "artist.jpg" in history and "artist.png" in history
    carol.undo()
    assert carol.files == {"artist.jpg": MINE}


@pytest.mark.parametrize("hers", [True, False], ids=["with her albums", "without"])
def test_an_image_under_a_name_harmonist_doesnt_write_is_left_beside_the_new_one(carol, hers):
    """`folder.jpg` is the artist's where the folder holds their albums."""
    if hers:
        make_album(carol.folder, "Album", RELEASE.replace("3", "9"), ["Carol"], [CAROL])
        carol.client.app.state.scan_runner.refresh_now()
    (carol.folder / "folder.jpg").write_bytes(MINE)
    section = carol.pick("first.jpg")
    if hers:
        assert now(section).startswith("folder.jpg") and after(section).endswith("as artist.jpg")
    else:
        assert now(section) == "none artist.jpg not in the folder"
    carol.apply(section)
    assert carol.files == {"artist.jpg": FIRST, "folder.jpg": MINE}
    # It's the one shown from now on.
    assert carol.client.get(f"/artist/{CAROL}/image").content == FIRST
    carol.undo()
    assert carol.files == {"folder.jpg": MINE}


def test_applying_the_same_image_twice_writes_and_records_it_once(carol):
    section = carol.pick("first.jpg")
    carol.apply(section)
    recorded = activity_store.artist_history(CAROL)
    again = carol.apply(section, showing=images.digest(FIRST))
    assert again.status_code == 200 and "HX-Trigger" not in again.headers
    assert activity_store.artist_history(CAROL) == recorded


@pytest.mark.parametrize("before", [MINE, None], ids=["replaced", "added"])
def test_an_image_changed_since_the_page_showed_it_is_left_alone(carol, before):
    """The choice was between the images the page showed, so it's shown again."""
    if before is not None:
        (carol.folder / "artist.jpg").write_bytes(before)
    section = carol.pick("first.jpg")
    (carol.folder / "artist.jpg").write_bytes(SECOND)
    response = carol.apply(section)
    assert carol.files == {"artist.jpg": SECOND}
    assert carol.outcomes() == []
    shown = BeautifulSoup(response.text, "html.parser")
    assert "nothing was written" in notice(shown)
    # Still chosen, and the next Apply is about the image there is now.
    carol.apply(shown)
    assert carol.files == {"artist.jpg": FIRST}


def test_an_image_the_service_has_since_changed_is_shown_before_its_written(carol):
    section = carol.pick("first.jpg")
    carol.serves[address("first.jpg")] = SECOND
    response = carol.apply(section)
    assert carol.files == {}
    shown = BeautifulSoup(response.text, "html.parser")
    assert "nothing was written" in notice(shown)
    carol.apply(shown)
    assert carol.files == {"artist.jpg": SECOND}


def test_an_image_whose_copy_cant_be_kept_is_not_replaced(carol, monkeypatch):
    (carol.folder / "artist.jpg").write_bytes(MINE)
    section = carol.pick("first.jpg")
    monkeypatch.setattr(artwork_store, "keep_all", lambda _images: frozenset())
    response = carol.apply(section)
    assert carol.files == {"artist.jpg": MINE}
    assert carol.outcomes() == []
    assert notice(BeautifulSoup(response.text, "html.parser")) == (
        "Nothing was written: couldn't keep a copy of artist.jpg."
    )


def test_an_nfo_given_to_another_artist_since_gets_no_image(carol):
    section = carol.pick("first.jpg")
    # The scan hasn't read it again, so the page still has it as Carol's.
    inventory = carol.client.app.state.scan_runner.scan_nfos_now()
    (carol.folder / "artist.nfo").write_text(NFO.replace(CAROL, ALICE))

    async def stale(_io):
        return inventory

    carol.client.app.state.scan_runner.nfo_inventory_async = stale
    response = carol.apply(section)
    assert carol.files == {}
    assert "Nothing was written" in notice(BeautifulSoup(response.text, "html.parser"))


def test_an_image_that_cant_be_read_isnt_offered_a_replacement(carol, monkeypatch):
    """What would be replaced couldn't be shown, nor a copy of it kept."""
    (carol.folder / "artist.jpg").write_bytes(MINE)
    monkeypatch.setattr(formats.EmbeddedArt, "of", Mock(side_effect=OSError("I/O error")))
    section = carol.section()
    assert "couldn't read the artist's image" in notice(section)
    assert section.select_one(".art-compare") is None


def test_an_image_that_cant_be_written_leaves_the_old_one(carol, monkeypatch):
    (carol.folder / "artist.png").write_bytes(PNG)
    section = carol.pick("first.jpg")
    monkeypatch.setattr(nfo_history, "_put", Mock(side_effect=OSError(28, "No space left")))
    response = carol.apply(section)
    assert carol.files == {"artist.png": PNG}
    assert carol.outcomes() == []
    assert "Nothing was written" in notice(BeautifulSoup(response.text, "html.parser"))
    # A write cut short leaves what it was about to do, and which copy to look
    # for: this is written before the folder is touched.
    (intent,) = [
        e.message
        for e in activity_store.artist_history(CAROL)
        if e.message.startswith(nfo_history.REPLACE_EVENT)
    ]
    assert f"replaces=artist.png@{images.digest(PNG)}" in intent
    assert f"writes=artist.jpg@{images.digest(FIRST)}" in intent


def test_undo_puts_back_every_image_or_none(carol):
    """Two made way for the one chosen, and there's only room for one of them
    when they're put back. A lone `artist.png` would be neither what was there
    nor what the page says, and would keep Undo from being tried again."""
    (carol.folder / "artist.jpg").write_bytes(MINE)
    (carol.folder / "artist.png").write_bytes(PNG)
    carol.apply(carol.pick("first.jpg"))
    assert carol.files == {"artist.jpg": FIRST}

    in_the_way = nfo_writer.temporary_for(carol.folder / "artist.jpg")
    in_the_way.mkdir()
    assert carol.undo()["verb"] == "Couldn't undo"
    assert carol.files == {"artist.jpg": FIRST}

    in_the_way.rmdir()
    assert carol.undo()["verb"] == "Image put back"
    assert carol.files == {"artist.jpg": MINE, "artist.png": PNG}


def test_an_old_file_that_cant_be_removed_is_said_and_recorded(carol, monkeypatch):
    """The new image is in the folder by then, so the write is recorded, with
    what went wrong beside it."""
    (carol.folder / "artist.png").write_bytes(PNG)
    section = carol.pick("first.jpg")
    unlink = Path.unlink

    def refuse(path, *args, **kwargs):
        if path.name == "artist.png":
            raise PermissionError(13, "Permission denied")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", refuse)
    status = json.loads(carol.apply(section).headers["HX-Trigger"])["harmonist-status"]
    assert carol.files == {"artist.jpg": FIRST, "artist.png": PNG}
    assert status["level"] == Level.WARNING
    assert status["details"] == (
        "artist.jpg from fanart.tv; couldn't remove artist.png: Permission denied"
    )


# What is kept, and Undo without it.


def replaced(carol) -> str:
    """Replace the artist's own image, and return its digest."""
    (carol.folder / "artist.jpg").write_bytes(MINE)
    carol.apply(carol.pick("first.jpg"))
    return images.digest(MINE)


def test_the_image_replaced_is_kept_as_an_albums_artwork_is(carol):
    digest = replaced(carol)
    copy = artwork_store.path_for(digest)
    assert copy is not None and copy.read_bytes() == MINE
    # Within the number of changes each artist may undo, so the size limit
    # doesn't take it before copies that nothing promises.
    assert digest in artwork_store.protected_digests()


def test_undo_isnt_offered_once_the_copy_is_gone(carol):
    copy = artwork_store.path_for(replaced(carol))
    assert copy is not None
    copy.unlink()
    assert not carol.newest_write().undoable
    # And one asked for from a page drawn before that takes nothing away.
    assert carol.undo()["verb"] == "Couldn't undo"
    assert carol.files == {"artist.jpg": FIRST}


def test_undo_leaves_an_image_put_since_where_the_old_one_goes(carol):
    """`artist.jpg` made way for an `artist.png`, and someone has since added
    an `artist.jpg` of their own."""
    (carol.folder / "artist.jpg").write_bytes(MINE)
    carol.apply(carol.pick("third.png"))
    (carol.folder / "artist.jpg").write_bytes(SECOND)
    carol.undo()
    assert carol.files == {"artist.jpg": SECOND, "artist.png": PNG}


def test_undo_never_writes_where_a_damaged_record_points(carol):
    """Only names an artist's image goes by are put back, never a path."""
    replaced(carol)
    event_id = carol.newest_write().event_id
    outside = carol.folder.parent / "outside.jpg"
    store = activity_store._ensure()
    (stored,) = store.execute(
        "SELECT picture FROM nfo_changes WHERE event_id = ?", (event_id,)
    ).fetchone()
    picture = json.loads(stored)
    picture["replaced"][0]["file"] = "../outside.jpg"
    store.execute(
        "UPDATE nfo_changes SET picture = ? WHERE event_id = ?", (json.dumps(picture), event_id)
    )
    store.commit()
    carol.undo()
    assert not outside.exists()


def test_undo_leaves_an_image_changed_since_alone(carol):
    """One from Commons, which has no address in the NFO to put back."""
    carol.pictures = [STAGE]
    carol.serves[STAGE.url] = FIRST
    (carol.folder / "artist.jpg").write_bytes(MINE)
    carol.apply(carol.pick("stage"))
    (carol.folder / "artist.jpg").write_bytes(SECOND)
    status = carol.undo()
    assert (status["verb"], status["details"]) == (
        "Nothing to undo",
        "the image has changed since that write",
    )
    assert carol.files == {"artist.jpg": SECOND}
