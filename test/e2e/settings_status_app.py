"""Demo with controllable timestamp-read failures for Settings polling tests."""

import sqlite3

from fastapi import FastAPI
from test.e2e import demo_app

from harmonist import mb_cache

app: FastAPI = demo_app.app


@app.post("/test/status-store")
async def status_store(available: bool) -> dict[str, bool]:
    store = app.state.scan_runner.jobs.store
    if store._db._connection is None:
        await mb_cache.fetch_times_async(store)
    conn = store._db._connection
    assert conn is not None

    def authorize(action: int, table: str, column: str, database: str, trigger: str) -> int:
        if not available and action == sqlite3.SQLITE_READ and column == "fetched_at":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    await conn.set_authorizer(authorize)
    return {"available": available}
