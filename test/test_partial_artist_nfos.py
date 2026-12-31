"""A failed walk limits conclusions, not the evidence that was read."""

import errno
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from harmonist import artist_nfo, id_registry, scanner
from test.test_artist_web import ALICE, BOB, artist_client, make_album
from test.test_nfo_inventory import write_nfo

__all__ = ["artist_client"]


@pytest.fixture
def partial_library(artist_client, monkeypatch):
    client, cfg, network = artist_client
    root = cfg.paths.music_dir
    blocked = root / "Unavailable"
    blocked.mkdir()
    original_walk = scanner.os.walk
    denied = [True]

    def walk(path, *args, **kwargs):
        for directory, directories, files in original_walk(path, *args, **kwargs):
            if denied[0] and Path(directory) == root and blocked.name in directories:
                directories.remove(blocked.name)
                if callback := kwargs.get("onerror"):
                    callback(PermissionError(errno.EACCES, "Permission denied", str(blocked)))
            yield directory, directories, files

    monkeypatch.setattr(scanner.os, "walk", walk)
    return client, cfg, network, denied


def add_portrait(root):
    nfo = root / "ArtistInfo" / "Different directory name" / "artist.nfo"
    nfo.write_text(nfo.read_text().replace("</artist>", "<thumb>portrait.png</thumb></artist>"))
    image = nfo.parent / "portrait.png"
    image.write_bytes(b"local portrait")
    return nfo, image


def test_partial_walk_preserves_profile_explicit_image_and_revalidation(partial_library):
    client, cfg, network, _ = partial_library
    nfo, image = add_portrait(cfg.paths.music_dir)
    detail = client.get(f"/artist/{ALICE}")
    assert detail.context["nfo"].profile is not None
    assert detail.context["nfo"].profile.path == nfo
    assert "biography" in detail.context["nfo"].profile.biography
    assert "NFO scan incomplete" in detail.text and "Unavailable" in detail.text
    response = client.get(f"/artist/{ALICE}/image")
    assert response.content == image.read_bytes()
    assert (
        client.get(
            f"/artist/{ALICE}/image", headers={"If-None-Match": response.headers["etag"]}
        ).status_code
        == 304
    )
    network.assert_not_called()


@pytest.mark.parametrize("view", ["list", "cards"])
def test_partial_facets_withhold_absence_and_total_claims(partial_library, view):
    client, cfg, _, _ = partial_library
    add_portrait(cfg.paths.music_dir)
    orphan = write_nfo(cfg.paths.music_dir, "metadata/orphan")
    response = client.get(f"/artists?view={view}&nfo=missing&artwork=missing")
    data = response.context["artists_view"]
    # The NFO without an ID was read, so it is listed (#936); what the blocked
    # folder might hold is still not claimed either way.
    assert {a.mbid for a in data["rows"]} == {ALICE, BOB, None}
    assert data["nfo"] is None and data["artwork"] is None
    assert {key: badges for key, badges in data["badges"].items() if badges} == {
        id_registry.get_or_mint(orphan): ("Not identified",)
    }
    choices = {f["key"]: {o["value"]: o["count"] for o in f["choices"]} for f in data["facets"]}
    assert choices == {
        "nfo": {
            "with": 2,
            "missing": None,
            "creatable": None,
            "mismatch": None,
            "conflict": None,
            "unidentified": 1,
        },
        "artwork": {
            "with": 1,
            "missing": None,
            "queued": 0,
            "inaccessible": None,
            "ambiguous": None,
        },
        "albums": {"with": 2, "none": 1},
        "updates": {"any": 0, "identity": 0, "enrichment": 0, "cosmetic": 0},
    }
    soup = BeautifulSoup(response.text, "html.parser")
    unavailable = soup.select('#artists-nfo-menu [aria-disabled="true"]')
    assert len(unavailable) == 4
    assert all("Unavailable" in option.get_text() for option in unavailable)
    assert "≥ 2" in soup.select_one("#artists-nfo-menu").get_text()
    # The blocked folder may hold someone waiting for an image too (#1316).
    artwork_menu = soup.select_one("#artists-artwork-menu").get_text(" ", strip=True)
    assert "Missing artwork Unavailable Image queued ≥ 0" in artwork_menu
    # Albums are read from tags, so only the NFO-only count is a lower bound.
    albums_menu = soup.select_one("#artists-albums-menu").get_text(" ", strip=True)
    assert "No albums ≥ 1" in albums_menu and "With albums 2" in albums_menu
    assert [
        a.mbid for a in client.get("/artists?nfo=with&artwork=with").context["artists_view"]["rows"]
    ] == [ALICE]


