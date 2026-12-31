"""Read existing artist NFOs without directory/name-based identity guesses."""

import os
from dataclasses import asdict

import pytest

from harmonist import artist_nfo

ALICE = "11111111-1111-4111-8111-111111111111"
BOB = "22222222-2222-4222-8222-222222222222"


def test_inventory_and_cached_parse_keep_no_biography_text(tmp_path):
    path = tmp_path / "artist.nfo"
    biography = "A long introduction " * 200
    path.write_text(f"<artist><name>Alice</name><biography>{biography}</biography></artist>")
    cached = artist_nfo.read(path)
    assert artist_nfo.read(path) is cached
    (scanned,) = artist_nfo.scan(tmp_path).profiles
    for profile in (scanned, cached):
        assert profile.name == "Alice"
        assert biography.strip() not in repr(asdict(profile))
        assert profile.biography_digest


def test_profile_groups_who_the_artist_is_apart_from_what_they_sound_like(tmp_path):
    path = tmp_path / "artist.nfo"
    path.write_text(
        f"<artist><musicbrainzartistid>{ALICE}</musicbrainzartistid>"
        "<mood>Calm</mood><instruments>Guitar</instruments><style>Alternative</style>"
        "<gender>Female</gender><type>Person</type><sortname>Cooper, Alice</sortname>"
        "<disambiguation>the singer</disambiguation><born>1948</born>"
        "<genre>Rock</genre><genre>Alternative</genre><genre>Rock</genre></artist>"
    )
    profile = artist_nfo.read(path)
    assert profile.disambiguation == "the singer"
    assert profile.about() == (
        ("Sort name", "Cooper, Alice"),
        ("Disambiguation", "the singer"),
        ("Type", "Person"),
        ("Gender", "Female"),
        ("Born", "1948"),
    )
    assert profile.genres == ("Rock", "Alternative")
    assert profile.sound == (("Style", "Alternative"), ("Mood", "Calm"), ("Instruments", "Guitar"))


@pytest.mark.parametrize(
    "elements,dates",
    [
        # Both dates of a pair are a span, named for it: "Born" doesn't cover
        # the day someone died. One date alone keeps its own label.
        ("<born>1947</born><died>2016</died>", (("Lived", "1947 – 2016"),)),
        ("<born>1947</born>", (("Born", "1947"),)),
        ("<died>2016</died>", (("Died", "2016"),)),
        ("<formed>1999</formed><disbanded>2004</disbanded>", (("Active", "1999 – 2004"),)),
        ("<disbanded>2004</disbanded>", (("Disbanded", "2004"),)),
        # Years active that only repeat the dates aren't listed again.
        (
            "<formed>1999</formed><disbanded>2004</disbanded><yearsactive>1999 - 2004</yearsactive>",
            (("Active", "1999 – 2004"),),
        ),
        ("<formed>2001</formed><yearsactive>2001–present</yearsactive>", (("Formed", "2001"),)),
        # A second spell, or an end the dates don't give, is something more.
        (
            (
                "<formed>1999</formed><disbanded>2004</disbanded>"
                "<yearsactive>1999–2004, 2010–present</yearsactive>"
            ),
            (("Active", "1999 – 2004"), ("Years active", "1999–2004, 2010–present")),
        ),
        (
            "<formed>1999</formed><yearsactive>1999–2004</yearsactive>",
            (("Formed", "1999"), ("Years active", "1999–2004")),
        ),
        ("<yearsactive>1980–1990</yearsactive>", (("Years active", "1980–1990"),)),
    ],
)
def test_each_pair_of_dates_shares_a_row_and_years_active_adds_to_them(tmp_path, elements, dates):
    path = tmp_path / "artist.nfo"
    path.write_text(f"<artist>{elements}</artist>")
    assert artist_nfo.read(path).about() == dates


@pytest.mark.parametrize("filename", ["artist.jpg", "artist.png"])
def test_artist_picture_without_a_thumb_reference(tmp_path, filename):
    path = tmp_path / "artist.nfo"
    path.write_text(f"<artist><musicbrainzartistid>{ALICE}</musicbrainzartistid></artist>")
    image = tmp_path / filename
    image.write_bytes(b"local-artist-image")
    assert artist_nfo.local_image(artist_nfo.read(path)) == image


