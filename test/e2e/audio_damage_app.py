"""One album with independent release-match and local decoding warnings."""

from test.e2e.acoustid_app import Simulated, calculate
from test.e2e.contribution_app import app

from harmonist import acoustid, audio_damage


async def fingerprint(path):
    if path.name[:2] in {"01", "02"}:
        raise acoustid.DecodeError("The decoder found invalid audio data.")
    return await calculate(path)


async def inspect(path):
    if path.name.startswith("01"):
        return audio_damage.intervals(
            [
                (12.571, 0.02322),
                (19.6, 0.02322),
                (25, 0.046),
                (31, 0.023),
                (45, 0.023),
                (49, 0.023),
                (55, 12.935),
            ]
        )
    return audio_damage.intervals([(8.932 + n, 0.02322) for n in range(5)])


acoustid.calculate = fingerprint
audio_damage.inspect = inspect
app.state.acoustid = Simulated()