def test_partial_walk_reports_observed_duplicates_without_selecting_one(partial_library):
    client, cfg, _, _ = partial_library
    first, _ = add_portrait(cfg.paths.music_dir)
    second = write_nfo(cfg.paths.music_dir, "metadata/duplicate", ALICE)
    detail = client.get(f"/artist/{ALICE}")
    result = detail.context["nfo"]
    assert result.profile is None and set(result.candidates) == {first, second}
    assert "NFO scan incomplete" in detail.text
    assert client.get(f"/artist/{ALICE}/image").status_code == 404
    listed = BeautifulSoup(detail.text, "html.parser").select_one(
        '[aria-label="Conflicting NFO files"]'
    )
    assert "Different directory name/artist.nfo" in listed.get_text()
    assert "metadata/duplicate/artist.nfo" in listed.get_text()
    response = client.get("/artists?nfo=conflict")
    assert response.context["artists_view"]["badges"][ALICE] == ("NFO conflict",)


def test_unreadable_xml_withholds_absence_but_keeps_other_profiles(artist_client):
    client, cfg, _ = artist_client
    broken = write_nfo(cfg.paths.music_dir, "metadata/broken", BOB)
    broken.write_text("<artist>")
    assert client.get(f"/artist/{ALICE}").context["nfo"].profile is not None
    view = client.get("/artists?nfo=missing").context["artists_view"]
    assert view["nfo"] is None and len(view["rows"]) == 2
    write_nfo(cfg.paths.music_dir, "metadata/broken", BOB)
    recovered = client.get("/artists?nfo=missing").context["artists_view"]
    assert recovered["nfo"] == "missing" and recovered["rows"] == []


def test_picture_failure_preserves_biography_and_does_not_imply_absence(artist_client, monkeypatch):
    client, cfg, _ = artist_client
    _, image = add_portrait(cfg.paths.music_dir)
    original = artist_nfo._present

    def present(path):
        if path == image:
            raise PermissionError(errno.EACCES, "Permission denied", str(image))
        return original(path)

    with monkeypatch.context() as patch:
        patch.setattr(artist_nfo, "_present", present)
        detail = client.get(f"/artist/{ALICE}")
        assert detail.context["nfo"].profile.biography
        assert "portrait.png" in " ".join(detail.context["nfo"].errors)
        view = client.get("/artists?artwork=missing").context["artists_view"]
        assert view["artwork"] is None
        assert view["badges"][ALICE] == ()
        assert view["badges"][BOB] == ()
    assert client.get(f"/artist/{ALICE}/image").content == image.read_bytes()


def test_partial_scan_does_not_infer_generic_folder_art(partial_library):
    _, cfg, _, _ = partial_library
    root = cfg.paths.music_dir
    make_album(root, "Artist/Album", "66666666-6666-4666-8666-666666666666", ["Bob"], [BOB])
    nfo = write_nfo(root, "Artist", BOB)
    (nfo.parent / "folder.jpg").write_bytes(b"could be an album cover")
    inventory = artist_nfo.scan(root)
    assert inventory.for_artist(BOB).profile is not None
    assert inventory.image_for(BOB) is None


def test_rescan_recovers_coverage_without_stale_flags(partial_library, monkeypatch):
    client, cfg, _, denied = partial_library
    root = cfg.paths.music_dir
    add_portrait(root)
    runner = client.app.state.scan_runner
    runner.refresh_now()
    monkeypatch.setattr(runner, "is_engaged", lambda: True)
    assert runner.nfo_inventory().for_artist(ALICE).profile is not None
    assert client.get("/artists?nfo=missing").context["artists_view"]["nfo"] is None
    denied[0] = False
    runner.refresh_now()
    view = client.get("/artists?nfo=missing").context["artists_view"]
    assert [a.mbid for a in view["rows"]] == [BOB]
    seq = runner.status()["seq"]
    runner.refresh_now()
    assert runner.status()["seq"] == seq
