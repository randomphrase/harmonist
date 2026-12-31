# What is stored where

Harmonist keeps three kinds of state, and each lives where its lifetime and its
readers put it:

| What | Where | Why there |
|---|---|---|
| What the user decided about an album, and its link to a release and a purchase | The **sidecar**, `.harmonist.json`, in the album's folder | It travels with the music. Move, copy or back up the folder and the decisions go with it. |
| What Harmonist did and what it learned from external services | **`activity.db`**, SQLite in the config folder | Append-only history and caches, polled constantly, and nothing a user would want inside their music folders. |
| What has been downloaded from Bandcamp | **`ignores.txt`** in the config folder | It's bandcampsync's own record, and bandcampsync is what downloads. |

Everything else is either derived or held in memory and rebuilt.

An accepted Settings save keeps its file, live configuration and Activity outcome
together even if the browser disconnects. Saves are serialized through that
completion: a form that omits a newer setting must keep the latest saved value,
not an older value it read while another save was waiting for disk. Purchase
decisions likewise finish their file and in-memory changes with their outcome.
Their local work has separate bounded capacity from library reads, so those reads
cannot consume the capacity needed for settings status and health checks.

A stalled music mount should not trigger a restart of a healthy server. The
health check gives mount diagnostics 250 ms and marks a reused result with
`X-Harmonist-Music-Probe: cached` and its age in seconds in
`X-Harmonist-Music-Probe-Age`. The startup write check supplies the first
result. A slow probe retains its own single worker until it returns, so
repeated checks cannot exhaust settings or library capacity. Even a late
result refreshes the diagnostics for the next check.

## The sidecar

### Why a file beside the music, not a database

The sidecar holds the only things about an album that its tags can't: which
purchase it came from, and what the user decided. Keeping them beside the audio
means they survive anything that happens to Harmonist: a lost config folder, a
fresh install, the library mounted on a new machine. The scan reads them along
with the tags it reads anyway, and there's no second store to keep in step with
the folders.

The cost is that sidecars live on the user's hardware, beyond reach. There is no
migration runner and no way to fix a bad format change after release, so the
sidecar is treated as a published interface with no version negotiation:

- **The schema version is a hard gate, and it stays at 1.** A sidecar with any
  other version is refused, which makes every album vanish. Bumping it is a last
  resort needing explicit sign-off.
- **Unknown keys are ignored.** That's what keeps change cheap: a new field is
  compatible in both directions, and a retired field just stops being read.
  Renaming or repurposing a field is not compatible, and isn't done.
- **Defaults are omitted when written**, so a person debugging their own library
  sees only the fields that say something.

The `sidecar` skill covers the mechanics of changing a field.

### What earns a place in the sidecar

