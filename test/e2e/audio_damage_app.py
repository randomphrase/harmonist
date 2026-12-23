"""One album with independent release-match and local decoding warnings."""

from test.e2e.acoustid_app import Simulated, calculate
from test.e2e.contribution_app import app

from harmonist import acoustid, audio_damage


async def fingerprint(path):
    if path.name[:2] in {"01", "02"}:
        raise acoustid.DecodeError("The decoder found invalid audio data.")
    return await calculate(path)


async def inspect(path):
    return audio_damage.intervals(
        [(12.571, 0.02322), (19.6, 0.02322)] if path.name.startswith("01") else [(8.932, 0.02322)]
    )


acoustid.calculate = fingerprint
audio_damage.inspect = inspect
app.state.acoustid = Simulated()
