"""An archive that lists a front, a back and another front for every release
(#659): the carousel has images to step between, and Front only has a back
cover to hide. Every release group also has another release, whose one image
is `SIBLING_IMAGE`, for the carousel to step on to."""

from test.artwork_helpers import StubArchive
from test.e2e import demo_app

from harmonist import caa_async, cover_art, demo, mb_lookup

app = demo_app.app

#: (image id, types) per listed image, in the archive's order.
IMAGES = (("101", ("Front",)), ("102", ("Back",)), ("103", ("Front",)))
SIBLING_IMAGE = "201"
_browse = mb_lookup.browse_release_group_editions


def _is_sibling(mbid):
    return mbid.endswith("-elsewhere")


def browse_release_group_editions(group):
    releases, _ = _browse(group)
    others = [
        {**r, "id": f"{r['id']}-elsewhere", "country": "JP", "disambiguation": "Japanese edition"}
        for r in releases
    ]
    return [*releases, *others], len(releases) + len(others)


def fetch_listing(kind, mbid, *, client=None):
    if kind != "release":
        return []
    images = ((SIBLING_IMAGE, ("Front",)),) if _is_sibling(mbid) else IMAGES
    return [
        cover_art.Candidate(
            image_id=image_id,
            image_url=f"https://coverartarchive.org/release/{mbid}/{image_id}.jpg",
            thumbnail_url=f"https://coverartarchive.org/release/{mbid}/{image_id}-500.jpg",
            types=types,
            front="Front" in types,
        )
        for image_id, types in images
    ]


def fetch_bytes(url, *, client=None):
    # Distinct bytes per image, so no two are deduplicated as one picture.
    data = (demo.ASSETS_DIR / "cover-3.jpg").read_bytes() + url.encode()
    return data, "image/jpeg"


def fetch_head(url, *, client=None):
    data, mime = fetch_bytes(url)
    return data[: cover_art.MEASURE_BYTES], len(data), mime


mb_lookup.browse_release_group_editions = browse_release_group_editions


async def browse_async(group):
    return browse_release_group_editions(group)


mb_lookup.browse_release_group_editions_async = browse_async
caa_async.create = StubArchive
cover_art.fetch_listing = fetch_listing
cover_art.fetch_bytes = fetch_bytes
cover_art.fetch_head = fetch_head
