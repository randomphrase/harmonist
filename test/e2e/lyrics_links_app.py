"""Render production source links with the demo's isolated files and mock LRCLIB."""

import httpx

from harmonist import demo, lrclib
from harmonist.web import main

# Mark all three works No lyrics, keeping the mixed Dingoes album for comparison.
for track in demo.MB_RELEASES["demo-rel-blues-brothers"]["medium-list"][0]["track-list"]:
    track["recording"]["work-relation-list"][0]["work"]["language"] = "zxx"

app = main.app
assert app.state.cfg.demo_mode
app.state.templates.env.globals["demo_mode"] = False


def _respond(request):
    # Both summaries promise word timing. Only the second preview delivers it.
    if request.url.path == "/api/get/5":
        return httpx.Response(
            200,
            json={
                "id": 5,
                "instrumental": False,
                "plainLyrics": "Two words",
                "syncedLyrics": "[00:00]<00:00>Two <00:00.50>words",
            },
        )
    response = demo.lyrics_transport().handle_request(request)
    if request.url.params.get("track_name") == "Timing test":
        first = response.json()[0] | {"hasWordSync": True}
        return httpx.Response(200, json=[first, first | {"id": 5}])
    return response


app.state.lrclib = lrclib.Client("test", transport=httpx.MockTransport(_respond))
