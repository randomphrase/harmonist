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
DISRUPTION_BADGE = '.album-warning__badge:-soup-contains("Disrupts artist artwork")'
DISRUPTIVE_TILE = f".lib-tile:has({DISRUPTION_BADGE})"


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
    assert "Navidrome" in panel.get_text()
    box = panel.select_one('input[type="checkbox"]')
    assert "Don’t warn me about this" in box.parent.get_text()
    assert box.has_attr("checked") == checked
    return box["hx-post"], panel.select_one('input[name="evidence"]')["value"]


@pytest.mark.parametrize("with_nfo", [True, False])
def test_a_missing_picture_belongs_only_in_the_filter(music, with_nfo):
    client = library(music, FIRST, OUTLIER)
    url = f"/artist/{ARTIST_ID}"
    post, evidence = warning_form(page(client.get(url)))
    assert artists(client) == [ARTIST_ID]

    # The layout still puts the search above the artist folder, but there's
    # no longer a picture for Navidrome to miss.
    (music / ARTIST / "artist.jpg").unlink()
    if not with_nfo:
        (music / ARTIST / "artist.nfo").unlink()
    detail = page(client.get(url))
    assert not detail.select("#navidrome-artwork")
    assert not detail.select("#artist-identity .album-warning__badge")
    assert not page(client.get("/artists")).select(".artist-card .album-warning__badge")
    assert artists(client, "missing") == [ARTIST_ID]
    assert artists(client) == []
    assert not detail.select(DISRUPTIVE_TILE)
    assert not page(client.get(detail.select_one(".lib-tile a")["href"])).select(
        "#navidrome-artwork"
    )
    assert client.post(post, data={"evidence": evidence, "ignore": "true"}).status_code == 409


@pytest.mark.parametrize(
    "path", ["BoC/artist.png", "BoC/First/artist.jpg", f"Images/{ARTIST_ID}.jpg"]
)
def test_artwork_without_an_nfo_still_counts_as_missing_in_harmonist(music, path):
    (music / ARTIST / "artist.jpg").unlink()
    (music / ARTIST / "artist.nfo").unlink()
    client = library(
        music,
        "BoC/First",
        "BoC/Second",
        artist_image_folder="Images",
        artist_art_priority=["image-folder", "artist.*", "album/artist.*"],
    )
    target = music / path
    target.parent.mkdir(exist_ok=True)
    picture(target.parent, target.name)
    assert not page(client.get(f"/artist/{ARTIST_ID}")).select("#navidrome-artwork")
    assert artists(client, "missing") == [ARTIST_ID]


@pytest.mark.parametrize("solo,joint", [((FIRST,), ()), ((), (SECOND,))])
def test_external_only_search_does_not_report_missing_local_art(music, solo, joint):
    (music / ARTIST / "artist.jpg").unlink()
    client = library(music, *solo, joint=joint, artist_art_priority=["external"])
    assert not page(client.get(f"/artist/{ARTIST_ID}")).select("#navidrome-artwork")


def test_a_picture_below_the_search_is_explained_without_recommending_a_nested_move(music):
    client = library(music, "Label", "Label/BoC/One", "Label/BoC/Two")
    (music / "Label/BoC/artist.jpg").symlink_to(music / ARTIST / "artist.jpg")
    page_artist = page(client.get(f"/artist/{ARTIST_ID}"))
    assert page_artist.select_one(DISRUPTIVE_TILE)
    panel = page_artist.select_one("#navidrome-artwork")
    assert "needs to be in" not in panel.get_text()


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