A field must record a **decision or observation that can't be re-derived**, have
a **reader that changes what the user sees**, and not duplicate something
recorded more authoritatively elsewhere. The last test is the one most often
missed: the expected track count passed the first two and was still removed
(#195), because every tagged file already carries it.

Status fields fail the first test by definition; see
[principles](principles.md#state-is-derived-never-stored). Audit-like
breadcrumbs ("matched via barcode on…") belong in `activity.db`.

### The fields

| Field | Why it exists |
|---|---|
| `store_url` | Where the album was bought. It is evidence of provenance for matching, and the key Bandcamp linking starts from. Any store Harmony understands; the store is read from the host. |
| `bandcamp.item_id`, `band_id` | The purchase this album is linked to: what Re-download fetches, what keeps a sync from downloading it again, and Bandcamp evidence for the [origin](tagging.md#the-origin). |
| `bandcamp.candidate_item_ids` | Several purchases could be this album and nothing exact tells them apart. Recorded instead of guessing one, and enough to take the album out of Needs Linking. |
| `bandcamp.is_private` | Bandcamp said the purchase is private, so its URL is never offered to MusicBrainz or Harmony. Absence doesn't mean public. |
| `bandcamp_downloaded` | Harmonist itself downloaded these files. The only proof of download provenance that doesn't depend on tags; see [contributions](contributions.md). |
| `origin_override` | The owner's knowledge of where the current audio came from, which inherited tags cannot recover. Overrides detection for display and contribution checks; absent means automatic, while Unknown is an explicit choice. Re-download keeps it in the archive, not the replacement. |
| `mb_release_id` | The confirmed release. Its presence is what separates Needs MBID from everything after it. |
| `temp_uid` | A stable album ID until a release is confirmed. Parts of a multi-folder album share it while its match is reconsidered, so clearing the release doesn't split the decision into several albums. Exactly one of this and `mb_release_id` is set. |
| `mb_match_candidate` | A suggested release awaiting the user, with the comparison that justified it. Also carries why it was suggested, when that's a possible mis-tag or a surrender, and `found_by`: how it was found (store URL, barcode, name search, release group, MBID, undo). That is the breadcrumb rule above, not an exception to it: the lookup and the confirm are separate requests, so the suggestion carries the fact until the confirm writes it to `activity.db`, and it goes with the suggestion (#639). |
| `tagged_at` | When Harmonist last tagged the files, so a later change by another tool can be noticed. |
| `added_at` | When Harmonist first met the album, shown on its page and used for the Library's seven-day New badge and filter regardless of source. Both use the same age decision; an unknown date does not imply a recent addition. |
| `purchase_unavailable` | The user accepted that there is no Bandcamp purchase to link. Without it the album would be surrendered again on every full sync. |
| `tracks_unavailable` | The user accepted an incomplete album as finished ("Don't warn me about this"). It removes the Library completeness badge and excludes the album from the Incomplete filter, while the album page keeps a neutral reminder and a way to reverse the choice. It doesn't change the state: the album really is short. The label describes what the control does rather than claiming the tracks can't be had, because the user can't know that (#245, #720). |
| `included_pregaps` | The owner's decision that track 1 includes a pregap. Each entry names the release, pregap and track-1 IDs and the duration and track total at acceptance. Those last two scope the decision to the reviewed rip; they are not metadata to write back. A changed duration or tagged layout cannot re-derive what the owner accepted before it changed. Scans credit only an applicable pregap, and the assignment editor can reverse the decision. |
| `accepted_release_id` | The release the user says they bought, when the evidence suggested another. Keyed to the release rather than a flag, so matching a different release lapses it by construction. Changing the Origin choice also clears it because the source evidence has changed. |
| `mismatch_dismissal` | The matched release and candidate evidence the user chose to set aside. This historical decision cannot be reconstructed from today's MusicBrainz data: new candidate evidence renews the warning, unrelated edits do not. Absent on older sidecars, whose explicit acceptance retains its meaning. |
| `video_media` | Which of the release's media are video, the one release fact the files can't carry, since the missing discs have no files. `null` means not asked and `[]` means asked and none, a distinction that stops a video-free release being asked about forever. |
| `borrowed_artwork` | Archive images Harmonist wrote as stand-ins because the release had no front of its own: the release group's or another release's, each with the listing it came from and the release it stood in for. The bytes look the same whether an image was borrowed for want of one or chosen over the release's own, and only a borrowed one should give way when the release gets a front (see [artwork](artwork.md#a-stand-in-gives-way)). Held only while the album carries the image and is matched to that release, so a rematch or a different choice lapses it. |
| `downloaded_at` | The historical download timestamp, shown on the album page. Linking can also set it, so it cannot establish when an album was added. |
| `notes` | Legacy. Written and carried, but nothing reads it. |
| `artwork_watch` | The user's request for alternatives on a particular release, including smaller images. Applying artwork ends it; a rematch lapses it. This intent cannot be recovered from the files. |
| `artwork_rejected` | CAA upload IDs the user excluded from suggestions for this album. The picker can restore each one; the same ID is excluded through every listing. |
| `kept_lyric_copies` | **Keep both** is a listener preference that the audio alone cannot supply. Each MusicBrainz release track in the file’s folder can remember a fingerprint of its reviewed copies. Changed words or timing can merit another review. |
| `lrclib` | Each MusicBrainz release track in the file’s folder can have a `source` or several `copy_sources`, alongside `rejected` versions. Two copies with identical words can have different sources. A hash of the ID3 frame’s language and description, or of the tag and position within it for repeated values, distinguishes their credits without storing the text. The audio alone cannot identify the provider record or the listener’s preferences. A record ID and lyrics digest identify a version. The source also records the release to prevent a rematch inheriting the link. A translation can differ from the work. The source keeps the chosen `languages` when the lyric tag lacks a language field or can only say `mul` for a multilingual text. |

### Which fields are audited

A change to a field recording identity, provenance, a user decision, or an
observation that changes how the album is classified is recorded in the audit
log, since if it moved behind the user's back they'd need to know what it was. A suggestion is not audited: it's rewritten on every re-check, and would
bury the real changes. The timestamps are covered by the events that set them.

## `activity.db`

One SQLite file holds several stores with one thing in common: they're
Harmonist's own record and cache, not the user's data, so nothing about them
belongs in a music folder.

Async provider caches, artist lookups and synchronous file writers share that
database. Separate connections let a SQLite wait release the request's event loop
without holding a file or MusicBrainz worker. They also share the same RAM-only
database in demo mode or after startup falls back from an unavailable store: an
observation written into a private second database would be invisible to the page
reading it. Accepted work finishes before its async connection closes, keeping lookup
notes and the write they explain together through request cancellation.
Artist observations and cache operations remain owned while their connection
opens or SQLite waits for another writer. Cancelling the caller cannot turn a
queued write into an unowned task or let shutdown close its connection early. Keeping these waits
out of the file pool leaves its capacity available for NAS and image work.

Artwork rendering shares selected cache evidence for that read only. A reviewed
write checks current storage again: a page's older listing cannot authorize a
choice after the archive evidence changes. Interactive archive preparation also
precedes the album's write reservation, so a slow download does not hold write
capacity; the saved decision is checked against the album again under that claim.

Interactive bookmark writes share the album or artist write owner, so their
database change and Activity outcome stay together through cancellation and
shutdown. Their SQLite wait does not occupy a file worker. Cleanup following a
successful synchronous tag or NFO write explicitly joins the async store from
that accepted worker, retaining the file's reservation until cleanup finishes.
Stopping new admissions must still permit this completion work.

Async database admission is bounded: one operation executes and up to sixteen
wait on each connection. Further callers wait cancellably before acceptance,
so a busy database cannot accumulate an unbounded collection of owned tasks.
Reads and writes retain arrival order; prioritising either would let a stream
of one starve the other. A cancelled read that has not started is discarded,
because nobody needs its answer. Accepted writes and reads already using SQLite
finish before releasing their connection, including cursor cleanup and errors.
That boundary preserves observations through cancellation and prevents a demo
reset from closing a connection beneath an executing read. An operation uses
the connection it receives: entering the same owner again, or awaiting its
shutdown from inside the operation, would wait on itself.

Biography provenance used by an async artist read follows the same history and
exact-text attribution as the page. A failed history read cannot justify
replacing a biography, and a scan that overtakes provenance requires a fresh
local judgement before publishing news.

Artist listings share answers and provenance within each request, so the Inbox's
cards and count do not pay for separate database reads. That reuse ends with the
request: a persistent presentation cache would need invalidation for every NFO
write, lookup and history change. History retrieval is separate from its
filesystem-based Undo and picture checks, so a SQLite wait does not consume a
file worker and a listing does not check Undo availability just to credit text.

Event recording shares the existing owned database connections and their bounded
admission. Waiting for Activity or audit storage therefore leaves file capacity
available for the NAS. Synchronous file writers join that completion explicitly:
an intent must be recorded before mutation, and an audit row must exist before its
Undo detail can refer to it. Those workers drain before storage closes.

Per-file Undo detail and album identity aliases belong to that same completion.
Releasing the folder or NFO after its file changes but before its history is saved
would let the next writer overtake evidence that cannot be reconstructed later.
Before-and-after values and source attribution are captured before waiting for
storage, so later changes to the caller's data cannot rewrite the recorded facts.
An NFO whose file changed but whose Undo detail could not be saved remains a
partial outcome; recording cannot pretend to roll back the file. Synchronous
file libraries retain their worker while joining the audit and History records
that must precede or accompany each mutation. The surrounding workflow awaits
cache evidence, preparation and inventory publication separately, so those waits
do not occupy a file worker.

An image resized during an artwork write has the same completion requirement:
its original/copy pair cannot be reconstructed from the resulting file. Retaining
the album until that pair is recorded and published in memory prevents the next
writer from treating the copy as an unrelated image. Lost durable provenance is
logged as an error; it cannot turn a completed file write into a failed one.

Cold copy/original reads share one owned load through publication. A database
reset or a newly recorded pair invalidates an older load, so delayed evidence
cannot erase a completed write or bring back the previous database's contents.
Page planning shares even a failed read within its request, avoiding one retry
per album; the next request retries. Accepted writers consult current evidence
instead of inheriting that page answer. The cache lock protects only in-memory
publication, never a database wait, and accepted file writers drain before the
shared reader closes.

Artwork retention reads current History at eviction time through the same owned
connection. A page snapshot or a separately cached protection set could miss a
newer replacement and discard the wrong backup. Parsing and grouping that
library-wide History stays with the bounded file worker, which retains its
accepted write through the read, eviction and audit completion. The existing
hard-cap policy still falls back loudly to oldest-first if History is unreadable.

Python's logging API is synchronous, but warnings also belong in Activity. An
async caller captures the Activity output of its synchronous message formatting,
then awaits that batch on the existing connection. This also holds for PAM
verification before route dispatch and during owner setup. The capture ends
before admission can suspend. It covers only messages and never surrounds
file mutations or audit intents. Event times,
identities and action correlation are captured where the event occurs, including
records deliberately outside an action. Discovery records and accepted-write
failures stay part of their owner's completion. Captured messages and diagnostics
excluded from Activity need no handler lock, so they cannot wait behind another
thread's SQLite write. Recording failures remain loud in the server log without
recursively attempting to store their own error.

The server log is a separate, best-effort copy. A slow container log driver
must not hold up a request, an audit intent or a database commit. One writer
keeps accepted lines and tracebacks in order. With 256 records waiting, new
server copies are dropped and counted until the writer can report the loss.
Shutdown allows two seconds to drain stdout. A stuck pipe can cost the last
lines at exit. Neither overflow nor shutdown discards Activity or audit rows.

- **Events**: the Activity feed and the audit log, append-only (see
  [history](history.md)).
- **Tag changes**: per-file before-and-after values for every tagging, which is
  what makes undo possible.
- **NFO changes**: the same for every write into an artist NFO, with the artist
  page each write moved the file away from, the article and Wikidata item a
  biography it filled in came from, and the picture it put beside the file, by
  name and digest, with its source and any it took the place of, the `<thumb>`
  addresses it changed, and the digest
  of a file it created or filled in as new (see
  [history](history.md#undoing-an-nfo-write)).
- **Album aliases**: old ID to new ID, recorded when an album is re-identified
  (see [the model](model.md#identity)).
- **LRCLIB timing checks** keep the last successful check against the version
  of the local file (below) and its release track and preferences. A dated miss
  saves another search after restart. A separate failure date leaves the last
  good answer intact. Candidate summaries, copy positions and digests identify
  the versions offered for review without storing the provider’s transcriptions.
  These observations can be rebuilt. The listener’s choices belong in the
  album’s sidecar.
- **Audio fingerprints, dated AcoustID answers and outstanding failures** for
  [audio inspection](external-services.md#acoustid). Each is an observation of
  one version of one file, so that is its key: device, inode, size and
  modification and change times. A path would lose it whenever a folder above
  the file was renamed or the library was mounted elsewhere, and every file
  would be decoded and looked up again (#1425). A release track's MBID would
  give two copies of a release one answer between them. Only Harmonist's own
  successful in-place metadata writes can carry forward an observation that
  matched just before the write. An outside edit might have replaced the audio.
  A failure can precede a fingerprint or follow a good answer. Keeping its date
  separately preserves the answer and prevents repeated retries after a restart.
  Agreement with the current assignment is always derived.

  A new version of a file replaces the record of the last. The record of a file
  that has gone is kept, since a scan of a disk that isn't mounted finds the
  same as one of a library the files have left. Clearing it would lose every
  answer and dismissal to a restart with the disk unplugged. What is kept is
  small, and can only ever match that file again.
- **Audio decoding gaps and their dismissal** belong to the same local file
  versions. A recording link can change or a lookup can succeed without
  repairing a damaged frame. Keeping the times separately makes the warning
  available after AcoustID is disabled and keeps it out of unrelated copies
  of the same release. Dismissal follows only the files the owner reviewed.
- **A dismissed artist folder warning** belongs to the artist's MBID and the
  exact pair of library-relative path and credited name. A digest preserves
  distinctions even between two encodings of the same accent. Changing either
  spelling can bring the warning back. Whether the owner wants a picture
  warning or an NFO created is a separate decision.
- **Dismissed Navidrome artwork warnings** belong to an artist and the
  local picture search the owner reviewed. An album can change that search,
  so storing the choice on the album would split one decision across several
  files. The artist ID anchors the choice. Only an unidentified NFO needs
  its library-relative path as a substitute. The search depends on where the
  albums and pictures sit within the library, so a changed layout can bring
  a warning back. Mounting the same files at a different path leaves that
  layout intact.
- **The MusicBrainz and Cover Art Archive caches** (see
  [external services](external-services.md)).
- **Artists as MusicBrainz last answered**, with when, and what the last
  biography and picture lookups found (#1022, #1020), a biography's text
  included (#1074). Never served in place of asking: it dates the artist page's
  MB checked, says why an NFO has no biography, or its artist no picture, and
  holds the biography an update offers until Apply writes it (see
  [external services](external-services.md#the-cache)). Harmonist's record of
  what it read, so not the NFO's to hold.
- **Ignored updates**: which albums the user muted, and against which version of
  the release (see [staying current](staying-current.md#ignoring-an-update)).
  Kept here rather than in the sidecar because muting fifty albums would
  otherwise be fifty audited writes into the music folders, each waking the file
  watcher. Artists' are kept beside them, by MBID and against the stored answer
  (#1078), in a table of their own, since the albums' is keyed by album.
- **Artists left without an NFO**: which the Inbox no longer offers to create
  one for, and Apply never does, by MBID, with when (#1186, #1381). Not in the
  file it's about, since there is no file, and not as an empty one either: an
  empty `artist.nfo` is how a user asks for one to be filled in. Creating an NFO
  for the artist, from the Inbox or their page, ends it, so an Undo that removes
  the file brings the card back.
- **Downloads waiting for a sync**: the purchases the user chose to Download,
  each with the listing its card showed, until a sync takes it up (#1243).
  Download is the one decision about a purchase with no other home: Match goes
  to the sidecar and `ignores.txt`, Don't download to `ignores.txt`, and a
  Download held only in memory was forgotten by a restart before the next sync,
  while Activity went on promising it. Not `ignores.txt`, which is
  bandcampsync's list of what to skip; a Download asks for the opposite. The
  listing is what lets the Inbox show it again, with its Undo, before any sync
  has seen the purchase.
- **Squished images**: which image each copy squished to fit was made from (see
  [artwork](artwork.md#an-image-over-the-size-limit-is-written-squished)). Keyed
  by image rather than album, since one front squished into every disc of a set
  is one fact.

Schema changes go through the `schema-migration` skill: migrations only ever
append, since a user's database can't be reached to repair.

An upgrade someone regrets has to be one they can leave, so a newer schema
isn't by itself a reason for an older Harmonist to refuse the file (#1178). The
file says two things about itself: how many migrations it has had, and the oldest
schema whose build can still use it. An added column or table changes only the
first, and nothing an older build reads. Until 1.36.1 there was one number for
both, so 1.36.0's two additions shut 1.35.0 out of a history it could have read
perfectly well. The second number lives in SQLite's `user_version`, because that
is where every release already shipped looks; the first has a table of its own.

Where a migration does more than add, the older builds lose the file, and a copy
of it from before the upgrade is kept beside it. Undoing a migration was the
alternative: the older build doesn't have the code for it, and the newer one
would have to be run once more, in a special way, by someone who wants rid of it.
A copy needs neither, at the price of what was recorded after the upgrade.

Two things kept in the config folder are files rather than rows, because they
hold images: **kept artwork**, the album and artist images Harmonist replaced (see
[artwork](artwork.md#a-backup-is-what-permits-a-replacement)), and the **Cover
Art Archive image cache**. Images would bloat a database that's read on every
feed refresh.

The image stores are siblings: undo backups in `artwork`, downloaded images in
`caa-cache` (#688). Keeping the disposable cache outside the backup store
makes their different backup and retention needs explicit. Upgrading moves only
the old nested cache, with one directory rename; the irreplaceable backups never
move. A conflicting destination or a failed rename stops startup rather than
choosing which images to discard or leaving a partially copied store.

## `ignores.txt`

bandcampsync's list of purchases it considers downloaded. Harmonist doesn't keep
a second list: a second record would have to agree with this one, and
bandcampsync reads this one. Linking an album already on disk adds its purchase
here, which is what stops the next sync downloading it again; Re-download removes
it.

bandcampsync reads the file when a sync starts and rewrites it whole at the end,
so it's edited only between syncs. That's why Re-download refuses to start
during a sync.

## Held only in memory

Some state is deliberately not persisted, because a restart can rebuild it and
the decisions that matter are already recorded somewhere durable:

- **Potential downloads**, purchases a sync couldn't match. The next sync finds
  them again. The user's decisions don't wait for it: Match goes to the sidecar
  and `ignores.txt`, Don't download to `ignores.txt`, and Download to
  `activity.db` until a sync takes it up.
- **Albums being re-downloaded.** The decision to re-download persists as a
  missing folder, a purchase removed from `ignores.txt` and its Download kept in
  `activity.db`, which together make the next sync fetch it, even one that only
  links. A restart in the seconds between the archive and the sync loses only
  the Inbox card, the album page's wait and the carried release.
- **The scan snapshot and its indexes** (albums by purchase, by URL, by slug) and
  **the state counts**. Each full scan rebuilds them, so drift from a missed
  update corrects itself. Between scans they're updated from the one place every
  sidecar write passes through, not by each caller remembering to.
- **Artist profiles** keep a digest of each biography. That lets the Inbox and
  update checks compare the text without holding every biography in memory or
  reopening every NFO. Only a matching History entry can supply both the old
  text and the credit needed to offer a replacement. The artist page reads
  the NFO itself, provided it still matches the file the scan saw.
- **Whether an update is available.** Recomputed from the cached release and the
  files, and rebuilt from the cache after a restart without any requests.

A JSON file for any of these would add a format, and a migration, for something
that can be recomputed.
