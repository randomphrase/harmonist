"""Hold the demo sync partway, so a browser can see the page during a sync (#1260).

The demo's sync is over in milliseconds, too soon for a page to show what it
does meanwhile. `POST /test/sync/hold` makes the next sync stop at a purchase,
as the real one reports it (the second of seven, by name), until
`POST /test/sync/release` lets it run to the end.
"""

import asyncio

from fastapi import FastAPI
from test.e2e import demo_app

from harmonist import demo

app: FastAPI = demo_app.app
_held = False
_release = asyncio.Event()
_run_demo_sync = demo.run_demo_sync_async
HELD_AT = (2, 7)
HELD_ITEM = "Held Band / Held Album"


@app.post("/test/sync/hold")
async def hold():
    global _held
    _held = True
    _release.clear()
    return {}


@app.post("/test/sync/release")
async def release():
    _release.set()
    return {}


async def run_demo_sync(*args, **kwargs):
    global _held
    if _held:
        _held = False
        kwargs["position_callback"](*HELD_AT)
        kwargs["progress_callback"](HELD_ITEM)
        await asyncio.wait_for(_release.wait(), timeout=30)
    return await _run_demo_sync(*args, **kwargs)


demo.run_demo_sync_async = run_demo_sync
