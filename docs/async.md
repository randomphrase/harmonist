# Async execution and ownership

Application workflows await provider and database I/O, submit blocking file work
to bounded workers, then publish the result. Small computations on values already
in memory stay ordinary synchronous calls. An `async def` defines where a workflow
can yield; it does not make the functions it calls non-blocking.

The [service design](design/external-services.md) explains the request budget and
cache policy. This guide describes the execution contracts behind that design.

## Choosing an execution boundary

| Work | Boundary |
| --- | --- |
| MusicBrainz, CAA, or database evidence | Await the owning client's/cache/store's async API. |
| Music filesystem reads, tag/image inspection, blocking dependency calls | Submit the synchronous step through `Jobs.io.run(...)`. |
| File steps inside an accepted album mutation | Use `Jobs.write_io` under its reservation. The reservation owns validation, recording and publication too. |
| Configuration files and process-local diagnostics | Use `Jobs.local_io`; music filesystem access can stall on a NAS and does not belong here. |
| Artist files and accepted NFO/picture writes | Use the corresponding `ArtistWork.io` and `write_io` pools. |
| Small rendering/formatting of prepared values | Call the pure helper directly. |

Worker capacity follows the actual thread until it returns. Cancelling its awaiter
cannot stop a filesystem operation or release that running slot early. Queued
work can still be cancelled before submission. `Workers.run` copies the action's
context into the worker, including its reservation and recording correlation.

Template rendering is not automatically pure: loading templates and some template
helpers touch files. The web `_file_response` boundary retains a worker for those
operations. Startup and standalone CLI code also have synchronous boundaries.
They are not examples to copy into an application coroutine.

[`reconcile_album_async`](../src/harmonist/reconcile.py) shows the split between
awaited evidence and bounded file steps. The web
[`_flash_response_async` and `_render_flash_response`](../src/harmonist/web/main.py)
show why identity lookup and Activity recording precede pure response rendering.

Gardener's startup check and the rescan and settings rechecks share one async
cache pass. It waits for idle requests on the loop before each assessment,
leaving file workers available. Only startup logs the initial library size,
periodic progress and elapsed time. The status bar separately counts the
updates visible after ignores and holds.

Artwork warm-up reads stored evidence in batches before dispatching image
inspection. The archive client can select a front URL from an HTTP response
already in memory. Decoding image bytes and reading or removing cached files
still need a worker. Standalone Apply keeps its bounded synchronous adapter,
and tagging workers can still read watched artwork from the cache.

## Choosing who owns completion

Cancellation of a caller, stopping admission, and disposing of resources are
different events. The owner decides which work may be abandoned and which has
already promised an outcome.

| API | Caller cancellation | Application shutdown |
| --- | --- | --- |
| `Jobs.start_async` | Synchronous admission returns immediately; the named pass belongs to Jobs. | Refuse new passes/repeats, cancel passive reads, and drain accepted passes. `background.items` stops before the next album. |
| `Jobs.read` | Cancel the read with its caller. Inside an executing album reservation, the reservation owns the read. | Cancel passive reads; retain evidence needed by accepted album completion. |
| `Jobs.respond` | Cancel the response task with its caller. Already executing workers/SQL retain their own cleanup. | Retain the response's resources until its task finishes. |
| `Jobs.complete` | The caller may leave; the accepted action continues with its action context. | Drain the action before closing its resources. Callers still serialize conflicting mutations. |
| `Jobs.start_write_async` / album `Reservation` | Once accepted, finish the album through publication. A directly awaited reservation defers cancellation until that completion finishes. | Refuse new reservations, drain accepted ones, then close write/file/storage resources. |
| `ArtistWork.lookup` / `write_async` | Lookups and writers waiting for acceptance cancel. After write acceptance, the caller may leave while the owned task completes. | Cancel lookups/waiting writers and drain accepted writes. |
| `Shared.run` | A reader may leave without cancelling the shared operation or its cache publication. | Stop passive operations. An operation retained with `completing=True` survives until its owning completions drain. |

