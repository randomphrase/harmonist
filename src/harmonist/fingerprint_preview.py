"""A small visual summary of a local Chromaprint fingerprint.

The lookup API returns matches and recording links, not their fingerprints.
Only decode the fingerprint fpcalc already produced, on the file worker.
The packaged fpcalc shares libchromaprint. A standalone binary may not.
"""

from __future__ import annotations

import ctypes as c
import logging
from ctypes.util import find_library
from functools import cache

log = logging.getLogger(__name__)


@cache
def _library() -> c.CDLL | None:
    name = find_library("chromaprint")
    if not name:
        log.info("No shared Chromaprint library for fingerprint previews")
        return None
    try:
        lib = c.CDLL(name)
        lib.chromaprint_decode_fingerprint.argtypes = (
            c.c_char_p,
            c.c_int,
            c.POINTER(c.POINTER(c.c_uint32)),
            c.POINTER(c.c_int),
            c.POINTER(c.c_int),
            c.c_int,
        )
        lib.chromaprint_decode_fingerprint.restype = c.c_int
        lib.chromaprint_dealloc.argtypes = (c.c_void_p,)
        lib.chromaprint_dealloc.restype = None
    except OSError, AttributeError:
        log.exception("Chromaprint previews unavailable")
        return None
    return lib


def colours(encoded: str) -> list[str]:
    """One stripe per time slice. Use all 32 bits, grouped into RGB channels.

    A stripe averages the set bits in each channel over its slice. Fixed
    scaling keeps the same fingerprint the same colour across albums.
    """
    lib = _library()
    if lib is None or not encoded.isascii():
        return []
    raw = c.POINTER(c.c_uint32)()
    count, algorithm = c.c_int(), c.c_int()
    if not lib.chromaprint_decode_fingerprint(
        encoded.encode(), len(encoded), c.byref(raw), c.byref(count), c.byref(algorithm), 1
    ):
        log.warning("Chromaprint could not decode a cached fingerprint for display")
        return []
    try:
        samples = raw[: count.value]
    finally:
        lib.chromaprint_dealloc(raw)
    width = min(24, len(samples))
    stripes = []
    for i in range(width):
        chunk = samples[i * len(samples) // width : (i + 1) * len(samples) // width]
        rgb = []
        for mask in (0x92492492, 0x49249249, 0x24924924):
            density = sum((sample & mask).bit_count() for sample in chunk) / (
                len(chunk) * mask.bit_count()
            )
            rgb.append(max(24, min(235, round(135 + (density - 0.5) * 650))))
        stripes.append(bytes(rgb).hex())
    return stripes
