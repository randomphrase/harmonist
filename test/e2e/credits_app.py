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