`Jobs.complete` alone grants no album-folder exclusion. Album mutations need an
album reservation; artist mutations need artist write admission. Both retain the
current identity, audit/History, Activity and inventory outcome as part of the
accepted operation, rather than launching recording as detached tasks.

Shared-read promotion protects that shared task, not another cancellation owner
entered by its body. MusicBrainz cache fetches await their client directly. A
producer that independently registers a passive `Jobs.read` would need its own
completion contract before it could safely be promoted.

Shutdown order follows these dependencies. The application stops admission,
drains accepted jobs/writes and any owed final scan, then closes workers, storage
and provider clients. [`Shutdown`](../src/harmonist/async_shutdown.py) retains one
teardown task even if a caller waiting for shutdown is cancelled.

## Threads, locks and shared state

An `asyncio.Lock` protects tasks using one loop; it does not protect a synchronous
worker. Jobs admission, album reservations, scanner snapshots and progress still
cross thread boundaries. Their short `threading.Lock`/`Condition` sections protect
in-memory bookkeeping. Network, filesystem and database waits belong outside
those critical sections. Loop waiters are notified with `call_soon_threadsafe`
where a worker may publish the result.

Full scans and album refreshes build the next library view on a bounded worker.
Published directory and album lists are replaced as a unit, so readers can keep
using the previous view while the worker merges folders and builds indexes. A
competing refresh invalidates the prepared view. The worker then incorporates
the newer folders before publishing. A new assessment changes only observations,
so the worker can reuse the indexes. Both publication and assessment take the
snapshot lock before the title lock. Title rechecks and scan callbacks run after
both locks have been released.

Gardener reads the same immutable title membership when planning and validating
an album until the evidence changes. A page of cached MusicBrainz releases
updates membership as one batch. Even a first answer that agrees with the tags
invalidates a scan prepared with older evidence. Sidecar edits affect the next
tagging plan immediately, while rechecks use the albums already published by
the scanner.

`ContextVar` declarations such as `background._current`, `_stop` and the album
reservation are module-level keys, but their values follow the current execution
context. They are not one process-wide "current job". Named background passes
start with their own context; request completions preserve the initiating action.
The fallback album owner is process-wide and exists for standalone synchronous
callers. Application paths install their lifespan's `Jobs.writes` owner.

Harmonist serves one active library per process. The database target, provider
configuration and request budgets are shared by the loop and its workers.
Constructing the next application or resetting the demo library clears the
library indexes, automatic Apply holds, learned title groups, artwork observations
and retry history. Demo reset retains the running timer and live settings.
Running independent libraries concurrently requires separate processes.

Demo reset and named background passes exclude one another until the scanner
has retired the old snapshot. Reads can still finish. An answer from the old
database generation can return to its caller, but cannot populate the new
library's title or artwork caches. Publication and final writes must validate
current identity, generation and evidence after waiting.

Some synchronous helpers hide a cold read behind a warm cache. For example,
`derived.originals()` may read SQL or join the loop from a worker when cold.
Async planning awaits `derived.originals_async(store)` and supplies that answer
with `derived.using(...)`, including a degraded answer. The warm cache must not
be the reason code happens to work on the event loop. `Jobs.sync` is the explicit
worker-to-loop bridge for synchronous dependencies and rejects use on that loop.

## Tests that exercise these contracts

Orchestration tests attach Jobs to the running loop and install its application
and album-owner contexts. They call the production async workflow; a test helper
may adapt synchronous fixtures, but must not reproduce the workflow's algorithm.
Provider responses stay offline and file work uses temporary libraries.

Use events or held operations to establish the exact interleaving before checking
cancellation, shutdown or publication. Hold a worker and prove independent work
can still run; count provider requests; repeat transitions to check idempotence.
A timeout bounds a failure, while a sleep merely assumes the other task progressed.
See [the testing skill](../.agents/skills/testing/SKILL.md) for the repository's
test selection and red-first requirements.
