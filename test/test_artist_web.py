"""Artist routes consume local snapshots and NFOs without network enrichment."""

import os
import shutil
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
from mutagen.mp4 import MP4

from harmonist import (
    activity_store,
    artist_fill,
    fanart_tv,
    formats,
    live_counts,
    mb_cache,
    mb_lookup,
    scanner,
    sidecar,
    wikimedia,
)
from harmonist.config import Config, PathsConfig
from harmonist.formats.m4a import ATOM_ALBUM_ARTISTS, ATOM_MB_ALBUM_ARTIST_ID
from harmonist.formats.types import TagSet
from harmonist.models import Sidecar
from harmonist.web.main import _local_stamp, create_app

ALICE = "11111111-1111-4111-8111-111111111111"
BOB = "22222222-2222-4222-8222-222222222222"
RELEASE = "33333333-3333-4333-8333-333333333333"
SOLO = "44444444-4444-4444-8444-444444444444"


def make_album(root, directory, release, names, ids, *, confirmed=True):
    folder = root / directory
    folder.mkdir(parents=True)
    path = folder / "01.m4a"
    shutil.copy(Path(__file__).parent / "fixtures" / "sine.m4a", path)
    formats.write_tags(
        path,
        TagSet(
            mb_album_id=release,
            album=directory,
            album_artist=" & ".join(names),
            album_artists=names,
            mb_album_artist_ids=ids,
            title="Song",
            artist="Guest",
            track_num=1,
            track_total=1,
            disc_num=1,
            disc_total=1,
        ),
        None,
    )
    if confirmed:
        sidecar.write(folder, Sidecar(mb_release_id=release))
    return folder


@pytest.fixture
def artist_client(tmp_path, monkeypatch):
    music = tmp_path / "music"
    info = music / "ArtistInfo"
    cfg = Config(paths=PathsConfig(music_dir=music, config_dir=tmp_path / "config"))
    cfg.paths.config_dir.mkdir()
    make_album(music, "Together", RELEASE, ["Alice", "Bob"], [ALICE, BOB])
    make_album(music, "Solo", SOLO, ["Alice"], [ALICE])
    make_album(
        music,
        "Inbox only",
        "55555555-5555-4555-8555-555555555555",
        ["Pending"],
        [SOLO],
        confirmed=False,
    )
    folder = info / "Different directory name"
    folder.mkdir(parents=True)
    (folder / "artist.nfo").write_text(
        f"<artist><name>Alice</name><musicbrainzartistid>{ALICE}</musicbrainzartistid>"
        "<biography>&lt;script&gt;biography&lt;/script&gt;</biography><born>1980</born></artist>"
    )
    network = Mock(side_effect=AssertionError("Artist browsing must stay offline"))
    monkeypatch.setattr(mb_lookup, "fetch_release", network)

    # These route fixtures exercise the same answer/error on the sync finder
    # and async writing paths. Native transport cancellation has its own tests.
    async def artist_answer(mbid):
        return mb_lookup.fetch_artist(mbid)

    monkeypatch.setattr(mb_lookup, "fetch_artist_async", artist_answer)
    from harmonist import mb_search

    async def artist_search(name, limit=10):
        return mb_search.search_artists(name)

    monkeypatch.setattr(mb_search, "search_artists_async", artist_search)
    # Identifying an artist looks for a picture where the folder has none
    # (#1020). Neither fanart.tv nor Commons has one unless a test says so,
    # and neither is ever really asked.
    monkeypatch.setattr(fanart_tv, "artist_thumb", AsyncMock(return_value=None))
    monkeypatch.setattr(wikimedia, "picture", AsyncMock(return_value=None))
    monkeypatch.setattr(artist_fill, "download_picture", network)
    return TestClient(create_app(cfg), headers={"HX-Request": "true"}), cfg, network


