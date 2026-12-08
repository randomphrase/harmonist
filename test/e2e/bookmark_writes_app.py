"""Real demo checkbox actions with a reversible SQLite write failure."""

from fastapi import FastAPI, Request

from harmonist import activity_store
from harmonist.web import main

app: FastAPI = main.app


@app.post("/_test/bookmark-store/{mode}")
def bookmark_store(request: Request, mode: str) -> dict[str, str]:
    request.state.skip_rescan = True
    with activity_store._LOCK:
        conn = activity_store._ensure()
        for table in ("gardener_ignores", "artist_ignores"):
            for operation in ("INSERT", "DELETE"):
                name = f"deny_{table}_{operation}"
                conn.execute(f"DROP TRIGGER IF EXISTS {name}")
                if mode == "failed":
                    conn.execute(
                        f"CREATE TRIGGER {name} BEFORE {operation} ON {table} "
                        "BEGIN SELECT RAISE(ABORT, 'bookmark store unavailable'); END"
                    )
    return {"mode": mode}
