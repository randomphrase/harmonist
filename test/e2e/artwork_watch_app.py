"""Public demo artwork, with a simulated new upload for the watch regression."""

from test.artwork_helpers import StubArchive

from harmonist import artwork_updates, artwork_watch, caa_async, cover_art
from harmonist.web.main import app

_listed = cover_art.fetch_listing
_new: list[str] = []


def fetch_listing(kind, mbid, *, client=None):
    found = _listed(kind, mbid, client=client)
    if kind == "release" and mbid == "demo-rel-barryjive":
        found += [
            cover_art.Candidate(
                image_id,
                f"https://coverartarchive.org/release/{mbid}/mouse.png",
                f"https://coverartarchive.org/release/{mbid}/mouse.png",
                ("front",),
                True,
            )
            for image_id in _new
        ]
    return found


cover_art.fetch_listing = fetch_listing
caa_async.create = StubArchive


async def upload(image_id: str):
    _new.append(image_id)
    archive = app.state.cover_archive
    await artwork_watch.check_async("demo-rel-barryjive", archive, fresh=True)
    await artwork_watch.prepare_async(app.state.scan_runner.albums(), archive)
    await artwork_updates.observe_async("demo-rel-barryjive", archive.jobs)
    return {"uploaded": image_id}


app.add_api_route("/test/artwork-upload/{image_id}", upload, methods=["POST"])
