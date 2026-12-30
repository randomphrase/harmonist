"""The user-facing activity feed — action outcomes plus mirrored WARNING/ERROR
log records so background failures are visible.

Durability lives in `activity_store` (a shared SQLite store, issue #33): `record()`
appends there tagged `source="activity"`, and `recent()` reads those rows back, so
the feed survives a restart. This module keeps the public API (`record`, `recent`,
`Event`, `clear`, `install_log_handler`) and adds the log mirroring on top.

Thread-safe: the store serialises appends; the sync / reconcile runners record from
worker threads.
"""

from __future__ import annotations

import contextvars
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from . import activity_store, event_store
from .activity_store import Level, Source


@dataclass(frozen=True)
class Event:
    ts: datetime
    level: Level
    message: str
    # The album this event was about, if any — carried through so the feed can
    # link the entry to that album (#65). An id recorded here is a snapshot: it
    # can go stale when reconcile rewrites an album's identity, so readers must
    # resolve it rather than trust it (see `_find_album`).
    album_id: str | None = None
    # The album's human name, frozen when the event was written. Rendered as the
    # entry's album column; `album_id` only decides whether it's a link.
    album_label: str | None = None
    # The action that produced this entry — the key its audit detail hangs off (#84).
    action_id: str | None = None
    # Which sink wrote it. Only meaningful when the caller asked to include audit
    # rows: the feed renders those differently (technical, monospace) because
    # they're raw forensics rather than a user-facing outcome.
    source: Source = Source.ACTIVITY
    # The store row this came from, carried so a reader can key something to
    # THIS entry rather than to the action it belongs to (#572). The feed hangs
    # an action's audit detail off one chosen entry, and an action may write
    # several; `action_id` cannot tell them apart, which is how the detail came
    # to be printed under every one of them. `None` only for an Event built by
    # hand — everything `recent()` returns carries it.
    id: int | None = None
    # The artist page this event was about, and the artist's name when it was
    # written: `album_id` and `album_label` for artists (#981).
    artist_id: str | None = None
    artist_label: str | None = None


log = logging.getLogger(__name__)
_LOG_LEVELS = {
    Level.INFO: logging.INFO,
    Level.WARNING: logging.WARNING,
    Level.ERROR: logging.ERROR,
}


async def record_async(
    store: event_store.Events,
    message: str,
    level: Level = Level.INFO,
    *,
    album_id: str | None = None,
    album_label: str | None = None,
    artist_id: str | None = None,
    artist_label: str | None = None,
) -> None:
    """Await durable Activity recording without occupying a file worker."""
    message = (message or "").strip()
    if not message:
        return
    event = activity_store.EventWrite(
        message, level, Source.ACTIVITY, album_id, album_label, artist_id, artist_label
    )
    # Emit before awaiting: cancellation after SQL acceptance must not lose the
    # server-log copy. The store still owns the accepted database write.
    log.log(_LOG_LEVELS.get(level, logging.INFO), "%s", message, extra={"_activity": True})
    await store.append(event)


@dataclass
class _LogCapture:
    events: list[activity_store.EventWrite] = field(default_factory=list)


_capture: contextvars.ContextVar[_LogCapture | None] = contextvars.ContextVar(
    "activity_log_capture", default=None
)


async def log_async[T](store: event_store.Events, emit: Callable[[], T]) -> T:
    """Format Activity/log messages synchronously, then await their recording.

    The synchronous logging API cannot await. Capture only this call's mirror,
    preserving logger/handler filters, formatting and exception information;
    restore normal logging before awaiting existing bounded database admission.
    The callback only formats Activity/log output: never a file mutation, audit
    intent or general workflow. All its records are owned as one accepted batch.
    """
    capture = _LogCapture()
    token = _capture.set(capture)
    try:
        return emit()
    finally:
        _capture.reset(token)
        await store.append_many(capture.events)


def record(
    message: str,
    level: Level = Level.INFO,
    *,
    album_id: str | None = None,
    album_label: str | None = None,
    artist_id: str | None = None,
    artist_label: str | None = None,
) -> None:
    """Append an event to Activity and send a copy to the server log.
    `album_id` ties the event to an album for
    per-album history (#33); None when it isn't about one album. `album_label`
    is that album's display name, stored so the entry stays readable after the
    id stops resolving (#65). `artist_id` and `artist_label` do the same for an
    artist page (#981). Safe to call from any thread."""
    message = (message or "").strip()
    if not message:
        return
    _append(message, level, album_id, album_label, artist_id, artist_label)
    # The mirror skips this record because we already stored it.
    log.log(_LOG_LEVELS.get(level, logging.INFO), "%s", message, extra={"_activity": True})


def _append(
    message: str,
    level: Level,
    album_id: str | None,
    album_label: str | None,
    artist_id: str | None = None,
    artist_label: str | None = None,
) -> None:
    if (capture := _capture.get()) is not None:
        capture.events.append(
            activity_store.EventWrite(
                message, level, Source.ACTIVITY, album_id, album_label, artist_id, artist_label
            )
        )
    else:
        activity_store.append(
            message=message,
            level=level,
            source=Source.ACTIVITY,
            album_id=album_id,
            album_label=album_label,
            artist_id=artist_id,
            artist_label=artist_label,
        )


