"""Representative JSON answers survive the existing tagging/lookup readers."""

from copy import deepcopy

from harmonist import credits, mb_lookup, mb_payload, mb_tracks, tagger
from harmonist.transforms import TaggingChoices


def test_release_json_preserves_credit_tracks_and_tagging():
    artist = {"id": "artist", "name": "Artist", "sort-name": "Artist, The"}
    guest = {"id": "guest", "name": "Guest", "sort-name": "Guest"}
    credit = [
        {"artist": artist, "name": "Credited Artist", "joinphrase": " feat. "},
        {"artist": guest, "name": "Guest", "joinphrase": ""},
    ]
    raw = {
        "id": "release",
        "title": "Album",
        "status": "Official",
        "date": "2020-01-02",
        "country": "GB",
        "barcode": "0123456789012",
        "artist-credit": credit,
        "release-group": {
            "id": "group",
            "primary-type": "Album",
            "secondary-types": ["Live"],
            "first-release-date": "2019",
        },
        "text-representation": {"language": "eng", "script": "Latn"},
        "label-info": [{"catalog-number": "CAT-1", "label": {"id": "label", "name": "Records"}}],
        "release-events": [
            {
                "date": "2020-01-02",
                "area": {"id": "area", "name": "United Kingdom", "iso-3166-1-codes": ["GB"]},
            }
        ],
        "cover-art-archive": {"artwork": True, "front": True, "back": False, "count": 1},
        "media": [
            {
                "position": 1,
                "format": "CD",
                "track-count": 1,
                "pregap": {
                    "id": "pregap",
                    "position": 0,
                    "number": "0",
                    "title": "Hidden",
                    "length": 1000,
                    "recording": {"id": "hidden", "title": "Hidden", "video": False},
                },
                "tracks": [
                    {
                        "id": "track",
                        "position": 1,
                        "number": "1",
                        "title": "Song",
                        "length": None,
                        "recording": {
                            "id": "recording",
                            "title": "Song",
                            "length": 123000,
                            "video": False,
                            "artist-credit": credit,
                            "isrcs": ["GBABC2000001"],
                            "relations": [
                                {
                                    "target-type": "work",
                                    "type": "performance",
                                    "attributes": [],
                                    "work": {
                                        "id": "work",
                                        "title": "Composition",
                                        "relations": [
                                            {
                                                "target-type": "artist",
                                                "type": "composer",
                                                "target-credit": "Composer credit",
                                                "artist": artist,
                                            }
                                        ],
                                    },
                                }
                            ],
                        },
                    }
                ],
                "data-tracks": [
                    {
                        "id": "data",
                        "position": 2,
                        "title": "Data",
                        "recording": {"id": "data-recording"},
                    }
                ],
            },
            {
                "position": 2,
                "format": "DVD",
                "track-count": 1,
                "tracks": [
                    {
                        "id": "video-track",
                        "position": 1,
                        "title": "Video",
                        "recording": {"id": "video", "title": "Video", "video": True},
                    }
                ],
            },
        ],
        "relations": [
            {
                "target-type": "url",
                "type": "purchase for download",
                "url": {"id": "url", "resource": "https://artist.bandcamp.com/album/album"},
            }
        ],
    }
    original = deepcopy(raw)
    release = mb_payload.normalize(raw)
    assert raw == original
    assert release["artist-credit"] == [
        {"artist": artist, "name": "Credited Artist"},
        " feat. ",
        {"artist": guest, "name": "Guest"},
    ]
    assert release["artist-credit-phrase"] == "Credited Artist feat. Guest"
    medium = release["medium-list"][0]
    assert mb_tracks.track_total(medium) == 2
    assert [t["id"] for t in mb_tracks.tracks_of(medium)] == ["pregap", "track"]
    assert len(medium["data-track-list"]) == 1
    track = medium["track-list"][0]
    assert track["track_or_recording_length"] == "123000"
    assert track["artist-credit"] == release["artist-credit"]
    assert track["recording"]["isrc-list"] == ["GBABC2000001"]
    assert mb_lookup.video_media_of(release) == (2,)
    assert release["cover-art-archive"] == {
        "artwork": "true",
        "front": "true",
        "back": "false",
        "count": "1",
    }
    assert release["release-event-list"][0]["area"]["iso-3166-1-code-list"] == ["GB"]
    assert release["url-relation-list"][0]["target"] == "https://artist.bandcamp.com/album/album"
    assert (
        credits.track_credits(release, track, TaggingChoices()).composers[0].name
        == "Composer credit"
    )
    tags = tagger.tagsets_for(release, TaggingChoices())
    assert tags[1].mb_album_id == "release"
    assert tags[1].mb_track_id == "recording"
    assert tags[1].track_total == 2
    assert tags[1].album_artist == "Credited Artist feat. Guest"
    assert mb_lookup.release_summary(release)["catalog_number"] == "CAT-1"


def test_artist_alias_lifespan_and_relationship_attributes_keep_reader_contract():
    raw = {
        "id": "artist",
        "name": "Artist",
        "type": "Person",
        "gender": None,
        "life-span": {"begin": "1960", "end": None, "ended": False},
        "aliases": [
            {
                "name": "Alias",
                "sort-name": "Alias",
                "type": "Artist name",
                "type-id": "kind",
                "locale": "en",
                "primary": True,
                "begin": "2000",
                "end": "2010",
                "ended": True,
            }
        ],
        "relations": [
            {
                "target-type": "artist",
                "type": "instrument",
                "artist": {"id": "person"},
                "attributes": ["guitar"],
                "attribute-values": {"guitar": "custom"},
                "begin": "2020",
                "end": None,
                "ended": False,
            }
        ],
    }
    artist = mb_payload.normalize(raw)
    assert artist["alias-list"] == [
        {
            "alias": "Alias",
            "sort-name": "Alias",
            "type": "Artist name",
            "locale": "en",
            "primary": "primary",
            "begin-date": "2000",
            "end-date": "2010",
        }
    ]
    assert mb_lookup.artist_summary(artist)["begin"] == "1960"
    relation = artist["artist-relation-list"][0]
    assert relation["attribute-list"] == ["guitar"]
    assert relation["attributes"] == [{"attribute": "guitar", "value": "custom"}]
    assert relation["ended"] == "false"