def test_list_and_artist_page_are_offline_and_share_the_album_tiles(artist_client):
    client, _cfg, network = artist_client
    response = client.get("/?tab=artists")
    assert response.status_code == 200
    assert [a.name for a in response.context["artists_view"]["rows"]] == ["Alice", "Bob"]
    assert response.url.path == "/artists"
    assert (
        BeautifulSoup(response.text, "html.parser").select_one(
            'a[href="/artists"][aria-current="page"]'
        )
        is not None
    )
    assert (
        BeautifulSoup(response.text, "html.parser").select_one("#artists-count").get_text() == "2"
    )
    detail = client.get(f"/artist/{ALICE}?artist_q=Alice&artist_page=2")
    assert detail.status_code == 200
    assert {a.id for a in detail.context["rows"]} == {RELEASE, SOLO}
    # A biography is read as HTML, as players read it (#1018): its markup is
    # left out and its text shown, never put into the page.
    bio = BeautifulSoup(detail.text, "html.parser").select_one(".artist-bio__text")
    assert bio is not None and bio.get_text() == "biography" and bio.find() is None
    assert "<script>biography</script>" not in detail.text
    assert f"https://musicbrainz.org/artist/{ALICE}" in detail.text
    assert f"/album/{RELEASE}?from_artist={ALICE}" in detail.text
    bob = client.get(f"/artist/{BOB}")
    assert {a.id for a in bob.context["rows"]} == {RELEASE}
    assert client.get("/artist/unknown").status_code == 404
    assert client.get(f"/artist/{BOB}/image").status_code == 404
    network.assert_not_called()


def test_artist_page_shows_nfo_facts_and_title(artist_client):
    client, cfg, network = artist_client
    nfo = cfg.paths.music_dir / "ArtistInfo" / "Different directory name" / "artist.nfo"
    nfo.write_text(
        nfo.read_text().replace(
            "</artist>",
            "<disambiguation>singer</disambiguation><genre>Rock</genre>"
            "<sortname>Alice NFO</sortname></artist>",
        )
    )
    soup = BeautifulSoup(client.get(f"/artist/{ALICE}").text, "html.parser")
    assert soup.title is not None and "Alice" in soup.title.get_text()
    panel = soup.select_one("#artist-identity")
    assert panel is not None
    info = soup.select_one("#artist-info").get_text()
    assert "singer" in info
    assert "Rock" in info
    assert "Alice NFO" in info
    assert "artist.nfo" in panel.get_text()
    assert panel.select_one(f'a[href="https://musicbrainz.org/artist/{ALICE}"]') is not None
    network.assert_not_called()


def test_artist_identity_names_the_nfo_and_musicbrainz_separately_without_network(
    artist_client, monkeypatch
):
    client, cfg, network = artist_client
    nfo = cfg.paths.music_dir / "ArtistInfo" / "Different directory name" / "artist.nfo"
    nfo.write_text(
        nfo.read_text()
        .replace("<name>Alice</name>", "<name>Local Alice</name>")
        .replace("</artist>", "<disambiguation>local singer</disambiguation></artist>")
    )
    before = nfo.read_bytes(), nfo.stat().st_mtime_ns
    release = {
        "artist-credit": [
            {"artist": {"id": BOB, "disambiguation": "wrong artist"}},
            " & ",
            {
                "name": "Credited alias",
                "artist": {
                    "id": ALICE,
                    "name": "Canonical Alice",
                    "disambiguation": "British singer",
                },
            },
        ]
    }
    activity_store.store_release(
        RELEASE, mb_cache._key(mb_lookup.RELEASE_INCLUDES), {"id": RELEASE, **release}
    )
    monkeypatch.setattr(
        mb_cache,
        "stored_release",
        Mock(side_effect=AssertionError("artist naming must await cache reads")),
    )
    response = client.get(f"/artist/{ALICE}")
    soup = BeautifulSoup(response.text, "html.parser")
    panel = soup.select_one("#artist-identity")
    assert panel is not None
    # No other artist here is called Local Alice, so the heading needs no
    # disambiguation (#982); the NFO's own is one of its facts further down.
    assert panel.h1.get_text(" ", strip=True) == "Local Alice"
    assert soup.title.get_text() == "Local Alice — Harmonist"
    link = panel.select_one(f'a[href="https://musicbrainz.org/artist/{ALICE}"]')
    assert link.get_text(" ", strip=True) == "Canonical Alice (British singer) ↗"
    mb_disambiguation = link.span
    assert mb_disambiguation is not None
    assert "text-muted" in mb_disambiguation["class"]
    assert "wrong artist" not in panel.get_text()
    assert "local singer" in soup.select_one("#artist-info").get_text()
    assert (nfo.read_bytes(), nfo.stat().st_mtime_ns) == before
    network.assert_not_called()