@pytest.mark.parametrize("identified", [True, False])
def test_dismissal_survives_a_change_of_library_root(music, identified):
    if not identified:
        write_nfo(music, ARTIST, None, ARTIST)
    client = library(music, FIRST, SECOND, OUTLIER)
    status = "inaccessible" if identified else "ambiguous"
    (key,) = artists(client, status)
    url = f"/artist/{key}"
    post, evidence = warning_form(page(client.get(url)))
    assert client.post(post, data={"evidence": evidence, "ignore": "true"}).status_code == 200

    # The very same files and database, with the music mounted elsewhere.
    root = music.rename(music.with_name("remounted"))
    cfg = config.Config(paths=config.PathsConfig(music_dir=root, config_dir=root.parent / "config"))
    reopened = TestClient(create_app(cfg), headers={"HX-Request": "true"})
    assert not artists(reopened, status)
    assert warning_form(page(reopened.get(url)), checked=True) == (post, evidence)
    assert reopened.post(post, data={"evidence": evidence}).status_code == 200
    assert artists(reopened, status) == [key]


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


def test_the_album_repeats_the_tile_badge_and_names_the_destination_once(music):
    from mutagen.mp4 import MP4

    # The search without the album starts *below* the folder with artist.jpg.
    client = library(music, f"{ARTIST}/Studio/First", f"{ARTIST}/Studio/Second", OUTLIER)
    track = MP4(music / OUTLIER / "01.m4a")
    track["©alb"] = ["Music Has the Right to Children"]
    track.save()
    artist = page(client.get(f"/artist/{ARTIST_ID}"))
    tile = artist.select_one(DISRUPTIVE_TILE)
    album = page(client.get(tile.a["href"]))
    badge = album.select_one("#album-identity .album-warning " + DISRUPTION_BADGE)
    assert badge and badge.get_text(strip=True) == "Disrupts artist artwork"
    assert badge == tile.select_one(DISRUPTION_BADGE)
    assert "artist artwork" in badge["title"]
    assert album.select_one("#navidrome-heading").get_text(strip=True) == badge.get_text(strip=True)
    for detail in (artist, album):
        panel = detail.select_one("#navidrome-artwork .navidrome-evidence")
        paths = panel.find("details", recursive=False)
        assert paths and not paths.has_attr("open")
        assert paths.summary.text == "Why moving this album helps"
        explanation = " ".join(paths.get_text().split())
        assert "“Music Has the Right to Children” is under “Warp Records”" in explanation
        assert "the other albums are under “Boards of Canada”" in explanation
        assert "the top of your library" in explanation
        assert "Navidrome misses “Boards of Canada/artist.jpg”" in explanation
        assert [dt.text for dt in paths.select("dt")] == ["Current folder", "Proposed folder"]
        assert [dd.get_text(strip=True) for dd in paths.select("dd")] == [
            OUTLIER,
            "Boards of Canada/Music Has the Right to Children",
        ]
        paths.extract()
        summary = " ".join(panel.find("p", recursive=False).get_text().split())
        if detail is artist:
            assert summary == (
                "“Music Has the Right to Children” needs to be in the “Boards of Canada” folder "
                "for Navidrome to find the artist artwork."
            )
        else:
            assert summary == (
                "Navidrome can find the artist artwork when this album is in the "
                "“Boards of Canada” folder."
            )
    assert artist.select_one("#navidrome-artwork a")["href"] == tile.a["href"]


def test_suggest_the_folder_with_the_matching_link_even_when_the_nfo_is_elsewhere(music):
    client = library(music, "Artists/BoC/First", "Artists/BoC/Second", "Artists/Warp/Third")
    (music / "Artists/BoC/artist.jpg").symlink_to(music / ARTIST / "artist.jpg")
    detail = page(client.get(f"/artist/{ARTIST_ID}"))
    summary = detail.select_one("#navidrome-artwork .navidrome-evidence p")
    assert "in the “Artists/BoC” folder" in summary.get_text()
    paths = detail.select_one("#navidrome-artwork details")
    assert "closest folder they share is “Artists”" in paths.get_text()
    assert "the artist artwork in “Artists/BoC”" in paths.get_text()
    assert "the same file as “Boards of Canada/artist.jpg”" in paths.get_text()
    assert "Artists/BoC/Third" in paths.get_text()
    assert "the top of your library" not in paths.get_text()


