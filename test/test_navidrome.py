"""The Navidrome prediction is a property of a whole scan, before any filters."""

from unittest.mock import Mock
from uuid import UUID

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
from pydantic import ValidationError

from harmonist import activity_store, config, mb_lookup, scanner
from harmonist.web.main import create_app
from test.helpers import refresh_changed
from test.test_artist_image_selection import picture
from test.test_artist_web import make_album
from test.test_nfo_inventory import write_nfo

ARTIST = "Boards of Canada"
ARTIST_ID = "abcdabcd-1234-4123-8123-0123456789ab"
GUEST_ID = "22222222-2222-4222-8222-222222222222"
FIRST = "Boards of Canada/Geogaddi"
SECOND = "Boards of Canada/Tomorrow's Harvest"
OUTLIER = "Warp Records/Music Has the Right to Children"
FILTER = "disrupts-artist-artwork"
DISRUPTIVE_TILE = '.lib-tile:has(.album-warning__badge:-soup-contains("Disrupts artist artwork"))'


def library(root, *albums, joint=(), **options):
    for i, directory in enumerate((*albums, *joint), start=1):
        names, ids = [ARTIST], [ARTIST_ID]
        if directory in joint:
            names.append("Guest")
            ids.append(GUEST_ID)
        make_album(root, directory, str(UUID(int=i)), names, ids)
    cfg = config.Config.model_validate(
        {"paths": {"music_dir": root, "config_dir": root.parent / "config"}, "navidrome": options}
    )
    cfg.paths.config_dir.mkdir()
    return TestClient(create_app(cfg), headers={"HX-Request": "true"})


@pytest.fixture
def music(tmp_path):
    root = tmp_path / "music"
    write_nfo(root, ARTIST, ARTIST_ID, ARTIST)
    picture(root / ARTIST, "artist.jpg")
    return root


def artists(client, artwork="inaccessible"):
    return [
        a.key for a in client.get(f"/artists?artwork={artwork}").context["artists_view"]["rows"]
    ]


def page(response):
    assert response.status_code == 200
    return BeautifulSoup(response.text, "html.parser")


def warning_form(detail, *, checked=False):
    panel = detail.select_one("#navidrome-artwork")
    assert "Navidrome" in panel.h2.get_text()
    box = panel.select_one('input[type="checkbox"]')
    assert "Don’t warn me about this" in box.parent.get_text()
    assert box.has_attr("checked") == checked
    return box["hx-post"], panel.select_one('input[name="evidence"]')["value"]


def test_album_and_artist_share_one_reversible_dismissal(music):
    client = library(music, FIRST, SECOND, OUTLIER)
    url = f"/artist/{ARTIST_ID}"
    detail = page(client.get(url))
    album = detail.select_one(DISRUPTIVE_TILE).a["href"]
    post, evidence = warning_form(page(client.get(album)))
    assert (post, evidence) == warning_form(detail)
    for _ in range(2):
        assert client.post(post, data={"evidence": evidence, "ignore": "true"}).status_code == 200
    assert artists(client) == []
    assert artists(client, "with") == [ARTIST_ID]
    for grid in ("/library", "/?tab=library"):
        assert not page(client.get(grid)).select(DISRUPTIVE_TILE)
    assert client.get("/library?filter=" + FILTER).context["rows"] == []
    assert (
        "Inaccessible artwork"
        not in page(client.get("/artists")).select_one(".artist-card").get_text()
    )
    detail = page(client.get(url))
    assert not detail.select(DISRUPTIVE_TILE)
    assert "Inaccessible artwork" not in detail.select_one("#artist-identity").get_text()
    assert warning_form(detail, checked=True) == warning_form(page(client.get(album)), checked=True)
    assert client.post(post, data={"evidence": evidence}).status_code == 200
    assert artists(client) == [ARTIST_ID]
    assert page(client.get(url)).select_one(DISRUPTIVE_TILE)
    warning_form(page(client.get(album)))