def _fields(section):
    """A section's label/value rows, keyed in the order the page lists them."""
    return {
        dt.get_text(): dt.find_next_sibling("dd").get_text(" ", strip=True)
        for dt in section.select(".album-identity__fields dt")
    }


def test_the_panel_holds_identity_and_artist_info_holds_what_the_nfo_says(artist_client):
    client, cfg, network = artist_client
    tagged = make_album(
        cfg.paths.music_dir,
        "Earlier credit",
        "00000000-0000-4000-8000-000000000001",
        ["Alice"],
        [ALICE],
    )
    tags = MP4(tagged / "01.m4a")
    tags["soaa"] = ["Tagged sort"]
    tags.save()
    nfo = cfg.paths.music_dir / "ArtistInfo" / "Different directory name" / "artist.nfo"
    nfo.write_text(
        nfo.read_text().replace(
            "</artist>",
            "<sortname>Local sort</sortname><genre>Rock</genre><style>Indie</style>"
            "<mood>Calm</mood><instruments>Voice</instruments><died>2016</died></artist>",
        )
    )
    stamp = datetime(2020, 1, 2, 3, 4, 5, tzinfo=UTC)
    os.utime(nfo, (stamp.timestamp(), stamp.timestamp()))
    response = client.get(f"/artist/{ALICE}")
    soup = BeautifulSoup(response.text, "html.parser")
    panel = soup.select_one("#artist-identity")
    assert _fields(panel) == {
        # Nothing from MusicBrainz is stored, so it has the artist's own name.
        "MB artist": "Alice ↗",
        "Path": "ArtistInfo/Different directory name/artist.nfo",
        # Identified with no picture, and not read since pictures were looked
        # up, so nothing says why (#1020).
        "Image": "None",
    }
    dates = panel.select_one(".album-identity__dates")
    assert dates.dt.get_text() == "Modified"
    modified = dates.dd
    assert modified is not None
    assert modified["title"] == _local_stamp(stamp)
    assert modified.get_text() != modified["title"]
    assert response.context["nfo_modified"] == stamp
    info = soup.select_one("#artist-info")
    assert _fields(info) == {
        "Sort name": "Local sort",
        "Lived": "1980 – 2016",
        "Genres": "Rock",
        "Style": "Indie",
        "Mood": "Calm",
        "Instruments": "Voice",
        # A row like the others (#1025); this biography is the file's own, so
        # nothing is said beside it.
        "Biography": "",
    }
    text = info.select_one("#artist-biography .artist-bio__text")
    assert text is not None and text.get_text(strip=True)
    # All but the update's section, which hides itself with nothing in it (#1185).
    sections = soup.select("#artist-detail > section:not(#artist-findings)")
    names = [s.find(["h1", "h2"]).get_text(" ", strip=True) for s in sections]
    assert names[:-1] == ["Alice", "Navidrome artist artwork", "Artist info", "Image", "Albums 3"]
    assert names[-1].startswith("History")
    for section in sections:
        assert "border" in section["class"]
    picture = nfo.with_name("artist.png")
    picture.write_bytes(b"local image")
    again = client.get(f"/artist/{ALICE}")
    assert again.context["nfo_modified"] == stamp
    network.assert_not_called()