def test_parser_encoding_and_safe_local_art(tmp_path):
    path = tmp_path / "artist.nfo"
    path.write_bytes(
        (
            f'<?xml version="1.0" encoding="iso-8859-1"?>'
            f"<artist><name>André</name><musicbrainzartistid>{ALICE}</musicbrainzartistid>"
            "<biography>&lt;script&gt;no&lt;/script&gt;</biography><genre>Jazz</genre>"
            "<genre>Soul</genre><thumb>folder.jpg</thumb></artist>"
        ).encode("latin1")
    )
    image = tmp_path / "folder.jpg"
    image.write_bytes(b"local-image")
    profile = artist_nfo.read(path)
    assert (profile.name, profile.mbid) == ("André", ALICE)
    assert artist_nfo.with_biography(profile, tmp_path).biography == "<script>no</script>"
    assert ("Genre", "Jazz · Soul") in profile.facts
    assert artist_nfo.local_image(profile) == image
    # The same metadata file changed externally: the cached parse must change.
    path.write_text(
        f"<artist><musicbrainzartistid>{ALICE}</musicbrainzartistid>"
        "<name>New name</name><thumb>https://example.org/photo.jpg</thumb></artist>"
    )
    image.unlink()
    assert artist_nfo.read(path).name == "New name"
    assert artist_nfo.local_image(artist_nfo.read(path)) is None


@pytest.mark.parametrize(
    ("thumbs", "expected"),
    [
        ("<thumb>https://a/1.jpg</thumb><thumb>me.jpg</thumb>", "me.jpg"),
        (
            '<thumb aspect="banner">wide.jpg</thumb><thumb>https://a/1.jpg</thumb>',
            "https://a/1.jpg",
        ),
        ('<thumb /><thumb aspect="thumb">https://a/1.jpg</thumb>', "https://a/1.jpg"),
        ('<thumb aspect="banner">wide.jpg</thumb>', ""),
    ],
    ids=["a file over an address", "a banner first", "a blank one first", "only a banner"],
)
def test_the_image_an_nfo_names_is_the_artists_portrait(tmp_path, thumbs, expected):
    """As a write to it judges the same bytes (#1433), so the page can't offer
    a choice that's then refused."""
    path = tmp_path / "artist.nfo"
    path.write_text(f"<artist><name>Alice</name>{thumbs}</artist>")
    assert artist_nfo.read(path).image_ref == expected
    assert artist_nfo.image_ref(path.read_bytes()) == expected


def test_only_the_lowercase_id_element_names_the_artist(tmp_path):
    """Kodi's spelling is just another element Harmonist doesn't map (#971)."""
    kodi = tmp_path / "kodi.nfo"
    kodi.write_text(
        f"<artist><name>Kodi</name><musicBrainzArtistID>{ALICE}</musicBrainzArtistID></artist>"
    )
    assert artist_nfo.read(kodi).mbid is None
    both = tmp_path / "both.nfo"
    both.write_text(
        f"<artist><musicBrainzArtistID>{ALICE}</musicBrainzArtistID>"
        f"<musicbrainzartistid>{BOB}</musicbrainzartistid></artist>"
    )
    assert artist_nfo.read(both).mbid == BOB


def test_only_the_lowercase_sort_name_element_is_read(tmp_path):
    """The sort name is `sortname`, the spelling Harmonist writes (#981)."""
    path = tmp_path / "artist.nfo"
    path.write_text(
        "<artist><sortName>Other, The</sortName><sortname>Kodi, The</sortname></artist>"
    )
    assert artist_nfo.read(path).sort_name == "Kodi, The"


@pytest.mark.parametrize(
    "payload",
    [
        b"<artist>",
        b"<album/>",
        b'<!DOCTYPE artist [<!ENTITY x SYSTEM "file:///etc/passwd">]><artist>&x;</artist>',
        "<!DOCTYPE artist><artist/>".encode("utf-16"),
        b"<artist>" + b"x" * (1024 * 1024) + b"</artist>",
    ],
)
def test_invalid_xml_is_an_error_not_missing_metadata(tmp_path, payload):
    path = tmp_path / "artist.nfo"
    path.write_bytes(payload)
    with pytest.raises(artist_nfo.NfoError):
        artist_nfo.read(path)


