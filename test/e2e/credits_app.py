"""Dingoes, with its second and third files retitled after the demo writes them
(#1101).

Every other difference Dingoes has is an addition, told on the track's own row
(#1103), so a Credits cell spans a MusicBrainz line only where something on
that line changed. The retitle gives two tracks one: the second track's two
credit lines fit beside its two rows, and the third's three don't."""

import os

from mutagen.mp4 import MP4

from harmonist import demo

assert os.environ.get("HARMONIST_DEMO_MODE") == "1"
ALBUM_ID = "demo-rel-dingoes"
_materialise = demo._materialise

# Give this layout fixture three credits independently of the public
# demo, where the third work has no lyrics.
tracks = demo.MB_RELEASES[ALBUM_ID]["medium-list"][0]["track-list"]
work = tracks[2]["recording"]["work-relation-list"][0]["work"]
work["language"] = "eng"
work["artist-relation-list"].append(
    {
        "type": "lyricist",
        "artist": {
            "id": demo._demo_mbid("art", "Xander Harris"),
            "name": "Xander Harris",
            "sort-name": "Harris, Xander",
        },
    }
)


def materialise(music_dir, spec):
    _materialise(music_dir, spec)
    if spec["mbid"] != ALBUM_ID:
        return
    album = music_dir / demo._safe(spec["artist"]) / demo._safe(spec["album"])
    for path in sorted(album.glob("0[23] *.m4a")):
        audio = MP4(path)
        audio["\xa9nam"] = [f"{audio['\xa9nam'][0]} (demo)"]
        audio.save()


demo._materialise = materialise

from harmonist.web import main

app = main.app
