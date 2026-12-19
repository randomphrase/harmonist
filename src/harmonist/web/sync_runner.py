"""In-process background runner for the Bandcamp sync job.

Single-flight: only one sync runs at a time (the second POST /sync is a 409).
Status is exposed via a simple dict for HTMX polling at /sync/status.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Any

from harmonist import activity, background

log = logging.getLogger(__name__)

# Keeps a log record out of the Activity feed, which `_ActivityLogHandler`
# otherwise mirrors every WARNING+ record into — for a failure this module
# records in the feed itself (#713).
_LOG_ONLY = {"_activity": True}


@dataclass
class SyncStatus:
    state: str = "idle"  # "idle" | "running"
    started_at: datetime | None = None
    finished_at: datetime | None = None
    last_error: str | None = None
    new_items: int = 0
    current_item: str = ""  # what's downloading right now, while running
    # How far through the run's purchases it is (#1260): the one being synced,
    # of how many. 0 of 0 before the run has its list, and once it is through.
    done: int = 0
    total: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "started_at": _iso(self.started_at),
            "finished_at": _iso(self.finished_at),
            "last_error": self.last_error,
            "new_items": self.new_items,
            "current_item": self.current_item,
            "done": self.done,
            "total": self.total,
        }


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _failures_clause(failures: list[str]) -> str:
    """The count and first reason only: a full disk fails every remaining item,
    and one row per item would bury the feed. bandcampsync logs the whole list."""
    count = len(failures)
    clause = (
        f"; {count} item{'' if count == 1 else 's'} failed and will be retried "
        f"next sync — {failures[0]}"
    )
    if count > 1:
        clause += f" (and {count - 1} more, listed in the container log)"
    return clause


class AlreadyRunningError(Exception):
    pass


class SyncRunner:
    """Owns a single background sync job at a time."""

    def __init__(
        self, runner_fn: Callable[[], Awaitable[Any]], *, jobs: background.Jobs | None = None
    ):
        """`runner_fn` is the callable that actually performs the sync.
        Typically a closure that constructs HarmonistSyncer with the right config.
        """
        self._runner_fn = runner_fn
        self._lock = threading.Lock()
        self.jobs = jobs if jobs is not None else background.Jobs(workers=1)
        self._status = SyncStatus()
        # One-shot override for the NEXT sync, set by the Sync popover: None =
        # auto-detect link-only mode (the default), True/False = force it. The
        # runner consumes and clears it. GIL-atomic; start() prevents overlap.
        self.link_only_override: bool | None = None
        # The FastAPI app, set in create_app — lets the runner read app.state.cfg
        # FRESH each run (config is created after this runner, so a captured cfg
        # would go stale on a Settings change).
        self.app: Any = None

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._status.state == "running" or self.jobs.running("sync")

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self._status.to_dict()

    def set_current_item(self, label: str) -> None:
        """Callback for the inner sync impl to report what it's working on now.

        Designed to be passed into HarmonistSyncer / demo.run_demo_sync so the
        UI can show 'Syncing: Artist / Album' while a download is in flight.
        """
        with self._lock:
            self._status.current_item = label

    def set_position(self, done: int, total: int) -> None:
        """Callback for the inner sync impl to report how far along it is."""
        with self._lock:
            self._status.done = done
            self._status.total = total

    def start(self) -> SyncStatus:
        """Admit an owned sync job. Raises if already running."""
        with self._lock:
            if self._status.state == "running":
                raise AlreadyRunningError("sync is already running")
            self._status = SyncStatus(
                state="running",
                started_at=datetime.now(UTC),
            )
        if not self.jobs.start_async("sync", self._run):
            with self._lock:
                self._status.state = "idle"
            raise AlreadyRunningError("sync is stopping")
        return self._status

    async def _run(self) -> None:
        # No "started" entry here: it fired before runner_fn decides link-only
        # vs full, so it could never name the mode. The runner writes the single
        # authoritative line once it knows (#101).
        log.info("sync started")
        new_items = 0
        remaining = 0
        preorders = 0
        failures: list[str] = []
        error: str | None = None
        try:
            if background.stopping():
                return
            result = await self._runner_fn()
            # Real syncer exposes an int `new_items` (count of downloads); the
            # demo result exposes a `new_items_downloaded` bool. Prefer the count.
            new_items = int(
                getattr(result, "new_items", getattr(result, "new_items_downloaded", 0))
            )
            # Albums deferred because the per-sync download limit was reached.
            remaining = int(getattr(result, "skipped_for_limit", 0))
            # Purchases Bandcamp won't serve yet (unreleased pre-orders). The
            # skip happens inside bandcampsync on a logger we silence, so
            # without this the sync just reports "0 new items" (#351).
            preorders = int(getattr(result, "deferred_preorders", 0))
            # Items bandcampsync gave up on. It records each, logs it on a logger
            # the feed doesn't mirror, and carries on with the next — so without
            # this a full disk reads as a clean sync (#987). The demo has none.
            failures = list(getattr(result, "sync_errors", []))
        except background.Stopped:
            return
        except Exception as e:
            # `activity.error` below is the feed entry, with the reason in it.
            log.exception("sync failed", extra=_LOG_ONLY)
            error = str(e)
        finally:
            with self._lock:
                self._status.state = "idle"
                self._status.finished_at = datetime.now(UTC)
                self._status.last_error = error
                self._status.new_items = new_items
                self._status.current_item = ""
                self._status.done = self._status.total = 0
        if error:
            await activity.log_async(
                self.jobs.store.events, partial(activity.error, f"Bandcamp sync failed — {error}")
            )
        else:
            plural = "" if new_items == 1 else "s"
            msg = f"Bandcamp sync finished — {new_items} new item{plural}"
            if remaining:
                msg += f"; {remaining} more reached the per-sync limit — run Sync again"
            if preorders:
                msg += (
                    f"; {preorders} pre-order{'' if preorders == 1 else 's'} "
                    "not released yet — each sync retries them"
                )
            if failures:
                await activity.log_async(
                    self.jobs.store.events,
                    partial(activity.error, msg + _failures_clause(failures)),
                )
            else:
                await activity.log_async(self.jobs.store.events, partial(activity.info, msg))