@pytest.mark.parametrize("profile_state", ["nameless", "absent", "conflict"])
def test_artist_identity_without_a_unique_nfo_name_keeps_tag_identity(artist_client, profile_state):
    client, cfg, network = artist_client
    nfo = cfg.paths.music_dir / "ArtistInfo" / "Different directory name" / "artist.nfo"
    if profile_state == "nameless":
        nfo.write_text(nfo.read_text().replace("<name>Alice</name>", ""))
    elif profile_state == "absent":
        nfo.unlink()
        # A sort name in the tags of the album that names the artist: it is
        # that album's credit, shown on the album, and no fact about the artist.
        first = make_album(
            cfg.paths.music_dir,
            "Earlier credit",
            "00000000-0000-4000-8000-000000000001",
            ["Alice"],
            [ALICE],
        )
        tags = MP4(first / "01.m4a")
        tags["soaa"] = ["Tagged sort"]
        tags.save()
    else:
        other = cfg.paths.music_dir / "Duplicate with áccents" / "artist.nfo"
        other.parent.mkdir()
        other.write_bytes(nfo.read_bytes())
    soup = BeautifulSoup(client.get(f"/artist/{ALICE}").text, "html.parser")
    panel = soup.select_one("#artist-identity")
    assert panel.h1.get_text(" ", strip=True) == "Alice"
    link = panel.select_one(f'a[href="https://musicbrainz.org/artist/{ALICE}"]')
    assert link is not None
    assert link.get_text(" ", strip=True) == "Alice ↗"
    assert link["title"] == "View this artist on MusicBrainz"
    if profile_state == "conflict":
        paths = panel.select_one('[aria-label="Conflicting NFO files"]')
        assert {li.span.get_text(strip=True) for li in paths.select("li")} == {
            "ArtistInfo/Different directory name/artist.nfo",
            "Duplicate with áccents/artist.nfo",
        }
        assert panel.select_one('[role="alert"]') is not None
    if profile_state == "nameless":
        assert list(_fields(panel)) == ["MB artist", "Path", "Image"]
        assert _fields(soup.select_one("#artist-info")) == {"Born": "1980", "Biography": ""}
    else:
        # Nothing to read the artist's details from: one file, or none, has to
        # be chosen first. What the tags hold is on each album's own page.
        # Without one, the panel has where to create it (#1181).
        absent = ["NFO"] if profile_state == "absent" else []
        assert list(_fields(panel)) == ["MB artist", *absent]
        assert panel.select_one(".album-identity__dates") is None
        assert soup.select_one("#artist-info") is None
    network.assert_not_called()


@pytest.mark.parametrize(
    ("release", "answer", "named"),
    [
        (None, None, "Alice ↗"),
        ("Alice B.", None, "Alice B. (from a release) ↗"),
        (None, "Alice C.", "Alice C. (from the artist) ↗"),
        # The artist's own answer is the one the page reads again.
        ("Alice B.", "Alice C.", "Alice C. (from the artist) ↗"),
    ],
)
def test_the_musicbrainz_link_has_the_artists_name_and_never_the_id(
    artist_client, release, answer, named
):
    """MusicBrainz's name from whatever has been stored, beside the NFO's in
    the heading so that the two differing shows, and the library's name for
    the artist where nothing has."""
    client, _cfg, network = artist_client
    if release:
        credited = {"id": ALICE, "name": release, "disambiguation": "from a release"}
        activity_store.store_release(
            SOLO,
            mb_cache._key(mb_lookup.RELEASE_INCLUDES),
            {"id": SOLO, "artist-credit": [{"name": "A.", "artist": credited}]},
        )
    if answer:
        activity_store.store_artist(
            ALICE, {"id": ALICE, "name": answer, "disambiguation": "from the artist"}
        )
    soup = BeautifulSoup(client.get(f"/artist/{ALICE}").text, "html.parser")
    panel = soup.select_one("#artist-identity")
    assert panel.h1.get_text(" ", strip=True) == "Alice"
    link = panel.select_one(f'a[href="https://musicbrainz.org/artist/{ALICE}"]')
    assert link is not None
    assert link.get_text(" ", strip=True) == named
    assert link["title"] == "View this artist on MusicBrainz"
    network.assert_not_called()


