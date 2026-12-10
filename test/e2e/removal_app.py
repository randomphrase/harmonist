"""Dingoes, with a writer tag planted on its first file (#1124).

MusicBrainz credits that track's song to a composer and a lyricist and names
no writer, so a re-tag would take the planted tag away: its Writer line is a
removal, beside the additions every other credit on the album is. The case
Björk's *Volta* showed on a real library, a writer kept from before MusicBrainz
split the credit."""

import os

from mutagen.mp4 import MP4

from harmonist import demo
from harmonist.formats import m4a

assert os.environ.get("HARMONIST_DEMO_MODE") == "1"
ALBUM_ID = "demo-rel-dingoes"
_materialise = demo._materialise


def materialise(music_dir, spec):
    _materialise(music_dir, spec)
    if spec["mbid"] != ALBUM_ID:
        return
    album = music_dir / demo._safe(spec["artist"]) / demo._safe(spec["album"])
    first = next(album.glob("01 *.m4a"))
    audio = MP4(first)
    audio[m4a.ATOM_WRITER] = [b"Devon MacLeish"]
    audio.save()


demo._materialise = materialise

from harmonist.web import main

app = main.app