def test_library_inventory_supports_collaboration_and_rejects_ambiguity(tmp_path):
    music = tmp_path / "music"
    folder = music / "arbitrary" / "layout" / "release"
    folder.mkdir(parents=True)
    info = music / "ArtistInfo"
    for name, mbid in [("one", ALICE), ("two", BOB)]:
        d = info / name
        d.mkdir(parents=True)
        (d / "artist.nfo").write_text(
            f"<artist><name>Same name</name><musicbrainzartistid>{mbid}</musicbrainzartistid></artist>"
        )
    original = (info / "one" / "artist.nfo").read_bytes()
    assert artist_nfo.scan(music).for_artist(ALICE).profile.path == info / "one" / "artist.nfo"
    assert artist_nfo.scan(music).for_artist(BOB).profile.path == info / "two" / "artist.nfo"
    # A matching display name without a confirmed ID does not establish identity.
    assert artist_nfo.scan(music).for_artist(None).profile is None
    local = music / "arbitrary" / "artist.nfo"
    local.write_bytes(original)
    ambiguous = artist_nfo.scan(music).for_artist(ALICE)
    assert ambiguous.profile is None
    assert ambiguous.errors
    assert set(ambiguous.candidates) == {local, info / "one" / "artist.nfo"}
    local.unlink()
    assert artist_nfo.scan(music).for_artist(ALICE).profile is not None
    assert (info / "one" / "artist.nfo").read_bytes() == original


@pytest.mark.parametrize("kind", ["relative", "absolute", "symlink", "remote"])
def test_image_references_do_not_escape_nfo_directory(tmp_path, kind):
    directory = tmp_path / "artist"
    directory.mkdir()
    outside = tmp_path / "private.jpg"
    outside.write_bytes(b"private-image")
    (directory / "linked.jpg").symlink_to(outside)
    reference = {
        "relative": "../private.jpg",
        "absolute": str(outside),
        "symlink": "linked.jpg",
        "remote": "https://example.org/a.jpg",
    }[kind]
    path = directory / "artist.nfo"
    path.write_text(f"<artist><thumb>{reference}</thumb></artist>")
    assert artist_nfo.local_image(artist_nfo.read(path)) is None


def test_cache_observes_ctime_when_modification_time_is_preserved(tmp_path):
    info = tmp_path / "info"
    info.mkdir()
    path = info / "artist.nfo"
    template = (
        f"<artist><musicbrainzartistid>{ALICE}</musicbrainzartistid><name>{{}}</name></artist>"
    )
    path.write_text(template.format("Alice"))
    original = path.stat()
    assert artist_nfo.read(path).name == "Alice"
    path.write_text(template.format("Other"))
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert artist_nfo.read(path).name == "Other"


def test_incomplete_discovery_is_a_visible_error_not_a_unique_match(tmp_path):
    discovery = artist_nfo.Discovery(tmp_path)
    path = tmp_path / "artist.nfo"
    path.write_text(f"<artist><musicbrainzartistid>{ALICE}</musicbrainzartistid></artist>")
    discovery.paths.append(path)
    discovery.on_error(PermissionError("cannot inspect another directory"))
    inventory = discovery.finish()
    result = inventory.for_artist(ALICE)
    assert result.profile is not None
    assert result.errors
    assert inventory.profiles == (result.profile,)


def test_a_biography_is_written_as_html_with_a_break_between_paragraphs():
    """Navidrome turns newlines into spaces, so markup keeps paragraphs apart
    (#1018); the text itself is escaped, since it's HTML now."""
    text = "  Simon & Garfunkel <3\n\n\nWent solo.  \n"
    assert artist_nfo.biography_html(text) == "Simon &amp; Garfunkel &lt;3<br><br>Went solo."


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        # As Harmonist writes it.
        ("Simon &amp; Garfunkel &lt;3<br><br>Went solo.", "Simon & Garfunkel <3\n\nWent solo."),
        # As Kodi or a person writes it: plain text, a paragraph to a line.
        ("Formed in 1999.\nSplit in 2004.", "Formed in 1999.\nSplit in 2004."),
        # As other HTML writes it.
        (
            "<p>Formed in <i>1999</i>.</p>\n<p>Split.<br/>Reformed.</p>",
            "Formed in 1999.\n\nSplit.\nReformed.",
        ),
    ],
)
def test_a_biography_is_shown_as_its_text_read_as_html(value, shown):
    assert artist_nfo.biography_text(value) == shown
