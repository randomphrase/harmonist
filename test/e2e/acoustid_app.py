"""Exercise the album control in the isolated demo with simulated audio and HTTP."""

import os

from harmonist import acoustid, demo
from harmonist.web import main

assert os.environ.get("HARMONIST_DEMO_MODE") == "1"
app = main.app


# Real Chromaprint data from three generated sequences of tones. Even a
# browser runner without the optional fpcalc executable can serve the fixture.
_SAMPLES = (
    (
        "AQAAnEoiR0oSJsN0_Mip48ygZzy6xYV7_PAL7UeR3rhk4gqu7cUPVCbx_PiP_QzBJzsmoEd0JN_xo3_gXAt8_Ojx"
        "40cO_Qi9F4_AH74wHflwu9DHC4-O0DnSHH6hPQfCHHfwJDkuHz9x3CSq4C_mG3wyscVkoEcEfUV-HL2kBs7h5-jx"
        "48iho_-RRy_-gzqm40dOmcFP6BJzhOORhscLH9qPIn2M68ST4N2LH0eVHv-LH8vPEHuyozgmJEeeHUcvPXAe-PjR"
        "C8ePHPoRei8e8aCOHjty5fgZ6BkvdHvxwLnhF9qPIr1xE08SXNuLH6hM4jluHTtD8MmOyUCP6NB35OgX-FICB8_R"
        "4wcjoTAcGAaQUkwQQ4RFAEgiiABAmqwQMw4I4JS2hBCQDUHOEbOIMAIgqpQSjBjCHLIAIgHMUhAcBpS2xApPgDEE"
        "AYeMhMJAQBCzSjFAhCHCIiqAQEQAICTcCoEDGHBKW0JANgQ5ZNQiRAEDEFKKCUaIsAiAQiCQJiukLGFKWwI"
    ),
    (
        "AQAAnFmeLJkyoVAf3MhfXOh5uJvw4xn6I8ctPMeD6UaP4w_O4BTO5GD4aMNf-Dx64Pg_nHi-I_zhD7xQOxOO77hx"
        "ov-xw8iR7MR7nEzQq4ex7yiWf_iLHPqH_Oh6OOfRE7iRQ0d4HCkSHFW64Mef4L1i7OjRI0jeHceFJvmNM4ergNHx"
        "6FiP-EgeNNOPf3Dfw8lR_ThefGsi5FyIZFSWw8drfKi27hiTHwf_Y094FP2xIzny4fzxo7aHKxF4CeOF6_CB30fy"
        "2IN7-EehHt-Q4zr67PgmWMcz9EfwC8-LB9Pxo8cfnMEpnALDR9GIww9LHMXxD1_w7wjZw8cpMHYmAGCcAggAYbgQ"
        "whqlNKMCGEAFYUYQBYggjhhAjLIsUUaUAMgNoxgBgjiAAENIGwOcIiUsi4GYwAijTFAMFACQhwAgoIRSgGijYHlG"
        "CIuOUCAgI4QVmDMigCHECOA9EYQoxZATCQCADBeCQAOUuUAJYAAlKlBAqDMGGGgB"
    ),
    (
        "AQAAnI2yRCkVHJXJ4xEC6B_6IzyuEs9xHscp9CnuH07Mo0f-QSfyzTgTo1-MH75xVObx6Aigf-iP8LhKPMd5HKfQ"
        "G-fhpOFRHfkHHfmHV8UXoQ_840FlHtdxBPqH_jjC4zHxXnhwoT8eHk4aHtXxI0fyE2fU4Bv6wD-O--jO40Nw6Dd6"
        "hMdV4s2FBxd6PMXT1oLzoT9y6CdyRsYTGb1k-MeNozJ5PEIA_TN6hMdV4rlw4jiFPsV9C05M9Mg_6ES-GWdi9Ivh"
        "HzeOyjweHQH0D_0RHleJ5ziP4xT6FPcPyzyqI_-gE_mOMyq-iOjhHw8q83h0INA_9McRHo8XADcAIsoxCIlhjDJg"
        "BFIYgMaEM9QtgBBRjkFIDGOUYYEMBqApxqwgbAkEEFHOKmgM4wpYgYw2ZiHGrCAsUCKAR0oxaAjjygIAjVlIQSEM"
        "eAMgohiExDDKgFEYgMaEMOAtgBBRjkFIDGOUASOQwQA0whgWhC2AEFHOKgg"
    ),
)


async def calculate(path):
    return acoustid.Fingerprint(duration=22, fingerprint=_SAMPLES[int(path.name[:2]) - 1])


class Simulated(acoustid.Inspector):
    checked_live_track = False
    checked_demo_track = False

    async def lookup(self, client, keys, audio):
        i = _SAMPLES.index(audio.fingerprint) + 1
        release = "demo-rel-dingoes"

        def recording(n, title=None):
            return {
                "id": demo._demo_mbid("rec", release, n),
                "title": title,
                "artists": [{"name": "Dingoes Ate My Baby"}],
            }

        def result(n, score, links):
            return {
                "id": demo._demo_mbid("acoustid", release, n),
                "score": score,
                "recordings": links,
            }

        recordings = [recording(i)]
        if i == 2:
            live = recording(4, "Hellmouth Lullaby (live)")
            if keys.user_key == "unlinked":
                recordings = []
            elif keys.user_key == "agreement":
                recordings.append(live)
            else:
                # Exercise the running server’s Activity log mirror on a failed refresh.
                if self.checked_live_track:
                    raise acoustid.InspectionError("Lookup failed. Try checking the audio again.")
                self.checked_live_track = True
                recordings = [live]

        if i == 3:
            # The first result and the first recording need not be the ones to show.
            results = [
                result(4, 0.913, recordings),
                result(i, 0.976, [recording(5, "Cordelia’s Theme (demo)"), *recordings]),
                result(5, 0.908, []),
            ]
            # A later lookup can return fewer matches while the disclosure is open.
            if self.checked_demo_track:
                results.pop()
            self.checked_demo_track = True
        else:
            results = [result(i, 0.983 if i == 1 else 0.951, recordings)]
        return acoustid.Answer.model_validate({"status": "ok", "results": results})


acoustid.calculate = calculate
app.state.acoustid = Simulated()