def info(message: str, *, album_id: str | None = None, album_label: str | None = None) -> None:
    """Record an info-level activity event (logging-style shorthand for record())."""
    record(message, Level.INFO, album_id=album_id, album_label=album_label)


def warning(message: str, *, album_id: str | None = None, album_label: str | None = None) -> None:
    """Record a warning-level activity event."""
    record(message, Level.WARNING, album_id=album_id, album_label=album_label)


def error(message: str, *, album_id: str | None = None, album_label: str | None = None) -> None:
    """Record an error-level activity event."""
    record(message, Level.ERROR, album_id=album_id, album_label=album_label)


def from_stored(event: activity_store.StoredEvent) -> Event:
    """Present one stored record with its complete album and artist attribution."""
    return Event(
        ts=event.ts,
        level=event.level,
        message=event.message,
        album_id=event.album_id,
        album_label=event.album_label,
        action_id=event.action_id,
        source=event.source,
        id=event.id,
        artist_id=event.artist_id,
        artist_label=event.artist_label,
    )


def recent(limit: int = 100, *, offset: int = 0, include_audit: bool = False) -> list[Event]:
    """Most-recent-first list of up to `limit` activity events.

    `include_audit=True` interleaves the raw audit records too. Worth having as
    an opt-in rather than only inside an entry's "what changed" disclosure:
    audit rows written OUTSIDE an action scope (the post-sync surrender pass, for
    instance) have no `action_id`, so no disclosure can ever show them — without
    this they are reachable from nowhere in the UI.
    """
    source = None if include_audit else Source.ACTIVITY
    return [from_stored(e) for e in activity_store.recent(limit, source=source, offset=offset)]


def clear() -> None:
    """Drop all stored events (used by tests / demo reset)."""
    activity_store.clear()


def _extra(rec: logging.LogRecord, name: str) -> str | None:
    """What a log record says for the feed via `extra=`, or None.

    A call site that knows which album it is talking about says so —
    `log.warning(..., extra={"album_id": ..., "album_label": ...})` — and the
    mirrored entry then joins that album's history instead of floating in the
    global feed attributed to nothing (#260). The mirror used to call
    `record(msg, level)` and nothing else, so *every* mirrored line landed with
    a NULL album and `album_history`, which selects by id, could never find it.
    `artist_id` and `artist_label` do the same for an artist page.

    `activity_message` is the entry's text where the log line's own won't do:
    the server log has to give an ID, which the feed links by name instead.

    Opt-in on purpose: most WARNING+ records genuinely aren't about one album
    or artist, and they go on mirroring unattributed exactly as before.

    Type-checked rather than trusted, because `extra` is an arbitrary dict — a
    caller passing a `Path` or an `Album` here would otherwise put a non-string
    into a TEXT column and break the reader, far from the call site that did it.
    """
    value = getattr(rec, name, None)
    return value if isinstance(value, str) else None


class _ActivityLogHandler(logging.Handler):
    """Mirror harmonist log records (WARNING+) into the activity feed so
    background failures (sync errors, skipped albums, …) are visible."""

    def handle(self, rec: logging.LogRecord) -> bool:
        if _capture.get() is not None:
            # A captured mirror performs no SQL and has no shared mutable state.
            # Do not wait for a synchronous writer holding this handler's lock.
            filtered = self.filter(rec)
            if filtered:
                self.emit(filtered if isinstance(filtered, logging.LogRecord) else rec)
            return bool(filtered)
        return super().handle(rec)

    def filter(self, rec: logging.LogRecord) -> bool | logging.LogRecord:
        # Filter before Handler.handle takes the I/O lock. Even a log-only
        # diagnostic would otherwise wait behind another thread's SQLite write.
        if getattr(rec, "_activity", False):
            return False  # already recorded via record(); don't loop it back
        if getattr(rec, "_diagnostic", False):
            # A measurement, not news. The feed is what Harmonist DID — actions
            # and the failures that interrupted them — and a line saying an
            # album took twelve seconds to read is neither: nothing went wrong,
            # nothing was lost, and there is nothing for the user to act on.
            #
            # Load-bearing, not tidiness. `timing.warn_if_slow` (#300) fires on
            # a threshold, so under exactly the conditions worth investigating
            # (#299) it fires on every album page view — and the feed would fill
            # with rows about its own slowness. That is #272's shape: a notice
            # reporting a recurring condition rather than a change.
            return False
        return super().filter(rec)

    def emit(self, rec: logging.LogRecord) -> None:
        try:
            msg = _extra(rec, "activity_message") or rec.getMessage()
        except Exception:
            return
        level = Level.ERROR if rec.levelno >= logging.ERROR else Level.WARNING
        # The original log line already went to the server handler.
        if message := msg.strip():
            _append(
                message,
                level,
                _extra(rec, "album_id"),
                _extra(rec, "album_label"),
                _extra(rec, "artist_id"),
                _extra(rec, "artist_label"),
            )


_handler_installed = False


def install_log_handler() -> None:
    """Attach the log->activity mirror to the `harmonist` logger. Idempotent
    (create_app may run many times in tests)."""
    global _handler_installed
    if _handler_installed:
        return
    handler = _ActivityLogHandler(level=logging.WARNING)
    logging.getLogger("harmonist").addHandler(handler)
    _handler_installed = True