def test_artist_view_preference_requires_an_explicit_choice_and_urls_override_it(artist_client):
    client, _cfg, network = artist_client
    first = client.get("/artists")
    assert first.context["artists_view"]["view"] == "list"
    assert "harmonist-artists-view" not in client.cookies
    explicit_url = client.get("/artists?view=cards")
    assert explicit_url.context["artists_view"]["view"] == "cards"
    assert "harmonist-artists-view" not in client.cookies
    choice = client.get("/artists?view=cards&remember_view=true", follow_redirects=False)
    assert choice.status_code == 303
    assert "remember_view" not in choice.headers["location"]
    assert client.cookies["harmonist-artists-view"] == "cards"
    assert "HttpOnly" in choice.headers["set-cookie"]
    assert client.get("/artists").context["artists_view"]["view"] == "cards"
    assert client.get("/artists?view=list").context["artists_view"]["view"] == "list"
    assert client.cookies["harmonist-artists-view"] == "cards"
    invalid = client.get("/artists?view=invalid&remember_view=true")
    assert invalid.context["artists_view"]["view"] == "cards"
    assert "set-cookie" not in invalid.headers
    network.assert_not_called()


def test_artist_view_survives_filters_and_artist_album_navigation(artist_client):
    from urllib.parse import parse_qs, urlsplit

    client, _cfg, network = artist_client
    view = client.get("/artists?view=cards&artist_q=Alice&nfo=with").context["artists_view"]
    assert parse_qs(urlsplit(view["clear_url"]).query)["view"] == ["cards"]
    assert parse_qs(urlsplit(view["view_urls"]["list"]).query)["nfo"] == ["with"]
    detail = client.get(view["detail_urls"][ALICE])
    assert parse_qs(urlsplit(detail.context["artist_back_url"]).query)["view"] == ["cards"]
    album_link = BeautifulSoup(detail.text, "html.parser").select_one('#library-grid a[id^="lib-"]')
    assert album_link is not None
    album = client.get(str(album_link["href"]))
    back = client.get(album.context["artist_back_url"])
    assert parse_qs(urlsplit(back.context["artist_back_url"]).query)["view"] == ["cards"]
    network.assert_not_called()


@pytest.mark.parametrize("view", ["list", "cards"])
def test_optional_artist_metadata_does_not_show_warning_badges(artist_client, view):
    client, _cfg, network = artist_client
    response = client.get(f"/artists?view={view}")
    soup = BeautifulSoup(response.text, "html.parser")
    for artist_id in (ALICE, BOB):
        card = soup.select_one(f'a.artist-card[href^="/artist/{artist_id}"]')
        assert card is not None
        assert not card.select(".album-warning__badge")
    assert soup.select_one('[aria-label="Artist filters"]') is not None
    network.assert_not_called()


def test_artist_badges_distinguish_conflicts_and_unavailable_inventory(artist_client, monkeypatch):
    from harmonist import artist_nfo

    client, cfg, network = artist_client
    normal = client.get("/artists").context["artists_view"]
    assert normal["badges"][BOB] == ()
    nfo = cfg.paths.music_dir / "Duplicate" / "artist.nfo"
    nfo.parent.mkdir()
    nfo.write_text(f"<artist><musicbrainzartistid>{ALICE}</musicbrainzartistid></artist>")
    conflicted = client.get("/artists").context["artists_view"]
    assert conflicted["badges"][ALICE] == ("NFO conflict",)
    for unavailable in (
        artist_nfo.Inventory(walk_errors=("walk failed",)),
        artist_nfo.Inventory(errors=("read failed",)),
    ):
        monkeypatch.setattr(
            client.app.state.scan_runner, "scan_nfos_now", lambda value=unavailable: value
        )
        unknown = client.get("/artists").context["artists_view"]
        assert unknown["badges"][BOB] == ()
    network.assert_not_called()