@pytest.mark.parametrize("change", ["picture", "album", "conflict"])
def test_new_evidence_warns_again_and_an_old_page_cannot_dismiss_it(music, change):
    client = library(music, FIRST, SECOND, OUTLIER)
    url = f"/artist/{ARTIST_ID}"
    post, evidence = warning_form(page(client.get(url)))
    data = {"evidence": evidence, "ignore": "true"}
    assert client.post(post, data=data).status_code == 200
    if change == "picture":
        (music / ARTIST / "artist.jpg").write_bytes(b"replacement")
    elif change == "album":
        (music / OUTLIER).rename(music / "Warp Records/Renamed")
    else:
        picture(music, "artist.png")
    assert artists(client, "ambiguous" if change == "conflict" else "inaccessible") == [ARTIST_ID]
    _, current = warning_form(page(client.get(url)))
    assert current != evidence
    assert client.post(post, data=data).status_code == 409
    assert client.post(post, data={**data, "evidence": current}).status_code == 200
    assert client.post(post, data={"evidence": evidence}).status_code == 409
    warning_form(page(client.get(url)), checked=True)


def test_dismissing_an_unidentified_picture_keeps_the_identity_warning(music):
    write_nfo(music, ARTIST, None, ARTIST)
    client = library(music, FIRST)
    (key,) = artists(client, "ambiguous")
    url = f"/artist/{key}"
    detail = page(client.get(url))
    post, evidence = warning_form(detail)
    before = detail.select_one("#artist-identity").select(".album-warning__badge")
    assert client.post(post, data={"evidence": evidence, "ignore": "true"}).status_code == 200
    assert artists(client, "ambiguous") == []
    after = page(client.get(url)).select_one("#artist-identity").select(".album-warning__badge")
    assert after and len(after) == len(before) - 1


def test_unavailable_preferences_cannot_look_like_a_success(music, monkeypatch):
    client = library(music, FIRST, SECOND, OUTLIER)
    store = client.app.state.scan_runner.jobs.store
    url = f"/artist/{ARTIST_ID}"
    post, evidence = warning_form(page(client.get(url)))

    async def unavailable(*args, **kwargs):
        raise activity_store.StoreUnavailableError("offline")

    monkeypatch.setattr(store, "set_navidrome_ignore", unavailable)
    assert client.post(post, data={"evidence": evidence, "ignore": "true"}).status_code == 503
    monkeypatch.setattr(store, "ignored_navidrome_artwork", unavailable)
    panel = page(client.get(url)).select_one("#navidrome-artwork")
    assert panel.select_one('[role="alert"]') and not panel.select_one("input")
    assert artists(client) == [ARTIST_ID]


def test_the_album_title_and_picture_folder_are_the_whole_recommendation(music):
    from mutagen.mp4 import MP4

    # The search without the album starts *below* the folder with artist.jpg.
    client = library(music, f"{ARTIST}/Studio/First", f"{ARTIST}/Studio/Second", OUTLIER)
    track = MP4(music / OUTLIER / "01.m4a")
    track["©alb"] = ["Music Has the Right to Children"]
    track.save()
    artist = page(client.get(f"/artist/{ARTIST_ID}"))
    tile = artist.select_one(DISRUPTIVE_TILE)
    album = page(client.get(tile.a["href"]))
    for detail in (artist, album):
        panel = detail.select_one("#navidrome-artwork .navidrome-evidence")
        paths = panel.find("details", recursive=False)
        assert paths and not paths.has_attr("open")
        assert OUTLIER in paths.get_text() and "Boards of Canada/artist.jpg" in paths.get_text()
        paths.extract()
        assert " ".join(panel.get_text().split()) == (
            "“Music Has the Right to Children” needs to be in the “Boards of Canada” folder "
            "for Navidrome to find the artist artwork."
        )
    assert artist.select_one("#navidrome-artwork a")["href"] == tile.a["href"]


