"""Work the status bar shows while it runs (#757, #786).

A job that works through the library registers a label and its progress here,
and `/status` reports whatever is running, plus the closing line of the last job
to finish. One register rather than a runner, endpoint and status-bar branch per
job: a new bulk job only has to call `job()` to be visible, so the next one is
not forgotten the way the startup update check, the Settings re-check and the
artwork warm-up were.

File writes use the same register with foreground priority and a current file,
so background scans cannot hide the progress of a tag or artwork change.

Not for the routine ten-minute checks. Each tick asks about a handful of albums,
and showing it would flash the bar six times an hour over nothing a person is
waiting for, the noise #349 took out of the log.
"""

from __future__ import annotations

import itertools
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import monotonic
from typing import Any

_REFRESH_SECONDS = 30


@dataclass
class Job:
    label: str
    total: int
    done: int = 0
    foreground: bool = False
    item: str | None = None
    #: What the bar says once the job ends, or None for nothing to say. Set by
    #: the job, which knows its result; left unset when it fails, so a failure
    #: never reads as a result.
    closing: str | None = None
    #: The closing line's verb and level, where the label and "info" don't say
    #: them (#1053): one album's write ends "Matched" or "Tagging failed", and a
    #: failure stays in the bar until something replaces it, as an action's does.
    closing_verb: str | None = None
    closing_level: str = "info"
    #: The job this one runs inside, if any (`_enclosing`).
    parent: Job | None = None
    # When a job that batches its redraws next sends them, and those it owes.
    # Its writes add theirs from worker threads, so both are read under _lock.
    _refresh_at: float | None = None
    _pending: set[Callable[[], None]] = field(default_factory=set)

    def advance(self, n: int = 1) -> None:
        with _lock:
            self.done += n
        self._send_due()

    def _send_due(self) -> None:
        """Send the redraws owed, once an interval has passed."""
        with _lock:
            now = monotonic()
            if self._refresh_at is None or not self._pending or now < self._refresh_at:
                return
            owed = self._take()
            self._refresh_at = now + _REFRESH_SECONDS
        for notify in owed:
            notify()

    def _end_batch(self) -> None:
        """Send what's still owed, and hold no more back. Writing a file can
        outlast the pass that began it (#1389), with nothing then to send its."""
        with _lock:
            self._refresh_at = None
            owed = self._take()
        for notify in owed:
            notify()

    def _take(self) -> set[Callable[[], None]]:
        owed, self._pending = self._pending, set()
        return owed

    def items[T](self, items: Iterable[T], name: Callable[[T], str]) -> Iterator[T]:
        """Name the file being processed; count it after its iteration completes.

        A skipped file still advances. An exception leaves cleanup to job(),
        without claiming the failed operation finished.
        """
        for item in items:
            with _lock:
                self.item = name(item)
            yield item
            with _lock:
                self.done += 1
                self.item = None
            self._send_due()


_lock = threading.Lock()
_running: list[Job] = []
_finished: dict[str, Any] | None = None
_seq = itertools.count(1)


#: The job this context is running inside, so a job started within another is
#: shown as its step (#815): an album's Tagging inside Applying updates. A
#: ContextVar, so a job on another thread is never mistaken for a step.
_enclosing: ContextVar[Job | None] = ContextVar("progress_enclosing", default=None)


def defer_refresh(notify: Callable[[], None]) -> bool:
    """Batch redraws only for the job publishing this change: a warm-up's album
    (#1341), or an artist's NFO in a pass writing many (#1389).

    What changed is already in the list a page is drawn from. Keep progress live
    and let unrelated requests notify immediately, even while the job is
    running. Callbacks take the publisher's lock, so run them outside both that
    lock and the progress lock.
    """
    current = _enclosing.get()
    if current is None:
        return False
    with _lock:
        if current._refresh_at is None:
            return False
        current._pending.add(notify)
    return True


@contextmanager
def job(
    label: str, total: int, *, foreground: bool = False, batch_refreshes: bool = False
) -> Iterator[Job]:
    """Show `label` with `done`/`total` in the status bar while the block runs.

    With batch_refreshes, each item done sends pending redraws if an interval
    has passed, and leaving the block sends any still owed, even on early exit.
    """
    global _finished
    current = Job(label, total, foreground=foreground, parent=_enclosing.get())
    if batch_refreshes:
        current._refresh_at = monotonic() + _REFRESH_SECONDS
    token = _enclosing.set(current)
    with _lock:
        _running.append(current)
    try:
        yield current
    except BaseException:
        with _lock:
            _running.remove(current)
        raise
    finally:
        _enclosing.reset(token)
        current._end_batch()  # Even a stopped or failed pass may have published changes.
    with _lock:
        _running.remove(current)
        if current.closing is not None:
            _finished = {
                "seq": next(_seq),
                "label": current.closing_verb or label,
                "message": current.closing,
                "level": current.closing_level,
            }


def status() -> dict[str, Any]:
    """Running jobs, oldest first, and the last closing line with its sequence
    number, which is how the bar tells a new line from one it has shown.

    A job running inside another is reported as that job's `step` rather than
    alongside it, and lends it its foreground priority: a file write inside a
    bulk job is still a file write the bar must not hide."""
    with _lock:
        jobs = []
        for j in _running:
            if j.parent is not None:
                continue
            step = next((c for c in reversed(_running) if c.parent is j), None)
            if step is not None and j.foreground:
                # An accepted page write owns its completion, but its actual
                # file operation is the progress a person is waiting for.
                # A bulk pass still shows its album count with a nested step.
                j, step = step, None
            jobs.append(
                {
                    "label": j.label,
                    "done": j.done,
                    "total": j.total,
                    **({"item": j.item} if j.item is not None else {}),
                    # An open page waits for its redraws, rather than follow the
                    # Inbox's count from one poll to the next (#1389).
                    **({"batching": True} if j._refresh_at is not None else {}),
                    **({"foreground": True} if j.foreground or (step and step.foreground) else {}),
                    **(
                        {"step": {"label": step.label, "done": step.done, "total": step.total}}
                        if step is not None
                        else {}
                    ),
                }
            )
        return {
            "jobs": jobs,
            "finished": dict(_finished) if _finished is not None else None,
        }


def reset() -> None:
    """Forget every job, for tests."""
    global _finished
    with _lock:
        _running.clear()
        _finished = None