def test_album_review_redirect_keeps_the_artist_view():
    from starlette.requests import Request

    from harmonist.web.main import _album_location

    request = Request(
        {
            "type": "http",
            "headers": [
                (
                    b"hx-current-url",
                    b"http://localhost/album/old?from_artist=artist&artist_view=cards&artist_q=Alice",
                )
            ],
        }
    )
    assert "artist_view=cards" in _album_location(request, "new")


def test_search_refresh_and_nfo_errors_recover_without_hiding_albums(artist_client):
    client, cfg, network = artist_client
    found = client.get(
        "/artists?artist_q=bOb&artist_page=999", headers={"X-Harmonist-Push-Url": "1"}
    )
    assert [a.name for a in found.context["artists_view"]["rows"]] == ["Bob"]
    assert found.context["artists_view"]["page"] == 1
    assert BeautifulSoup(found.text, "html.parser").select_one("#artists-count").get_text() == "2"
    assert "artist_q=bOb" in found.headers["HX-Push-Url"]
    path = cfg.paths.music_dir / "ArtistInfo" / "Different directory name" / "artist.nfo"
    original = path.read_bytes()
    path.write_text("<artist>")
    broken = client.get(f"/artist/{ALICE}")
    assert broken.context["nfo"].errors
    assert len(broken.context["rows"]) == 2
    path.write_bytes(original)
    assert client.get(f"/artist/{ALICE}").context["nfo"].profile is not None
    network.assert_not_called()


def add_unidentified_tracks(folder):
    for i in (2, 3):
        path = folder / f"{i:02d}.m4a"
        shutil.copy(folder / "01.m4a", path)
        audio = MP4(path)
        del audio[ATOM_ALBUM_ARTISTS]
        del audio[ATOM_MB_ALBUM_ARTIST_ID]
        audio.save()


def test_tracks_without_artist_ids_do_not_split_an_identified_artist(artist_client):
    client, cfg, network = artist_client
    add_unidentified_tracks(cfg.paths.music_dir / "Solo")
    before = {p: p.read_bytes() for p in cfg.paths.music_dir.rglob("*") if p.is_file()}
    response = client.get("/artists?artist_q=Alice")
    rows = response.context["artists_view"]["rows"]
    assert [(a.key, len(a.albums)) for a in rows] == [(ALICE, 2)]
    detail = client.get(f"/artist/{ALICE}")
    assert {a.id for a in detail.context["rows"]} == {RELEASE, SOLO}
    assert {p: p.read_bytes() for p in before} == before
    network.assert_not_called()


def test_nfo_paths_belong_to_the_artist_with_the_embedded_id(artist_client):
    client, cfg, _network = artist_client
    path = cfg.paths.music_dir / "ArtistInfo" / "Different directory name" / "artist.nfo"
    path.write_text(
        f"<artist><name>Bob</name><musicbrainzartistid>{ALICE.upper()}</musicbrainzartistid></artist>"
    )
    alice = client.get(f"/artist/{ALICE}").context["artist"]
    bob = client.get(f"/artist/{BOB}").context["artist"]
    # The file belongs to Alice's ID whatever it calls her, and what it calls
    # her is her canonical name (#1001).
    assert (alice.name, alice.mbid, alice.nfo_paths) == ("Bob", ALICE, (path,))
    assert bob.nfo_paths == ()
    path.write_text("<artist><name>Alice</name></artist>")
    assert client.get(f"/artist/{ALICE}").context["artist"].nfo_paths == ()


def test_missing_artist_ids_do_not_create_local_artists(artist_client):
    client, cfg, _network = artist_client
    make_album(
        cfg.paths.music_dir, "Missing IDs", "66666666-6666-4666-8666-666666666666", ["Alice"], []
    )
    alice = client.get("/artists?artist_q=Alice").context["artists_view"]["rows"]
    assert [(a.key, [album.title for album in a.albums]) for a in alice] == [
        (ALICE, ["Solo", "Together"])
    ]
    assert client.get("/artist/local-" + "0" * 24).status_code == 404