def test_suggest_the_folder_with_the_matching_link_even_when_the_nfo_is_elsewhere(music):
    client = library(music, "Artists/BoC/First", "Artists/BoC/Second", OUTLIER)
    (music / "Artists/BoC/artist.jpg").symlink_to(music / ARTIST / "artist.jpg")
    detail = page(client.get(f"/artist/{ARTIST_ID}"))
    summary = detail.select_one("#navidrome-artwork .navidrome-evidence p")
    assert "in the “Artists/BoC” folder" in summary.get_text()


def test_one_album_can_have_a_folder_suggestion_without_a_disruption_badge(music):
    client = library(music, "Geogaddi")
    detail = page(client.get(f"/artist/{ARTIST_ID}"))
    summary = detail.select_one("#navidrome-artwork .navidrome-evidence p")
    assert "“Geogaddi”" in summary.get_text() and "“Boards of Canada”" in summary.get_text()
    assert not detail.select(DISRUPTIVE_TILE)
    (music / "Geogaddi").rename(music / FIRST)
    assert artists(client) == []


def test_two_possible_folders_are_alternatives(music):
    client = library(music, FIRST, OUTLIER)
    (music / "Warp Records/artist.jpg").symlink_to(music / ARTIST / "artist.jpg")
    detail = page(client.get(f"/artist/{ARTIST_ID}"))
    options = detail.select("#navidrome-artwork .navidrome-evidence > p")
    assert len(options) == 2
    assert all("would find" in option.get_text() for option in options)


def test_one_outlier_is_visible_from_either_direction_even_with_a_search(music, monkeypatch):
    network = Mock(side_effect=AssertionError("local evidence only"))
    monkeypatch.setattr(mb_lookup, "fetch_release", network)
    client = library(music, FIRST, SECOND, OUTLIER, joint=("Elsewhere/Joint",))
    assert artists(client) == [ARTIST_ID]
    assert artists(client, "missing") == [GUEST_ID]
    assert artists(client, "with") == [ARTIST_ID]
    for view in ("list", "cards"):
        card = page(client.get(f"/artists?view={view}&artwork=inaccessible")).select_one(
            ".artist-card .album-warning__badge"
        )
        assert card.get_text(strip=True) == "Inaccessible artwork"
    detail = page(client.get(f"/artist/{ARTIST_ID}?artist_artwork=inaccessible"))
    finding = detail.select_one("#navidrome-artwork")
    assert "Boards of Canada/artist.jpg" in finding.get_text()
    assert OUTLIER in finding.get_text()
    assert "Library root" in finding.get_text()
    assert "artist.*" in finding.get_text() and "album/artist.*" in finding.get_text()
    assert "Joint" not in finding.get_text()
    (tile,) = detail.select(DISRUPTIVE_TILE)
    assert OUTLIER in tile.get_text() and "Disrupts artist artwork" in tile.get_text()
    album = page(client.get(tile.a["href"])).select_one("#navidrome-artwork")
    assert OUTLIER in album.get_text() and "Boards of Canada/artist.jpg" in album.get_text()
    assert "Library root" in album.get_text() and album.select_one(
        f'a[href^="/artist/{ARTIST_ID}"]'
    )
    for url in ("/?tab=library&", "/library?q=Children&"):
        grid = page(client.get(url + "filter=" + FILTER))
        (tile,) = grid.select(".lib-tile")
        assert OUTLIER in tile.get_text() and "Disrupts artist artwork" in tile.get_text()
        assert "from_filter=" + FILTER in tile.a["href"]
    network.assert_not_called()


def test_split_with_no_single_cause_lists_roots_without_accusing_any_album(music):
    paths = FIRST, SECOND, OUTLIER, "Warp Records/Fourth"
    client = library(music, *paths)
    assert artists(client) == [ARTIST_ID]
    detail = page(client.get(f"/artist/{ARTIST_ID}"))
    evidence = detail.select_one("#navidrome-artwork").get_text()
    assert all(path in evidence for path in paths)
    assert "needs to be in" not in evidence
    assert not detail.select(DISRUPTIVE_TILE)
    assert client.get("/library?filter=" + FILTER).context["rows"] == []