def test_one_album_can_have_a_folder_suggestion_without_a_disruption_badge(music):
    client = library(music, "Geogaddi")
    detail = page(client.get(f"/artist/{ARTIST_ID}"))
    summary = detail.select_one("#navidrome-artwork .navidrome-evidence p")
    assert "“Geogaddi”" in summary.get_text() and "“Boards of Canada”" in summary.get_text()
    paths = detail.select_one("#navidrome-artwork details")
    assert "one folder above the album" in paths.get_text()
    assert "Boards of Canada/Geogaddi" in paths.get_text()
    assert "other albums" not in paths.get_text()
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
    # Either move works. Excluding both would leave no albums to look up.
    assert not detail.select(DISRUPTIVE_TILE)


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
    assert "Joint" not in finding.get_text()
    (tile,) = detail.select(DISRUPTIVE_TILE)
    assert OUTLIER in tile.get_text() and "Disrupts artist artwork" in tile.get_text()
    album = page(client.get(tile.a["href"])).select_one("#navidrome-artwork")
    assert OUTLIER in album.get_text() and "Boards of Canada/artist.jpg" in album.get_text()
    assert album.select_one(f'a[href^="/artist/{ARTIST_ID}"]')
    for panel in (finding, album):
        assert "the top of your library" in panel.get_text()
        for diagnostic in ("First checks", "Also checks", "Assumed priority", "artist.*", "cached"):
            assert diagnostic not in panel.get_text()
    for url in ("/?tab=library&", "/library?q=Children&"):
        grid = page(client.get(url + "filter=" + FILTER))
        (tile,) = grid.select(".lib-tile")
        assert OUTLIER in tile.get_text() and "Disrupts artist artwork" in tile.get_text()
        assert "from_filter=" + FILTER in tile.a["href"]
    network.assert_not_called()


@pytest.mark.parametrize("fourth", ["Warp Records/Fourth", "Another label/Fourth"])
def test_all_outliers_must_be_excluded_together(music, fourth):
    client = library(music, FIRST, SECOND, OUTLIER, fourth, joint=("Elsewhere/Joint",))
    assert artists(client) == [ARTIST_ID]
    url = f"/artist/{ARTIST_ID}"
    artist = page(client.get(url))
    tiles = artist.select(DISRUPTIVE_TILE)
    assert len(tiles) == 2
    for tile in tiles:
        assert "this album’s location" in tile.select_one(DISRUPTION_BADGE)["title"].lower()
    assert {a.title for a in client.get("/library?filter=" + FILTER).context["rows"]} == {
        OUTLIER,
        fourth,
    }
    (filtered,) = client.get("/library?q=Fourth&filter=" + FILTER).context["rows"]
    assert filtered.title == fourth
    for detail in [artist, *(page(client.get(tile.a["href"])) for tile in tiles)]:
        (summary,) = detail.select("#navidrome-artwork .navidrome-evidence > p")
        text = " ".join(summary.get_text().split())
        assert OUTLIER in text and fourth in text
        assert "both need to be in the “Boards of Canada” folder" in text
        assert "Geogaddi" not in text and "Joint" not in text
        assert warning_form(detail) == warning_form(artist)
    post, evidence = warning_form(artist)
    assert client.post(post, data={"evidence": evidence, "ignore": "true"}).status_code == 200
    assert artists(client) == []
    assert client.get("/library?filter=" + FILTER).context["rows"] == []
    for tile in tiles:
        warning_form(page(client.get(tile.a["href"])), checked=True)

    # A partial fix changes the evidence. The other outlier still matters.
    (music / fourth).rename(music / ARTIST / "Fourth")
    detail = page(client.get(url))
    (remaining,) = detail.select(DISRUPTIVE_TILE)
    assert OUTLIER in remaining.get_text()
    assert "needs to be in" in detail.select_one("#navidrome-artwork").get_text()
    (music / OUTLIER).rename(music / ARTIST / "Children")
    assert artists(client) == []
    assert not page(client.get(url)).select_one("#navidrome-artwork")