@pytest.mark.parametrize("host", ["library", "heading"])
@pytest.mark.parametrize(
    "display,names,ids,linked",
    [
        ("Alice feat. Bob", ["Alice", "Bob"], [ALICE, BOB], ["Alice", "Bob"]),
        ("Alice with Bob", ["Alice", "Bob"], [ALICE, BOB], ["Alice", "Bob"]),
        ("Alice  &  Bob", ["Alice", "Bob"], [ALICE, BOB], ["Alice", "Bob"]),
        ("Alice / Bob", ["Alice", "Bob"], [ALICE, BOB], ["Alice", "Bob"]),
        ("Alice feat. Bob & <Guest>", ["Alice", "Bob"], [ALICE, BOB], ["Alice", "Bob"]),
        ("Alice feat. Bob", ["Canonical Alice", "Bob"], [ALICE, BOB], []),
        ("Alice & Alice", ["Alice", "Alice"], [ALICE, BOB], []),
        ("Joanne feat. Bob", ["Ann", "Bob"], [ALICE, BOB], []),
        ("Bob feat. Alice", ["Alice", "Bob"], [ALICE, BOB], []),
        ("Alice Cooper feat. Alice", ["Alice Cooper", "Alice"], [ALICE, BOB], []),
        ("AC/DC", ["AC/DC"], [ALICE], ["AC/DC"]),
        ("Alice feat. Bob", ["Alice", "Bob"], [], []),
        (
            "Various Artists feat. Bob",
            ["Various Artists", "Bob"],
            ["89ad4ac3-39f7-470e-963a-56509c546377", BOB],
            ["Bob"],
        ),
    ],
)
def test_album_artist_display_keeps_the_tagged_credit(
    artist_client, host, display, names, ids, linked
):
    client, cfg, network = artist_client
    release = "66666666-6666-4666-8666-666666666666"
    folder = make_album(cfg.paths.music_dir, "Credit display", release, names, ids)
    audio = MP4(folder / "01.m4a")
    audio["aART"] = [display]
    audio.save()
    response = client.get("/library" if host == "library" else f"/album/{release}")
    assert response.status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")
    if host == "library":
        credit = (
            soup.select_one(f"#lib-{release}")
            .find_parent(class_="lib-tile")
            .select_one("div.text-xs")
        )
        expected = display
    else:
        credit = soup.select_one("h1 > span.text-muted")
        expected = "— " + display
    assert credit.get_text() == expected
    assert [link.get_text() for link in credit.select("a")] == linked
    for link in credit.select("a"):
        assert link["href"] == f"/artist/{ids[names.index(link.get_text())]}"
    assert credit.find("guest") is None
    network.assert_not_called()


def test_links_within_harmonist_share_one_look_apart_from_musicbrainz(artist_client):
    """#935: a dotted underline is how a link out to MusicBrainz looks, so a name
    that opens Harmonist's own artist or album page is drawn as `app-link`
    wherever it appears."""
    client, _cfg, _network = artist_client
    hosts = {
        "/library": ".lib-tile a[href^='/artist/']",
        f"/artist/{ALICE}": ".lib-tile a[href^='/artist/']",
        f"/album/{RELEASE}": "h1 a[href^='/artist/']",
        "/tasks": "h3 a[href^='/album/']",
    }
    for url, selector in hosts.items():
        soup = BeautifulSoup(client.get(url).text, "html.parser")
        links = soup.select(selector)
        assert links, url
        assert all("app-link" in link["class"] for link in links), url