def test_collaborations_neither_disrupt_nor_provide_album_fallback(music):
    client = library(music, FIRST, SECOND, joint=(OUTLIER,))
    assert artists(client) == []
    write_nfo(music, "Other", GUEST_ID)
    image = picture(music / "Other", "artist.png")
    (music / OUTLIER / "artist.png").symlink_to(image)
    assert artists(client) == [GUEST_ID]
    detail = page(client.get(f"/artist/{GUEST_ID}"))
    assert "collaborations" in detail.select_one("#navidrome-artwork").get_text()
    assert not detail.select(DISRUPTIVE_TILE)


def test_album_fallback_follows_a_link_even_without_an_nfo_event(music, monkeypatch):
    client = library(music, FIRST, SECOND, OUTLIER)
    runner = client.app.state.scan_runner
    runner.refresh_now()
    monkeypatch.setattr(runner, "is_engaged", lambda: True)
    monkeypatch.setattr(scanner, "iter_album_dirs", Mock(side_effect=AssertionError("no walks")))
    assert artists(client) == [ARTIST_ID]
    link = music / SECOND / "artist.jpg"
    link.symlink_to(music / ARTIST / "artist.jpg")
    assert refresh_changed(runner, {link})
    assert artists(client) == []
    link.unlink()
    assert refresh_changed(runner, {link})
    assert artists(client) == [ARTIST_ID]


@pytest.mark.parametrize("name", [ARTIST_ID.upper(), ARTIST.swapcase()])
def test_image_folder_links_by_id_then_by_tagged_name(music, name):
    folder = music / "Images"
    folder.mkdir()
    (folder / f"{name}.jpg").symlink_to(music / ARTIST / "artist.jpg")
    client = library(
        music,
        FIRST,
        SECOND,
        OUTLIER,
        artist_image_folder="Images",
        artist_art_priority=["image-folder", "artist.*", "album/artist.*"],
    )
    assert artists(client) == []
    if name != ARTIST_ID.upper():
        picture(folder, f"{ARTIST_ID}.png")
        assert artists(client, "ambiguous") == [ARTIST_ID]
        assert artists(client) == []
        assert client.get("/library?filter=" + FILTER).context["rows"] == []


def test_competing_artwork_is_separate_and_the_first_success_ends_the_search(music):
    (music / "Images").mkdir()
    (music / "Images" / f"{ARTIST_ID}.jpg").symlink_to(music / ARTIST / "artist.jpg")
    picture(music, "artist.jpg")
    client = library(
        music,
        FIRST,
        SECOND,
        OUTLIER,
        artist_image_folder="Images",
        artist_art_priority=["artist.*", "image-folder"],
    )
    assert artists(client, "ambiguous") == [ARTIST_ID]
    assert artists(client) == []
    assert client.get("/library?filter=" + FILTER).context["rows"] == []
    (music / "artist.jpg").unlink()
    assert artists(client, "ambiguous") == []
    assert artists(client) == []


def test_an_artist_directory_name_cannot_identify_a_picture(music):
    client = library(music, FIRST, SECOND, OUTLIER)
    write_nfo(music, ARTIST, None, ARTIST)
    assert artists(client) == []
    (unidentified,) = artists(client, "ambiguous")
    assert unidentified != ARTIST_ID
    assert client.get("/library?filter=" + FILTER).context["rows"] == []


@pytest.mark.parametrize("folder", ["/outside", "../other"])
def test_image_folder_is_scoped_to_the_music_library(music, folder):
    with pytest.raises(ValidationError):
        library(music, FIRST, artist_image_folder=folder)


