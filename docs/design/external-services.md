# MusicBrainz and the Cover Art Archive

Harmonist asks two services about a release. Their costs are different in kind,
and the caching in front of each follows from that difference. For an artist's
biography it also asks [Wikidata and Wikipedia](#wikidata-and-wikipedia), and
for their picture [fanart.tv and Wikimedia Commons](#fanarttv-and-wikimedia-commons),
only when the user identifies the artist or reads it again.

## MusicBrainz

### One request per second, per request

MusicBrainz allows one request per second, and the limit counts **requests, not
bytes**. That settles several things at once:

- **A bigger payload is free and a second request isn't.** So a release is
  fetched once with everything any part of Harmonist needs, rather than in
  several targeted calls.
- **A conditional request saves nothing.** A `304 Not Modified` still uses a
  request, and MusicBrainz's ETags don't identify content anyway: three identical
  requests return three different ETags. The only saving is **not asking**.
- **Every request made on the user's behalf is bounded** by a constant or by
  what they selected, never by library size
  ([principles](principles.md#spend-musicbrainzs-budget-carefully)).

The budget belongs to the application, shared by interactive lookups and
background album jobs. Native async HTTP makes a cancelled interactive lookup stop
waiting without keeping a network worker alive; it does not increase the
service's throughput. Redirects and retries spend that same budget. The client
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

Releases fetched by ID are stored in `activity.db` and reused for an hour. The
cache is a layer above the MusicBrainz client, not inside it. That keeps the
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
them. So URL lookups and searches aren't cached at all, and a by-ID fetch is
stored only when it succeeds.

The one exception is the stored list of a release group's releases, used to
place albums in the Possible mismatch and MB contributions filters without a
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

The archive's costs are the opposite of MusicBrainz's. There's no request budget,
but a check is up to three requests through a redirect to the Internet Archive,
and one has been measured at sixteen seconds. Its ETags do identify content, so
a conditional request genuinely saves the transfer.

So the same caching shape is tuned differently:

- **The TTL is a week**, not an hour. Cover art changes far less often than tags.
- **A stale answer is sent back with the question**, and unchanged art costs one
  request and no transfer.
- **A check never delays a page.** The Artwork section is drawn from the stored
  answer, and the check runs afterwards. A failed check leaves the old answer and
  its date, and doesn't retry by itself, or a page would ask forever.
- **"No cover" is stored**, which MusicBrainz's rule forbids. It's the commonest
  answer for a private Bandcamp release, and it's safe here only because it
  expires: art uploaded today is found within a week, and the refresh control is
  there for not waiting.
- **Only the original image is fetched.** The largest image is the one Harmonist
  prefers, and it's the one the album page measures, so a preview and the
  tagging after it compare the same picture.

### The image cache

The archive's winning images are kept on disk so the album page can show them and
a later tagging can write them without downloading again. Once the page checks
the archive by itself, browsing alone fills this cache, so it's capped (1 GB by
default) and evicts the images viewed least recently.

Unlike [kept artwork](artwork.md#a-backup-is-what-permits-a-replacement), these
are copies the archive still has, so the cache makes no promises and needs no
protected set. A newer answer from the archive discards the older image rather
than risk showing it as the new one, and an evicted image is fetched again the
next time its album is opened.

## Wikidata and Wikipedia

An artist NFO's biography is an article's introduction (#1018). The article is
reached by links alone: MusicBrainz's from the artist to its Wikidata item, then
the item's to each Wikipedia. That is the same route MusicBrainz's own artist
page takes to the extract it shows, and an endpoint there serves that extract,
but it is part of MusicBrainz's website rather than its API and sits behind a
browser check, so Harmonist asks Wikimedia itself.

- **Two requests, once per item:** the item's sitelinks, then the article.
  Identifying an artist and the artist page's ↻ (#1022) ask whenever the file
  has no biography, since they are the user asking. The read behind an artist
  page and the background update check ask where a file has none, or holds
  Harmonist's from an item MusicBrainz no longer links (#1074), unless the last
  lookup answered already for that item in those languages, with an article or
  without one. So Wikimedia's load follows how often MusicBrainz's links move,
  not how often Harmonist looks. Drawing a page asks nothing, so neither
  service is in the way of browsing.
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
- **Wikimedia asks every client to identify itself** with a way to reach its
  operator, which the MusicBrainz user agent already does, so the same one is
  sent.

## fanart.tv and Wikimedia Commons

An artist's picture (#1020) comes from outside MusicBrainz because there is
nowhere inside it: MusicBrainz keeps no artist images, as it keeps covers in the
Cover Art Archive. That is the difference from an album's artwork, which comes
from the archive alone. A missing album cover is put right there, where it
reaches everyone, and fanart.tv's album covers aren't used, since they are
images the archive could hold (#909).

- **Found by identity, never by name.** fanart.tv files its artist thumbnails
  under the artist's MBID, and the first of them is the picture. Without one,
  the picture is the image Wikidata gives the item MusicBrainz links the artist
  to (P18), the best-ranked claim, and only when there is exactly one.
  MusicBrainz's own "image" links aren't used, since an artist often has
  several and choosing one would be a guess.
- **fanart.tv first**, because its thumbnails are made for players: square, and
  usually 1000 pixels a side. Commons holds photographs of any shape, fetched as
  a rendition 960 pixels wide, since an original can be forty megapixels.
  Commons renders only standard widths and gives the next one up for any
  other, so 960 is the widest within fanart.tv's 1000.
- **A failure at fanart.tv takes nothing from Commons.** A picture is filled in
  only where there is none, so Commons' picture in fanart.tv's place would stand
  for good. The identification is written all the same, the answer warns, and
  reading the artist again retries.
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
- **fanart.tv's terms.** A program that is publicly available has to tell its
  users about fanart.tv and the images it uses, so the docs name it and the
  artist page credits it under its picture. Bulk downloading isn't allowed, so
  each lookup is one the user asked for, and nothing looks for pictures in the
  background.
- **Commons' pictures carry their own terms**: CC BY or CC BY-SA, or free of
  copyright. The first two ask for the author and the licence, so the write
  records both with the file's page, and the artist page shows them under the
  picture while the file is still the one written.
- **Nothing is cached.** The picture is written beside the NFO, which is then
  where it lives. What the lookup found is kept with the stored artist, so the
  page can say why an identified artist has no picture.
- **Every address a service gives is checked before it is asked.** A picture
  must be on fanart.tv's or Wikimedia's own image host, and a redirect isn't
  followed. A licence's address is linked only when it is a web address, since
  whoever wrote the file's page on Commons wrote it.