def test_artists_is_a_standalone_page_with_its_own_filters(artist_client):
    client, _cfg, _network = artist_client
    response = client.get("/artists")
    soup = BeautifulSoup(response.text, "html.parser")
    assert soup.html is not None
    assert soup.select_one('[aria-label="Artist filters"]') is not None
    assert soup.select_one('[aria-label="Library filters"]') is None
    link = BeautifulSoup(client.get("/").text, "html.parser").select_one('a[href="/artists"]')
    assert link is not None and "Artists" in link.get_text()


@pytest.mark.parametrize("path", ["/artists", "/?tab=activity", "/?tab=inbox"])
def test_nav_counts_arrive_with_the_page_as_the_poll_would_write_them(artist_client, path):
    # Moving to or from /artists is a whole page load, so a badge left for the
    # first /status poll to fill showed empty, then jumped the tabs over (#962).
    client, cfg, _network = artist_client
    live_counts.reset_from(scanner.scan(cfg.paths.music_dir))  # as a scan publishes them
    counts = client.get("/status").json()["counts"]
    assert (counts["inbox"], counts["library"], counts["artists"]) == (1, 2, 2)
    soup = BeautifulSoup(client.get(path).text, "html.parser")
    badges = ("inbox", "library", "artists")
    assert {key: soup.select_one(f"#{key}-count").get_text() for key in badges} == {
        "inbox": "1",
        "library": "2",
        "artists": "2",
    }


def test_artist_filters_combine_and_new_means_any_recent_album(artist_client):
    client, cfg, network = artist_client
    for folder, age in (("Together", 30), ("Solo", 1)):
        path = cfg.paths.music_dir / folder
        current = sidecar.read(path)
        assert current is not None
        sidecar.write(path, replace(current, added_at=datetime.now(UTC) - timedelta(days=age)))
    picture = cfg.paths.music_dir / "ArtistInfo" / "Different directory name" / "artist.png"
    picture.write_bytes(b"local-artist-image")
    response = client.get("/artists?nfo=with&artwork=with&new=true&artist_q=alice")
    view = response.context["artists_view"]
    assert [a.mbid for a in view["rows"]] == [ALICE]
    assert view["count"] == 2
    missing = client.get("/artists?nfo=missing&artwork=missing").context["artists_view"]
    assert [a.mbid for a in missing["rows"]] == [BOB]
    assert [a.mbid for a in client.get("/artists?new=true").context["artists_view"]["rows"]] == [
        ALICE
    ]
    detail = client.get(f"/artist/{ALICE}?artist_nfo=with&artist_artwork=with&artist_new=true")
    back = detail.context["artist_back_url"]
    assert back.startswith("/artists?")
    assert "nfo=with" in back and "artwork=with" in back and "new=true" in back
    network.assert_not_called()


def test_artwork_filters_use_artist_pictures_and_revalidate_changed_images(artist_client):
    client, cfg, _ = artist_client
    album = cfg.paths.music_dir / "Together"
    (album / "artist.nfo").write_text(
        f"<artist><musicbrainzartistid>{BOB}</musicbrainzartistid></artist>"
    )
    (album / "folder.jpg").write_bytes(b"album-cover")
    assert client.get("/artist/" + BOB + "/image").status_code == 404
    assert [
        a.mbid for a in client.get("/artists?artwork=with").context["artists_view"]["rows"]
    ] == []
    image = album / "artist.png"
    image.write_bytes(b"first-photo")
    response = client.get(f"/artist/{BOB}/image")
    assert response.content == b"first-photo"
    assert response.headers["cache-control"] == "no-cache"
    etag = response.headers["etag"]
    assert client.get(f"/artist/{BOB}/image", headers={"If-None-Match": etag}).status_code == 304
    before = image.stat()
    image.write_bytes(b"other-photo")
    os.utime(image, ns=(before.st_atime_ns, before.st_mtime_ns))
    changed = client.get(f"/artist/{BOB}/image", headers={"If-None-Match": etag})
    assert changed.status_code == 200 and changed.content == b"other-photo"
    assert [
        a.mbid for a in client.get("/artists?artwork=with").context["artists_view"]["rows"]
    ] == [BOB]