def test_multi_disc_root_counts_once_and_only_two_parents_are_searched(music):
    from mutagen.mp4 import MP4

    # Starting above Box reaches the artist in two climbs. Starting above
    # either disc would be one too deep.
    box = f"{ARTIST}/Reissues/Studio/Box"
    client = library(music, box + "/CD1")
    first = music / box / "CD1"
    second = make_album(music, box + "/CD2", str(UUID(int=1)), [ARTIST], [ARTIST_ID])
    for number, disc in enumerate((first, second), start=1):
        audio = MP4(disc / "01.m4a")
        audio["disk"] = [(number, 2)]
        audio.save()
    assert artists(client) == []
    (music / box / "Extra").mkdir()
    for disc in (first, second):
        disc.rename(music / box / "Extra" / disc.name)
    assert artists(client) == [ARTIST_ID]
    detail = page(client.get(f"/artist/{ARTIST_ID}"))
    assert (box + "/Extra") in detail.select_one("#navidrome-artwork").get_text()
    for disc in ("CD1", "CD2"):
        assert f"{box}/Extra/{disc}" in detail.select_one("#navidrome-artwork").get_text()
    assert not detail.select(DISRUPTIVE_TILE)


def test_conflicting_pictures_do_not_make_an_album_responsible(music):
    client = library(music, FIRST, SECOND, OUTLIER)
    picture(music / ARTIST, "artist.png")
    assert artists(client, "ambiguous") == [ARTIST_ID]
    assert artists(client) == []
    assert client.get("/library?filter=" + FILTER).context["rows"] == []
    evidence = page(client.get(f"/artist/{ARTIST_ID}")).select_one("#navidrome-artwork").get_text()
    assert "artist.png" in evidence and "artist.jpg" in evidence


def test_explicit_thumb_overrides_the_choice_of_intended_picture(music):
    client = library(music, FIRST, SECOND, OUTLIER)
    nfo = music / ARTIST / "artist.nfo"
    nfo.write_text(nfo.read_text().replace("</artist>", "<thumb>portrait.jpg</thumb></artist>"))
    picture(nfo.parent, "portrait.jpg")
    assert artists(client) == [ARTIST_ID]
    assert client.get("/library?filter=" + FILTER).context["rows"] == []
    evidence = page(client.get(f"/artist/{ARTIST_ID}")).select_one("#navidrome-artwork").get_text()
    assert "portrait.jpg" in evidence and "artist.*" in evidence
    assert "filename" in evidence.lower()
    assert "needs to be in" not in evidence


def test_a_joint_only_artist_can_still_use_an_image_folder(music):
    folder = music / "Pictures"
    folder.mkdir()
    (folder / f"{ARTIST_ID}.png").hardlink_to(music / ARTIST / "artist.jpg")
    client = library(
        music, joint=(FIRST,), artist_image_folder="Pictures", artist_art_priority=["image-folder"]
    )
    assert artists(client) == []
    (folder / f"{ARTIST_ID}.png").unlink()
    assert artists(client) == [ARTIST_ID]


def test_same_name_is_not_a_unique_image_folder_key(music):
    folder = music / "Images"
    folder.mkdir()
    (folder / f"{ARTIST}.jpg").symlink_to(music / ARTIST / "artist.jpg")
    client = library(
        music,
        FIRST,
        SECOND,
        OUTLIER,
        artist_image_folder="Images",
        artist_art_priority=["image-folder", "artist.*"],
    )
    make_album(music, "Other/Album", str(UUID(int=11)), [ARTIST], [GUEST_ID])
    assert artists(client, "ambiguous") == [ARTIST_ID]
    assert client.get("/library?filter=" + FILTER).context["rows"] == []


def test_config_overrides_the_predicted_order(monkeypatch, music):
    monkeypatch.setenv("HARMONIST_NAVIDROME_ARTIST_ART_PRIORITY", "image-folder, album/artist.*")
    monkeypatch.setenv("HARMONIST_NAVIDROME_ARTIST_IMAGE_FOLDER", "ArtistImages")
    cfg = config.load(data={"paths": {"config_dir": music.parent, "music_dir": music}})
    assert cfg.navidrome.artist_art_priority == ("image-folder", "album/artist.*")
    assert cfg.navidrome.artist_image_folder.name == "ArtistImages"