def test_outliers_can_outnumber_albums_under_a_matching_link(music):
    # A prefix of the path isn't enough. The single album kept under BoC
    # starts the lookup two levels down from the matching link.
    outside = ["Artists/BoC live/One", "Other/Two", "Other/Three"]
    client = library(music, "Artists/BoC/Studio/LP/Four", *outside)
    (music / "Artists/BoC/artist.jpg").symlink_to(music / ARTIST / "artist.jpg")
    assert {a.title for a in client.get("/library?filter=" + FILTER).context["rows"]} == set(
        outside
    )
    summary = page(client.get(f"/artist/{ARTIST_ID}")).select_one(
        "#navidrome-artwork .navidrome-evidence > p"
    )
    assert "Artists/BoC” folder" in summary.get_text()
    assert "all need" in summary.get_text()


def test_large_group_lists_only_the_affected_albums_and_links_to_its_siblings(music):
    outside = [f"Label/Album {n}" for n in range(4)]
    client = library(music, FIRST, *outside)
    artist = page(client.get(f"/artist/{ARTIST_ID}"))
    tiles = artist.select(DISRUPTIVE_TILE)
    assert len(tiles) == 4
    for detail in (artist, page(client.get(tiles[0].a["href"]))):
        panel = detail.select_one("#navidrome-artwork .navidrome-evidence")
        assert "All 4 affected albums" in panel.p.get_text()
        group = panel.find("details")
        assert group.summary.get_text() == "Affected albums"
        assert {li.get_text(strip=True) for li in group.select("li")} == set(outside)
        links = group.select("a")
        assert len(links) == (4 if detail is artist else 3)
        assert all(f"from_artist={ARTIST_ID}" in link["href"] for link in links)


def test_equally_good_groups_with_the_same_picture_do_not_pick_a_side(music):
    client = library(music, FIRST, SECOND, OUTLIER, "Warp Records/Fourth")
    (music / "Warp Records/artist.jpg").hardlink_to(music / ARTIST / "artist.jpg")
    assert artists(client) == [ARTIST_ID]
    assert client.get("/library?filter=" + FILTER).context["rows"] == []


def test_keep_the_larger_group_when_the_picture_is_reachable_from_either_side(music):
    client = library(music, FIRST, SECOND, OUTLIER)
    (music / "Warp Records/artist.jpg").hardlink_to(music / ARTIST / "artist.jpg")
    (outlier,) = client.get("/library?filter=" + FILTER).context["rows"]
    assert outlier.title == OUTLIER


@pytest.mark.parametrize("inside", [(), (f"{ARTIST}/A/B/C/Deep",)])
def test_outliers_need_a_remaining_discography_that_finds_the_picture(music, inside):
    client = library(music, *inside, OUTLIER, "Other/Two")
    assert artists(client) == [ARTIST_ID]
    assert client.get("/library?filter=" + FILTER).context["rows"] == []
    detail = page(client.get(f"/artist/{ARTIST_ID}"))
    assert not detail.select(DISRUPTIVE_TILE)
    assert "need to be in" not in detail.select_one("#navidrome-artwork").get_text()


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
    panel = page(client.get(f"/artist/{ARTIST_ID}")).select_one("#navidrome-artwork")
    assert "Why moving" not in panel.text and "Proposed folder" not in panel.text
    assert "Image folder" not in panel.text and "image-folder" not in panel.text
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


@pytest.mark.parametrize("address", ["", "<thumb>https://a/1.jpg</thumb>"])
def test_conflicting_pictures_do_not_make_an_album_responsible(music, address):
    """Nor does an address, which chooses none of the files (#1433)."""
    client = library(music, FIRST, SECOND, OUTLIER)
    nfo = music / ARTIST / "artist.nfo"
    nfo.write_text(nfo.read_text().replace("</artist>", f"{address}</artist>"))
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
    assert "portrait.jpg" in evidence and "artist.jpg" in evidence and "artist.*" not in evidence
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
