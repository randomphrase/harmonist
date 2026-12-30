# External services

## Which services does Harmonist contact?

MusicBrainz supplies the identities that connect the other catalogues. A
release ID leads to a cover, an artist ID to a picture, and an artist's
Wikidata link to a biography. Bandcamp supplies the owner's purchase history.
Tailscale PAM is the only authentication mode in which Harmonist itself
needs an outbound request.

The table includes optional integrations and gives the [default limits](../configuration.md).
Public reads need no login or API key. Wikimedia and fanart.tv also receive
the configured MusicBrainz User-Agent, including its contact address.

| Service and interface | Request and credentials | How Harmonist limits work | What it reuses |
| --- | --- | --- | --- |
| [MusicBrainz](#musicbrainz) WS/2 JSON | Public lookup by ID, store URL or search terms | One request per second including retries and redirects | Release and artist snapshots stay fresh for an hour. Searches stay live. |
| [Cover Art Archive](#the-cover-art-archive) and Internet Archive | Public listings by release or group ID and image downloads | Two connections on the shared async client. Background checks back off on failure. | Listings and cover checks for a week, including misses. 1 GB image cache. |
| [AcoustID](#acoustid) fingerprint lookup | Fingerprint, duration, application and personal keys | Manual and opt-in background checks share one queue, up to three requests per second with backoff | File fingerprints and dated recording links |
| [LRCLIB](#lrclib) search, preview and embedding | Title and track artist for a search, record ID for preview or verification. No key. | Explicit search, review, Apply or opt-in timing check. One request at a time with at least 750 ms between requests | Identical queries and IDs within a batch. Dated timing evidence without transcriptions |
| [Bandcamp](#bandcamp) via bandcampsync | Login cookies, fan ID, paging token and purchase requests | One purchase at a time, up to five automatic downloads per sync | Collection checkpoint and purchase decisions |
| [Wikidata](#wikidata-and-wikipedia) Action API | Public lookup by item ID | One query for all preferred languages, a separate one for the fallback picture | Biography lookup outcome by item and language preferences |
| [Wikipedia](#wikidata-and-wikipedia) Action API | Public lookup by article title and language | One request for introduction and revision | Text with the artist until applied, then in the NFO |
| [fanart.tv](#fanarttv-and-wikimedia-commons) music API v3.2 | Artist MBID, project key and optional personal key | On request for one artist, and in the background for two artists every ten minutes | Local picture, a record of the lookup, and the images offered for an artist, in memory for a week |
| [Wikimedia Commons](#fanarttv-and-wikimedia-commons) Action API | Public file lookup and image download | On a fanart.tv miss, or on request for one artist | As fanart.tv |
| [Tailscale PAM](#tailscale-pam) signing keys | Public request for the whole key set | At most one refresh every 30 seconds | Keys in memory for up to five minutes |

**Links the owner follows.** The browser opens
[Harmony](https://harmony.pulsewidth.org.uk/) with a store URL or barcode,
and opens MusicBrainz for [edits](contributions.md). Neither action gives
Harmonist the owner's credentials for those sites. A Qobuz or Deezer lookup
through Harmony runs outside Harmonist. Players such as Plex and Navidrome
read the resulting files independently.

### Access and content rights

Permission to call an API and permission to redistribute its results are
separate questions. These are the distinctions that affect the design, as of
December 2026. Each provider publishes its own terms.

| Source | What matters for reuse |
| --- | --- |
| MusicBrainz | The [public service](https://musicbrainz.org/doc/MusicBrainz_API) is free for non-commercial use. The [database licences](https://musicbrainz.org/doc/About/Data_License) are CC0 for core data and CC BY-NC-SA 3.0 for supplementary data. |
| Cover Art Archive | The [images](https://coverartarchive.org/) remain under their owners' copyright, independently of the release metadata. |
| AcoustID | The [free service](https://acoustid.org/webservice) is for non-commercial use. The [database](https://acoustid.org/database) is CC BY-SA 3.0 with the MusicBrainz mapping released under CC0. |
| LRCLIB | The [API](https://lrclib.net/docs) permits anonymous lookups. Its [terms](https://lrclib.net/terms) recognise third-party rights in lyrics. The preview credits LRCLIB and identifies the record. |
| Bandcamp | The [terms for fans](https://bandcamp.com/terms_of_use) cover personal, non-commercial use. The [acceptable use policy](https://get.bandcamp.help/en/articles/15263124-bandcamp-s-acceptable-use-and-moderation-policy) separately restricts scraping. |
| Wikidata and Wikipedia | [Structured data](https://www.wikidata.org/wiki/Wikidata:Licensing) is CC0. [Article text](https://foundation.wikimedia.org/wiki/Policy:Terms_of_Use#7._Licensing_of_Content) generally carries CC BY-SA 4.0. A biography keeps its source and revision in History. |
| fanart.tv | The [project conditions](https://github.com/randomphrase/harmonist/issues/1020) call for credit and exclude bulk downloads. [Image owners retain copyright](https://fanart.tv/terms-and-conditions/). |
| Wikimedia Commons | [Terms vary by file](https://commons.wikimedia.org/wiki/Commons:Reusing_content_outside_Wikimedia). History keeps the file page and any author and licence supplied. |

Credits for artist text and pictures live in [Harmonist's history](history.md#what-an-artist-nfo-write-records).
Copying the NFO and picture alone leaves those credits behind.

### Adding a service

The starting question is what the service can establish. For example, a
recording can appear on several releases. Even a perfect recording lookup
would leave the edition undecided.

The choice of API determines what leaves the library and whose credentials
it needs. The cost of a lookup determines which actions can trigger one,
how to pace retries and when to reuse an answer. An empty result, a stale
result and a failed request can each call for a different decision. A new
source of text or images also needs a place to keep its credit. Sending a
contribution needs a separate decision from looking something up, especially
if it becomes public or cannot be undone.

## MusicBrainz

The [MusicBrainz API](https://musicbrainz.org/doc/MusicBrainz_API) supports
exact lookups, searches and browsing related entities through one public
interface. Harmonist uses JSON through [musicbrainzpy](https://github.com/zas/musicbrainzpy).
The configured User-Agent identifies the application, version and contact.
No MusicBrainz login is needed, and the client ignores credentials from
the environment.

### One request per second

MusicBrainz counts requests, so fetching more fields together costs one
slot. Even a `304 Not Modified` would cost another slot, and identical
responses have returned different ETags. That makes a local cache worth
more than conditional requests. Each action has a [request budget](principles.md#spend-musicbrainzs-budget-carefully)
bounded by a constant or by the size of the user's selection.

Interactive lookups, sync and background checks for albums and artists share
one budget. Redirects and retries each spend a slot. Transport failures and
HTTP 429 or 503 can cost up to two retries, using a numeric `Retry-After`
or exponential backoff. A 60-second deadline includes queueing and retries,
and artist lookups have a shorter deadline. Native async HTTP lets a cancelled
interactive lookup stop waiting without keeping a network worker alive. The client
outlives accepted writes so shutting down cannot strand a write waiting for
its metadata. Album and artist workflows await provider and cache evidence before
entering bounded file work; waiting for a service must not consume the capacity
needed to read or write the library. Standalone synchronous callers retain an
explicit compatibility boundary.

JSON is adapted at the boundary to the dictionary shape existing tag readers
and stored snapshots understand. Changing transport need not invalidate all
cached releases or change tagging policy at the same time; native JSON reader
semantics, including richer alias evidence, remain a separate migration (#690).

### The cache

Releases fetched by ID are stored in `activity.db` and reused for an hour by
default. The cache sits above the MusicBrainz client. That keeps the
client a plain API wrapper, and lets demo mode replace the client's functions
while everything above it still works.

An artist's answer is kept as a release's is (#1022, #1054), and the same rules
below decide who is served it. Identify and the artist page's ↻ are the user
asking now, so they always ask, and Identify writes what comes back. The
background update check always asks too, as it does about a release, since
looking again is its job (#1072). Everything else reads the stored answer: the
artist page's **MB checked** date, why an NFO has no biography, and the update
an NFO is judged to have, which **Apply updates** writes as a reviewed write. #981 first stored artists for a review
step, and dropped the store with it; this one has those readers instead.
Searching artists by name isn't stored, as
searching releases isn't. A lookup asks for the artist's links too, in the same
request: one of them is the Wikidata item a biography is found through (#1018).

**A row is served for its TTL but kept forever.** Expiry means "ask again", not
"forget". An expired row is still the last thing MusicBrainz said, which is what
the update check compares a fresh answer against, and what any finding shown to
the user was based on. Nothing is evicted.

**The TTL decides when to ask again, not whether an answer may be shown.** An
album page draws its comparison from the stored release whatever its age, and
if that's past the TTL, fetches a fresh one after the page is up. The cost is the
same request either way, spent behind a finished page rather than in front of a
blank one. While that request is outstanding, the actions that write from the
release are held, since the release on screen may not be the one that answers.
An artist page does the same with its artist. That read writes nothing: filling
in a biography or picture is ↻'s, which the user presses, and an update is
Apply's. It looks a biography up where one is wanted, as the background check
does ([below](#wikidata-and-wikipedia)), and never a picture. It asks once per
visit. The page also redraws itself in place whenever background work finishes,
and those redraws only draw what's stored: a failed read stores nothing, so the
answer would still be past the TTL, and each redraw would spend a request nobody
asked for.

Simultaneous visits to the same artist share that passive read (#1051), and so
does the background update check (#1072): a visit and the check asking at once
spend one request. Its answer belongs to all those readers, so one page
disappearing does not cancel another's lookup. An explicit Refresh still
requests a new answer. A reviewed artist update checks the stored answer again
after waiting for write capacity:
the lock protects the file, but cannot make an older provider answer current.

An optional lookup belongs to the particular read that started it (#1082).
An older biography finishing late must not replace a newer read's biography,
even when MusicBrainz returned the same payload twice. Publication therefore
checks the cache row's existing read timestamp as well as its payload, inside
the SQLite update. The file write still owns the results it accepted and their
history; superseding a cached observation does not abandon an accepted write.

**Who is served a stored answer:**

- anything that only displays or compares: yes;
- a write the user hasn't reviewed, and anything the user pressed meaning "look
  again": no, it fetches fresh. A "look again" button served from the cache
  would silently do nothing;
- a write the user *has* reviewed: always the exact stored release they reviewed,
  whatever its age, checked against a fingerprint of what they saw. If it's
  missing or has changed, they review again. A reviewed write never fetches,
  because a fresh answer would be something they didn't review (#532).

A forced fetch still goes through the cache, so it refreshes the stored row
rather than leaving an older one behind.

Concurrent passive reads of a release or archive listing share one operation
through cache publication, including readers on synchronous workers. Sharing
only the HTTP request would leave a gap before the row was visible, allowing
another reader to spend the same request again. Freshness is checked inside
that operation, so a newly published answer can satisfy it without fetching.
The key includes the entity, requested includes or listing kind, freshness
policy and database generation; different questions cannot borrow each other's
answers. Explicit Refresh, nonpositive TTLs and always-live browsing retain
their own requests. Complete artwork checks also remain separate because their
fallbacks, validators and image-download thresholds describe different work.

A reader leaving does not cancel a shared fetch, even when it was the last
reader: the answer still refreshes the cache. Shutdown cancels reads needed only
by passive callers and drains any cache write already accepted by SQLite. An
accepted album completion retains the shared evidence it needs, even when a
passive reader started the fetch, so sharing saves a request without weakening
the promise to finish that album. It may also need another lookup while shutdown
drains it; provider storage remains available until those completions finish.
Failures are observed even when every reader has left, and the next request may
try again. Shared release payloads are copied for each reader, so annotating one
comparison cannot change another. A demo reset separates in-flight operations
and rejects an old observation again at the database write boundary.

**The cache key includes what was asked for.** The same release fetched with
different parts included is a different payload, and serving one to a caller
expecting the other would be wrong data that still parses. The key is derived
from the very list that makes the request, so the two can't drift. The price is
that adding anything to that list orphans every stored row on every install, and
the library is gradually fetched again. That's accepted rather than worked
around: a fallback to older rows would be a second source of truth, and an older
row missing a list reads as an empty list.

### Never store a negative

"MusicBrainz doesn't have this yet" is the answer most likely to be wrong
tomorrow. It's the state a user is actively trying to leave, by adding the
release through Harmony, and a cached negative would hide their own edit from
them. So searches by name, barcode, disc ID or store URL stay live. Looking
up the URLs *of a known release* is a different question and has its own
by-ID cache entry. Only successful by-ID answers are stored.

The one exception is the stored list of a release group's releases, used to
place albums in the Possible release mismatch and MB contributions filters without a
request per album. Because it records absences, it's never used to decide what
to *offer*: the album page always fetches its own before suggesting a change (see
[contributions](contributions.md)).

### Merges and deletions

MusicBrainz **merges** duplicate releases, and it doesn't 404 a merged ID: it
redirects, answering with the surviving release under a different ID. That
difference is the only notice of a merge there is.

- **A tagging follows the release it actually got.** The sidecar records the ID
  that came back, which is the one written into the files. Recording the
  requested ID made the two disagree, and the album then went round a loop
  meant for re-tagging in Picard (#268).
- **A merge is always applied, never held for review**, even by an unattended
  pass. It has already happened on MusicBrainz, and there's no old release left
  to stay on. It's recorded in the album's history by name, with both IDs. An
  artist's merge is too ([artist NFOs](tagging.md#artist-nfos)).
- **An artist's answer is kept under both IDs** (#1054), the one it carries and
  the one asked about. A release's is kept under its new ID only, because an
  album page draws a merge from the fetch that found it. An artist page draws
  from the answer stored under its file's ID, so without that row a file still
  naming the old ID would show no update and no date for MB checked, and its
  page, like a check ordered by when each artist was read, would ask about it
  every time.

A **deletion** is a 404. It's an answer, not a failure: the album page says the
release is gone and offers to find another, and nothing is written. Treating it
as a network error would hide a fact the user needs to act on.

## The Cover Art Archive

The [archive API](https://musicbrainz.org/doc/Cover_Art_Archive/API) can
return a front cover directly. Its JSON listings also identify individual
uploads and their roles, which lets the [artwork picker](artwork.md#which-image-wins)
distinguish a release's own cover from one borrowed from another edition.

The archive can throttle requests with HTTP 503. Archive traffic doesn't
spend MusicBrainz's allowance. Harmonist limits concurrent transfers on the shared client
and [paces background checks](artwork.md#finding-changes-without-opening-an-album).
A failure pauses the whole pass, starting at ten minutes and doubling up to
an hour. An explicit check remains available. A [watch](artwork.md#watching-for-alternatives)
can request background checks even when general checks are off.

Transfer time matters here. A check can follow redirects to the Internet
Archive, try the release and its group and measure an image. One such check
took sixteen seconds.

- **The default TTL is a week.** Cover art changes far less often than tags.
- **A stale front-cover check can reuse its listing's ETag.** A `304` saves
  the listing transfer and remeasurement. An uncached original may still be
  needed.
- **A check never delays a page.** The Artwork section is drawn from the stored
  answer, and the check runs afterwards. A failed check leaves the old answer and
  its date, and doesn't retry by itself, or a page would ask forever.
- **"No cover" is stored.** This common answer for private Bandcamp releases
  expires, so the next check can find newly uploaded art. An explicit refresh
  can find it sooner.
- **Thumbnails are for browsing.** A range request for the first 64 KiB of the
  original usually suffices to measure it. The full original is fetched when
  needed for inspection or as a candidate to write.

### The image cache

Originals and thumbnails share a disk cache. That lets the album page show an
image and a later tagging use the same original. Once the page checks
the archive by itself, browsing alone fills this cache, so it's capped (1 GB by
default) and evicts the images viewed least recently.

Unlike [kept artwork](artwork.md#a-backup-is-what-permits-a-replacement), these
are copies the archive still has, so the cache makes no promises and needs no
protected set. A newer answer from the archive discards the older image rather
than risk showing it as the new one, and an evicted image is fetched again the
next time its album is opened.

## AcoustID

A fingerprint can find similar audio independently of what the tags say.
The [lookup API](https://acoustid.org/webservice) returns the AcoustIDs,
their similarity scores and the recordings linked to each. Asking for
`meta=recordings` lets an owner recognise alternatives by title and artist
without a MusicBrainz request per result. The assigned track on the saved
release supplies the expected recording. Several plausible links can share
a single score, so inspection reports all the links and leaves the assignment
alone.

Matching can use a shared recording's length as an estimate. When reviewing
the audio against a specific release, that estimate could hide missing
evidence or suggest a discrepancy with a different release. Only the
assigned release track's own length belongs beside the file length here.

The service doesn't supply reference fingerprints with those results.
A colour strip summarises the cached local fingerprint, keeping the album
page independent of the provider's website and avoiding another audio read.

[AcoustID asks developers](https://acoustid.org/webservice) to ship the
application key with their software. It identifies Harmonist, so one key
serves all installations. The personal key identifies the owner and gives
them a way to opt in. Removing it disables checks.

Calculating fingerprints costs a NAS disk reads and decoding time. A lookup
also tells a third party something about the collection. Permission to
check one album therefore leaves the whole-library check off. Its separate
opt-in also lets an owner run it independently of MusicBrainz and artwork.
A compressed POST keeps the fingerprint and duration in the body and the
keys in headers. A lookup makes no public submission.

Manual checks take priority over background work. Both share one decoder
slot and the [service budget](https://acoustid.org/webservice). A busy
service stops the pass and delays the next attempt. Small batches leave
time for other work on the server. Dated observations double as restart
checkpoints, so no cursor depends on the order of the library.

A fingerprint can survive a decoder error even if part of the track is
missing. The absence of a timed gap alone gives no assurance of completeness.
Apple Lossless packets each carry one frame, so an independent decoder can
account for every sample. That lets a lookup proceed when the only failure
is a zero-duration packet after the declared audio ends and the fingerprint
duration agrees.

Time alone can resolve a service outage, but it cannot repair a missing
frame. A confirmed playback gap therefore rules out background retries
for that file version. Muting the warning only affects the Inbox. A manual
refresh remains available even if the file is unchanged.

An unchanged file can reuse its fingerprint even after a failed lookup.
An agreement has no expiry because the current MusicBrainz assignment can
be compared locally against the saved links. A new link can resolve a gap,
so missing coverage is worth revisiting sooner than conflicting links.
A saved reply keeps its original date until a successful refresh.

## LRCLIB

Different recordings of a song can have the same title, credit and running
time. Even an exact match on those three could put the words a verse ahead
of the music. [LRCLIB](https://lrclib.net/docs) supplies candidates for a
listener to compare. A search cannot change a MusicBrainz match or establish
ownership of a tag.

The Library can suggest where to look without sending a collection to
LRCLIB. A language or lyricist on a performed work is evidence of words,
but an instrumental recording can perform the same work. An album can
also mix songs and instrumentals. This makes the specific release track
the right scope for a likely gap. Silence in the cached relationships
leaves that question open, and a listener can still search manually.

The beta summary search keeps the words out of a search response. It sends
the title and track artist from the files, since the album artist on a
compilation might be Various Artists. Using the album as a filter would
hide versions on other releases. The album name and duration stay local,
along with paths, audio and existing lyrics. LRCLIB reports whether plain,
line-synced or word-synced lyrics are available. An explicit album search
includes already timed tracks so the whole album can be reviewed together.
The active version in the picker takes priority over pending previews in
Next. This keeps browsing responsive without fetching every alternative.
The summary describes availability. The preview and Apply use the same
transcription, including its timing. LRCLIB's [Lyricsfile](https://lrclib.net/lyricsfile)
can divide words and lines differently from the line-synced LRC in the
same record. Keeping its words and cues together in enhanced LRC avoids
attaching timings to the wrong words. When those cues are unusable, the
preview shows the timing of the available LRC or plain text instead.

The client identifies Harmonist by version and project URL. Searches and
previews share a request budget across tabs. One malformed entry in a list
doesn’t invalidate its neighbours. A failed lookup or unreadable response
stops the batch, preserving earlier results and distinguishing unsearched
tracks from misses. Rate limits and overload responses also
hold subsequent requests for the provider’s retry interval, or a minute
if none was supplied. An explicit search asks again, including after
a miss. Background checks require separate consent because the titles
and artists sent over time can reveal much of a collection. Small batches
leave room for other work. The background check yields the next request
slot to an interactive search and checks permission again after waiting.

Only the [timing evidence](storage.md#activitydb) survives a background
lookup. Review and Apply fetch the proposed records again. A [track ID can outlive a revision of the lyrics](https://github.com/tranxuanthang/lrclib/blob/main/ARCHITECTURE.md).
The summary can reveal newly available timing, but changes to the words
or timestamps require comparing the lyrics themselves. Demo mode uses
fictional results without contacting LRCLIB.

Timed versions come first. Within that group, matching track and artist
names, a duration within [LRCLIB’s two-second tolerance](https://lrclib.net/docs)
and the album title help decide what to show first. Even two files sharing
a search can need different timings.

The same ranking can supply a draft for review when a track has no lyrics
or would gain timing. This requires matching names, a known duration within
tolerance and a previewable result after excluding declined versions.
Equally ranked versions keep their picker order. The first eligible one
is a draft the listener can change before applying. For a single embedded
line-synced copy, only word timing is an improvement. Neighbouring lyrics
can take precedence in a player, so they rule out automatic suggestions. The
summary can overstate the timing available in the full record. A fallback
to line or plain text remains a manual choice even if the listener applies
the draft before its preview loads.

Several embedded copies can represent translations, alternate transcriptions
or different kinds of timing. A recording match alone cannot identify a
translation. A timing upgrade needs the same complete transcription,
ignoring cues and whitespace differences while preserving case, punctuation
and word order. With several copies only a unique text match can receive
a suggestion. Even a copy awaiting removal counts, since the listener may
decide to keep it. With just one copy a search can also suggest a replacement
and flag that the text differs. Declining a provider version still applies
to the release track as a whole.

MusicBrainz uses the private code `qaa` for **Artificial (Other)**.
That meaning belongs to MusicBrainz, so only work metadata translates
`qaa` to the standard category `art`. A private code in a file can mean
something else. Neither `art` nor `mul` identifies a specific language
well enough to justify removing a matching `XXX` copy.

A single unambiguous work
marked [No lyrics](https://musicbrainz.org/doc/Style/Work) takes priority
over an LRCLIB match, which can belong to a different recording. That work
can suggest the track language `zxx` only where local lyrics and language
are absent. A search miss or LRCLIB instrumental label alone supplies no
such evidence. An existing `zxx` blocks automatic suggestions. Only the
listener can decide whether existing text is a placeholder worth replacing
with **No lyrics**, or whether a recording marked `zxx` has words after all.
Only the listener can apply a draft.

A release track identifies one position even when the recording occurs
twice. Only files with a unique release track ID and the matched release’s
album ID enter a search. Renaming a file leaves its decisions intact.

As with [artwork](artwork.md), declining a version keeps it out of suggestions
while leaving it available for manual use. The listener can choose it and
decline future suggestions of it independently. On a repeat search,
Harmonist checks each previously declined record once per batch. A digest
covers the text ready to embed, including every line and word timestamp.
Only line endings are normalised. This distinguishes a correction even
when the summary and the displayed words look identical. A new ID or
changed digest is eligible again.

Applying the draft verifies each selected or newly declined record once.
A revision since preview needs a fresh review. The verified response
supplies the original text, since a display excerpt loses timing. After
embedding, the file itself holds the lyrics. The words stay out of the
sidecar and the audit log. The only text needed in
[History](history.md#undoing-embedded-lyrics) is what a write would destroy.

The file cannot identify which LRCLIB record supplied those words. That
credit belongs with the album so it survives a move or a fresh activity
database. The folder’s sidecar pairs the record ID with a SHA-256 digest
of the embedded lyrics, calculated in the same way as for declined versions.
The release, unique release track and digest must all match before the link
appears. With multiple copies, the [copy identity](storage.md) also has to
match. An older credit without that identity is safe only when exactly one
copy matches its digest. A change to one word’s timing invalidates the
credit. Unrelated tag edits leave it intact. History supplies no fallback.
The link opens the provider’s current record, which may have changed
since Apply.

## Bandcamp

Harmonist needs the purchases on one fan account and the download offered
for each in the chosen format. Bandcamp's [developer API](https://bandcamp.com/developer)
serves labels and fulfilment partners. [bandcampsync](https://github.com/meeb/bandcampsync)
uses the owner's exported session cookies, reads account and download data
embedded in web pages and requests successive pages of purchases from
`/api/fancollection/1/collection_items`.
This ties sync to the website's login flow and page format. No artist page
is searched to identify an album.

A [sync](bandcamp.md) processes purchases serially. The client allows up to
three attempts per download, five seconds apart. The configurable download
cap protects disk space. An explicitly approved purchase can go over the cap.
There is no fixed request rate or limit on collection pages. A
[checkpoint](bandcamp.md#a-full-sync-and-surrender)
lets a later sync stop at known purchases without skipping unfinished ones.
Linking a library may need the whole collection again. The checkpoint cannot
answer a question about what the account owns today.

Whether Bandcamp's [restriction on scraping](#access-and-content-rights)
applies to the client's use of account and download pages is an open
question. Access to a purchased download alone does not settle it.

## Wikidata and Wikipedia

An artist NFO's biography is an article's introduction (#1018). The article is
reached by links alone: MusicBrainz's from the artist to its Wikidata item, then
the item's to each Wikipedia. That is the same route MusicBrainz's own artist
page takes to the extract it shows, and an endpoint there serves that extract,
but it is part of MusicBrainz's website rather than its API and sits behind a
browser check, so Harmonist asks Wikimedia itself.

Wikidata, Wikipedia and Commons share the [Wikimedia API limits](https://www.mediawiki.org/wiki/Wikimedia_APIs/Rate_limits).
These public [Action API](https://www.mediawiki.org/wiki/API:Main_page)
reads use the configured MusicBrainz User-Agent,
including its [contact details](https://foundation.wikimedia.org/wiki/Policy:User-Agent_policy).
Wikimedia currently lists 200 requests per minute for an unauthenticated bot
with a compliant User-Agent and recommends at most three concurrent requests
and observing `Retry-After`. Harmonist bounds work per artist and reports
throttling as a failed lookup. It has no shared Wikimedia rate limiter or
automatic HTTP retry loop.

- **At most two API calls per biography lookup.** Wikidata's `wbgetentities`
  returns the sitelinks. Wikipedia's `query` supplies the introduction and
  revision together. Identification and explicit refresh (#1022) ask whenever
  the file has no biography. The read behind an artist page and the
  background update check ask where a file has none, or holds
  Harmonist's from an item MusicBrainz no longer links (#1074), unless the last
  lookup answered already for that item in those languages, with an article or
  without one. So Wikimedia's load follows how often MusicBrainz's links move,
  not how often Harmonist looks. [Filling in newly created NFOs](staying-current.md#filling-in-a-new-artist-nfo)
  can also request a biography while general background checks are off.
- **The text is kept until it's written.** Identify and ↻ write it into the
  file at once, which is then where it lives. A read writes nothing, so it
  keeps the text beside the stored artist, where the update shows it and
  **Apply** writes it without asking again. What each lookup found (which item,
  which languages, and whether there was an article or the service failed) is
  kept the same way, so the page can say why a file has no biography. That
  record is about the item it names, and says nothing once MusicBrainz links
  another.
- **A failure doesn't stop the identification, or the read.** The MusicBrainz
  fields are written and the answer warns that the biography is missing, since
  the identity is the part the user asked for and the biography can be filled
  in on another try. A read keeps MusicBrainz's answer, and the next one asks
  Wikipedia again.
- **Only a Wikipedia is asked for the article.** Its address comes from
  Wikidata's answer, so a host that isn't one is refused rather than sent a
  request.

## fanart.tv and Wikimedia Commons

An artist's picture (#1020) comes from outside MusicBrainz because there is
nowhere inside it: MusicBrainz keeps no artist images, as it keeps covers in the
Cover Art Archive. That is the difference from an album's artwork, which comes
from the archive alone. A missing album cover is put right there, where it
reaches everyone, and fanart.tv's album covers aren't used, since they are
images the archive could hold (#909).

- **Found by identity, never by name.** The [fanart.tv music API](https://api.fanart.tv/)
  files artist thumbnails under the artist's MBID. The first thumbnail is the
  picture filled in. Without one, Wikidata's `wbgetclaims` supplies the linked
  item's image (P18), only when there is a single best-ranked claim. Commons'
  `imageinfo` supplies a rendition URL and the credit together.
  MusicBrainz's own "image" links aren't used, since an artist often has
  several and choosing one would be a guess.
- **fanart.tv first**, because its thumbnails are made for players: square, and
  usually 1000 pixels a side. Commons holds photographs of any shape, fetched as
  a rendition 960 pixels wide, since an original can be forty megapixels.
  Commons renders only standard widths and gives the next one up for any
  other, so 960 is the widest within fanart.tv's 1000.
- **Only a confirmed miss leads to Commons.** If fanart.tv is down, a fallback
  would fill the empty spot permanently. Instead the identification goes
  ahead with a warning, and fanart.tv is tried again in the background or by
  the ↻.
- **fanart.tv is asked while MusicBrainz is.** It needs only the artist's ID, so
  it doesn't wait for MusicBrainz's answer; the biography and the Commons
  picture follow that answer, and are asked side by side. MusicBrainz is still
  asked one request at a time, whatever else is in flight. If MusicBrainz
  answers with another artist, the one the ID was merged into, fanart.tv is
  asked about that one instead.
- **Artist lookups share one 30-second deadline**, including time queued for
  MusicBrainz and any retries (#1040). A slow optional provider must not hold
  the action indefinitely, or discard a sibling's completed biography or
  picture. Without MusicBrainz establishing identity, nothing is written.
  HTTP work belongs to the application lifespan. Artist HTTP waits cancel
  natively, including admission to MusicBrainz's shared budget, so repeated
  timeouts cannot leave network workers running on a slow NAS. File and SQLite
  work still drains before its owning runtime closes.
- **fanart.tv needs a key, and Harmonist's is in its source.** A project key
  says which program is asking. It opens nothing that isn't public, and can't be
  kept secret anyway: every copy of Harmonist has to carry it, as every copy of
  Kodi and Jellyfin carries theirs. Moving it out of the source would only leave
  checkouts and forks without one. A user's own personal key is optional, and
  gets them newer images: two days after approval rather than seven. Both go in
  headers rather than the address, so neither appears where an address is
  logged.
- **fanart.tv can throttle individual keys.** Its API signals this with
  HTTP 429 and `Retry-After`. The background lookups stop for as long as either
  service asks. A lookup the owner asks for is still made, and reports a failure.
- **In the background, two artists every ten minutes** (#1303). fanart.tv's
  terms exclude bulk downloads, and creating NFOs for a whole library is when
  an image is wanted for every artist at once. Fetching them all then would be
  that download. Leaving them to the ↻, as Harmonist first did, looked like a
  fault: every biography arrived and no image did. fanart.tv publishes no rate
  to keep to, so the figure is Harmonist's own, low enough that a large library
  is spread over days. It is a fixed cap rather than a share of the queue, so
  that a larger batch takes longer instead of going faster. Which artists wait,
  and for how long, is under
  [staying current](staying-current.md#filling-in-artist-images).
- **Commons isn't used to fill the wait.** It could answer at once for every
  artist, but its image would then either stand where fanart.tv has a better
  one, or be swapped for it later. An image that changes by itself is more
  confusing than one that is on its way.
- **A person choosing is offered everything both services have** (#1400): every
  thumbnail, then every image Wikidata lists that isn't deprecated. The two
  rules above are for filling in unasked. Someone looking at the images can
  settle what a rank can't, and has no reason to be kept from Commons because
  fanart.tv answered. Nothing is suggested, since neither service says which of
  its images is best.
- **An artist's images are asked about when their section is opened**, one
  artist at a time, and fetched as each is shown. Listing them with every artist
  page would be the bulk download the background pace avoids.
- **A listing lasts a week, in memory.** That is how often a missing image is
  looked for too. It's lost at a restart, which costs one more look when the
  section is next opened. Storing it would be keeping something nothing else
  reads. A service that can't be read keeps what it listed last, and is named,
  so an outage never reads as an artist without images.
- **A missing or better image is added at fanart.tv**, which the section links
  to whatever it has found (#1400). None of an artist's images may be any good,
  and one that is only on Commons is missing from fanart.tv for everyone else.
  Harmonist takes no image from the user's computer: one added at the source
  reaches everyone, as a cover added to the archive does.
- **The artist page shows the [source credit](#access-and-content-rights)**
  while the file is still the one written.
- **The picture lives beside the NFO.** Neither source has an image cache on
  disk. The stored artist keeps the lookup outcome so the page can explain a
  missing picture. The write's History keeps the credit separately from the
  image.
- **Every address a service gives is checked before it is asked.** A picture
  must be on fanart.tv's or Wikimedia's own image host, and a redirect isn't
  followed. A licence's address is linked only when it is a web address, since
  whoever wrote the file's page on Commons wrote it.

## Tailscale PAM

In both [PAM modes](../security.md#tailscale-pam) Harmonist verifies signed
requests locally against the [public key set](https://signing.border0.io/keys)
published for [HTTP identity verification](https://tailscale.com/docs/privileged-access-management/how-to/access-http-service#verify-identity-headers).
The lookup sends no user identity or library data. The key set serves many
requests, so verifying each request need not make the signing service part
of every page load.

The cached keys expire after five minutes. An unknown key ID can prompt an earlier
refresh for rotation. All callers share a 30-second interval between attempts,
including failures, so a stream of unknown IDs cannot force a fetch per
request. During an outage only unexpired keys can justify
[granting access](security.md#verified-proxy-identity).
