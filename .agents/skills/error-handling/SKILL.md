---
name: error-handling
description: Handle failures in Harmonist. Consult before writing an except clause or fallback, and when deciding how upstream outages and internal faults should appear in server logs, Activity and History.
---

# Error handling

Harmonist runs **unattended**. It's a container on a NAS that syncs, tags and
rewrites files while the user is asleep, and they may not open the UI for weeks.
That single fact drives everything here: an error nobody sees is an error nobody
fixes, and by the time it surfaces the evidence is usually gone.

## 1. Never let a failure look like a legitimate result

This is the rule that matters most, and the easiest to break by accident.

```python
except sqlite3.Error:
    return []          # ← a broken database now looks like an empty one
```

The caller renders "Nothing recorded for this album yet". That is not a
degraded answer, it's a **wrong** one — the UI now asserts something false about
the user's library, confidently.

The same shape, worse: `resolve_alias` returning `None` on error means "this id
was never superseded", so `_find_album` concludes the album doesn't exist. One
transient DB error and the user is told their album is gone.

Both were real (`activity_store`, fixed in #104), and the fix is the pattern to
copy: a **typed error for "I couldn't tell"** — `StoreUnavailableError` — raised
by every read, caught at the route, rendered as *"History unavailable … this does
not mean nothing was recorded"*. Three properties make it work:

- The failure has its **own type**, so a caller can't confuse it with a result.
- The route **degrades the section, not the page**: the album page still renders
  its tracklist and actions, and the polled feed doesn't 500 in a loop.
- A partial answer is **discarded**, not shown. Half a feed presented as the
  whole feed is the same lie in miniature.

Before writing a fallback value, ask: **can the caller tell this apart from
success?** If not, don't return it — propagate.

## 2. Three categories, three rules

**The user's actual work** (tag this album, sync, write a sidecar) — let it
fail. Propagate, and let the route turn it into a visible error. A half-done
tagging run that reports success is worse than one that stops.

**Incidental to that work** (recording an activity line, warming a cache,
firing a progress callback) may fail independently. Let the main operation
continue where safe and log the failure at the boundary that handles it.

**Genuinely moot** — the rare case where nothing is wrong and nothing is lost.
`request_scan()` after the event loop has closed is the model: the app is
shutting down, a rescan is meaningless, and the no-op is *the correct
behaviour*, not a swallowed failure. These need a comment saying why the
operation is moot; if you can't write that sentence, it's category two.

## 3. Keep expected failures visible and reserve tracebacks for faults

**An [upstream service](../../../docs/design/external-services.md) can be
unavailable.** For a handled timeout, failed connection, TLS verification
failure or busy server, log one WARNING line per failed check. Include the
operation, service, affected ID, reason and retry delay if known. Log at
the boundary that handles the failure so a client's internal retries don't
all repeat it. Keep backoff and recovery messages. Preserve the last good
answer and its timestamp. A service's documented “no result” is a separate
outcome.

- Use an HTTP status or a safe transport reason. Some HTTPX exceptions
  have an empty message, so include the exception type when needed. Keep
  credentials, signed URLs, response bodies, fingerprints and lyrics out
  of diagnostics. See `upstream.py` and `artwork_updates.sweep` (#1310).
- Keep the cause with `raise ... from ...`. Omit `exc_info` for expected
  request failures. A blanket rule for a whole exception family can hide
  a defect. For instance, `CoverArtError` also covers a local cache file
  that couldn't be removed.
- **Unexpected faults need a traceback** where safe. Use `log.exception()`
  or pass the exception as `exc_info` when logging later. Use ERROR for
  lost data, failed writes and work that stopped. In a loop, keep the first
  traceback and count repeated faults. If a user action fails, report the
  outcome even when the cause was a routine outage.

Check the [Activity mirror](../event-recording/SKILL.md#1-two-sinks--pick-deliberately)
separately. A self-recovering check may deliberately use `_diagnostic` to
stay out of Activity. Preserve any escalation for a prolonged outage and
avoid duplicate entries on a repeat poll. Test the warning and the stored
outcome independently, with a local fault as a control for the traceback.

## 4. Catch the exception you mean

`except Exception` catches typos, `KeyboardInterrupt` subclasses in some code
paths, and bugs you'd rather find in a test. Name the failure you're actually
tolerating: `sqlite3.Error`, `OSError`, `httpx.HTTPError`, `mb_lookup.MBError`.

A broad catch is defensible at a **boundary** — one background pass shouldn't
die because one album is malformed — but then say so, log it, and keep going
with the rest. That's `reconcile_pending_orphans`'s per-album `except`, which is
correct: it logs, counts the failure, and reports it in the summary.

## 5. The audit log is the worst place to be quiet

Its entire value is the claim *"if it isn't here, it didn't happen."* A
silently-dropped audit record doesn't just lose one line, it makes every other
line untrustworthy — you can no longer reason from an absence.

So: an audit write may not abort the operation it describes (category two), but
a failure to record **must** be an ERROR in the log. If Harmonist is writing to
your files and failing to record it, that is exactly the thing you'd want to
know about.

## 6. Degrade visibly, never silently

`activity_store.init()` is the pattern to copy: it refuses a database it can't
understand, falls back to in-memory, and **logs loudly** that history will not
persist. The app still starts; the user is told what they've lost.

The failure mode to avoid is degrading into a state that looks normal. If
Harmonist is running without durable history, the user should be able to find
that out without reading source.

## Before you commit

1. Does any `except` return a value a caller could mistake for success?
2. Is every catch either loud, or accompanied by a comment saying why the
   operation is genuinely moot?
3. Are you catching a named exception rather than `Exception`?
4. If this fails at 3am on a NAS, how does the user ever find out?
