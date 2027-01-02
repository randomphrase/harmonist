# Staying current

Two things change underneath Harmonist: the files, edited by other tools or by
hand, and MusicBrainz, edited by its community. Each needs noticing without the
user having to ask.

## Noticing changes on disk

Three mechanisms, in increasing order of how little they assume. Changes to
known album files need only those folders re-read; discovering a changed folder
layout still needs a walk of the library.

**The file watcher** hears about changes to the music folder and refreshes once it
has been quiet for a few seconds, so copying an album in produces one scan
rather than one per file. It retains the changed paths: files in known album
folders refresh those albums, while new, removed or uncertain directory changes
request a full scan. A tagging already refreshes its own folders, counts and
indexes, so its delayed file events find the same signatures and read no tags.
No folder is muted for a time window: an external edit immediately after a
tagging must still be noticed. A full scan already in flight preserves albums
refreshed since it began, so it cannot put back the pre-tagging reading.

The watcher only works on a local filesystem: a library the
container mounts over NFS or SMB produces no events, and a very large tree can
exhaust the system's watch limit and stop the watcher entirely. Both failures are
silent.

**The hourly rescan** is the backstop for exactly those failures. It's cheap
enough to need no setting: an unchanged library costs one `stat` per file and no
tag reads, because the scan remembers each folder by its files' modification
times. So the interval is a constant, since a setting would only invite tuning
something nobody should have to think about. It's also invisible: a scan the user
started shows progress and locks the Inbox against clicks landing on a list being
rebuilt, but a timed one that did that would just freeze the Inbox under the
user's cursor. It only refreshes the page when the result actually differs.

The hourly scan stands aside during sync and reconciliation. A sync can leave
an album half-downloaded until it finishes, then needs a scan to discover new
folders. Reconciliation changes sidecars in known folders. Refreshing those
folders keeps the library current without another walk of the whole tree,
which can take tens of seconds on a NAS even with cached tags. A full scan
remains the fallback when a folder refresh fails or there is no snapshot to
refresh.

**The album page re-reads its own album** before drawing it. That's where the
user decides whether to re-tag, and deciding against a stale reading is the
failure that costs something. It's one directory listing and a `stat` per file,
affordable on every page view where a whole-library scan isn't. A new folder
joining the album is still the rescan's job.

**Its tags are read again only for files that have changed.** A file's tags are
remembered alongside its `stat`, and a file whose `stat` is unchanged is served
from memory. Reading them on every view was the slow part of the page, not
MusicBrainz: mutagen reads the whole tag block, embedded artwork included, and
an album carrying large images took seconds on a NAS to report tags nothing had
touched (#904). The test is stricter than the scan's: it adds the inode change
time, because an editor can put back the modification time it changed and
nothing can put back the inode change time. Harmonist's own writes don't depend
on the test at all, since a filesystem with coarse timestamps can't tell a read
from a write in the same tick; every write forgets that file's reading.

None of these can say what changed. A scan derives state from the current files
and keeps no record of the previous ones. What Harmonist can notice is that files
were written after its last tagging, which means another tool re-tagged them (see
[the model](model.md#when-the-files-and-sidecar-disagree)).

## Noticing changes on MusicBrainz

An album has an **update available** when re-tagging it against the release
MusicBrainz holds now would change any owned tag. Working that out needs a
current copy of the release, so there are three ways to get one: opening the
album's page; the cached releases, re-checked after a restart without any
requests; and the **background update check**, which fetches releases on a timer
and is the only way to find an update nobody went looking for.

### What decides "update available"

It's a dry run of the actual tagging, over exactly the owned fields. The album
page's comparison isn't used, because it's shaped for display: it shows fields
it never compares, and calls things differences that a re-tag can't write.
Using the dry run means the flag, the history record and Undo all speak the same
vocabulary.

The dry run applies the user's tagging settings as they stand when it runs,
because the write would. So "update available" also covers an album that
doesn't yet follow a setting (see [transforms](tagging.md#transforms)), and
changing a setting re-judges the albums it can move. That re-check reads the
stored releases, like the restart warm-up, and makes no requests.

**It compares the files with MusicBrainz, never MusicBrainz with an earlier
MusicBrainz.** Comparing a fresh copy of a release with the cached one is
tempting and cheap, and wrong both ways. A release that hasn't changed still has
an outstanding update if the files never took the last one. A release edited and
then reverted has nothing outstanding, but would be flagged until someone cleared
it by hand. The dry run gets both right, since it's empty exactly when the files
already say what MusicBrainz says.

The release comparison still earns its keep as a shortcut: if a freshly fetched
release is identical to the cached one, the files needn't be read. An unchanged
release *skips* an album, and never *clears* its flag. The skip holds because
the other input is covered elsewhere: a rescan that rebuilds an album because
its files changed re-judges it from the stored release, again with no requests,
so the background check never has to notice an edit to the files.

**A published reading belongs to its readers.** An assessment produces a new
album value rather than changing the one a page may already be rendering. The
library accepts that value only for the same local files and tagging choices;
a newer scan, setting or cached release sends it back for a coalesced check
from the cache. An unrelated album changing does not invalidate the work. This
keeps the verdict, its explanation and its MusicBrainz version together without
holding the library's publication lock while a NAS reads files.

**One slow album does not hold up another album's assessment.** Planning runs
independently, and publication accepts a result only against the reading used
to validate its cache and announcement. A competing assessment makes that
validation run again, without rereading the files; a newer cached payload
rejects the old result. Acceptance claims the transition before Activity is
written, so two concurrent checks cannot announce the same finding twice.
The boundary is the local copy, including all its folders, rather than its
MusicBrainz release: separate copies can be assessed independently.

**Nothing computed here is stored.** The flag and its significance are rebuilt
from the cache and the files whenever needed. **Only new updates are
announced.** One the user hasn't taken yet isn't announced again when the
release changes further, and one Harmonist is seeing for the first time (on a
new install, or after the cache was refilled) isn't announced at all. Nor is
one that changing a setting brought: the user caused it on the Settings page,
so it's never news. A Settings update that a MusicBrainz edit brought, such as
a disambiguation arriving under the setting that writes it, is news like any
other, though announced only to a user who asks for that level (see
[what gets recorded](#what-gets-recorded)). A waiting Settings change doesn't
count as an update already announced, or the album would go quiet about real
edits for as long as it waited.

### The background update check

**Off by default.** It writes nothing to files, so the default isn't protecting
the library; it's protecting MusicBrainz, a volunteer service, from load an
upgrade started without anyone deciding to.

**It only reports.** Finding updates and writing them are separate jobs, so the
check itself can't damage the library whatever it finds. Writing is the apply
pass's (below), and only for the levels the user has trusted. Filling in a new
artist NFO is the one thing written alongside the check, and it's an answer to
the user's own request rather than a finding (below).

**The application owns background work until it finishes.** Stopping a timer
does not stop a worker it already started. Shutdown therefore stops admissions
first, lets read-only passes stop between albums, and finishes each accepted
write through its audit, history and library refresh. The next queued album
waits for another run. Synchronous file and provider calls retain their worker
until they actually return; cancelling an await cannot create spare capacity.
An artist's read belongs to the artist runtime, which shutdown stops before
draining the passes, so a pass waiting on one ends there rather than outliving it.

Cancelling a shutdown waiter cannot abandon that ownership either. Repeated
shutdown calls wait for the same completion, including its failure, rather than
starting teardown again. Reissuing stop must not interrupt a cancelled read's
cleanup. These guarantees belong to each owner, including temporary artist
runtimes; relying only on the outer application shutdown leaves those exposed.

**Waiting does not occupy a file worker.** Update checks and automatic and bulk
Apply coordinate on the application loop: provider waits and write admission
yield there, leaving bounded workers for synchronous file and SQLite work.
Each pass still takes one item at a time, because changing the orchestration
does not earn a larger provider budget or more simultaneous NAS writes. Read
cancellation is separate from pass completion: a stopped pass releases its
claim, while an accepted write remains owned through its recorded outcome.
Album and artwork passes retain their pass claim until the accepted album has
also been published, even if the pass is cancelled. Otherwise a new selection
could overtake the old pass's unfinished outcome. Async and synchronous writers
share admission and interactive priority, so changing the caller's execution
model cannot grant it extra capacity or let it bypass a folder reservation.

**Identified artists share the check** (#1072). An artist NFO's update is
worked out as an album's is ([tagging](tagging.md#artist-nfos)), so finding
one nobody went looking for needs the same pass. Artists and albums are due by
one clock, when each was last read, and one slice covers both: the rate stays
the albums' rate rather than gaining a second, and neither waits behind the
other. Identified NFOs are few beside albums, and an artist is one MusicBrainz
request. Its image isn't part of that read, and has a slower pace of its own
([below](#filling-in-artist-images)).

**A biography is looked up once per item, not once per pass** (#1074). Where a
file has no biography, or holds Harmonist's from a Wikidata item MusicBrainz no
longer links ([tagging](tagging.md#artist-nfos)), the read asks Wikidata and
Wikipedia too, two requests, and keeps what they found beside the answer. A
lookup already made for the same item and languages stands, whether it found
an article or none: asking every pass would cost two requests per artist for an
answer that changes as rarely as the link does, and an article written since
is found by ↻. A failure is asked again. So a pass asks Wikimedia at most twice
for each artist in its slice, and in a library whose links stand still, not at
all. A failure there fails nothing else: the MusicBrainz answer stands, the
Biography row says Wikipedia couldn't be reached, and it counts toward neither
giving up nor Activity.

**A visit and the check share one read.** An artist page reads its artist
behind itself once the answer is past the TTL
([external services](external-services.md#the-cache)). The check and a visit
asking about the same artist at once spend one request between them, whoever
started it, and the read belongs to the artist runtime, so neither cancels the
other's answer by going away. A visit's read looks a biography up as the check's
does: it keeps the answer, which moves the artist to the back of the check's
queue, so an artist whose page is visited at least weekly would otherwise never
be looked up at all.

**The read announces, not its reader.** What's new is judged against the
answer stored before the read and the one kept after it, with the biography
lookup kept beside each, and only the read holds both. So each read judges the files carrying the artist's ID and claims
what it found, and the artist page's read and its ↻ record that as an album
page's read does, while the check records its own finds in its digest. ↻ asks
on its own behalf rather than sharing the page's read, so two reads can keep
the same change; the claim lets only the first to keep it announce it, as
acceptance does for two checks of one album.

News is judged against the scanner's current NFO evidence when it is claimed
(#1083), since a scan or an accepted write can overtake the provider read.
If that evidence changes while biography provenance is being read, the local
judgement is retried from cache. It spends no further provider requests and
does not walk the library again. A superseded provider read cannot claim news
or replace a later claim (#1082).

### Filling in a new artist NFO

An NFO Harmonist created can hold no more than a name and an ID. The background
pass then reads its artist and writes what MusicBrainz and Wikipedia add
(#1186).

**Creating the file agreed to this**, or the setting that creates them did.
Otherwise each one would come straight back as an update to approve. So it's
written whatever the apply threshold, and isn't listed or announced as an update
meanwhile. The agreement covers the file exactly as Harmonist created it and
nothing else. One that anything has touched, by as little as a newline, goes by
the thresholds, as does one created with more in it, and one already filled in.
Ignoring the update once the file exists takes the agreement back, for good:
when MusicBrainz changes, the update is offered rather than written.

**First, and whether or not the check is on.** The check is off by default to
spare MusicBrainz load nobody asked for, and spreads its queue over a day for
the same reason. These requests are asked for, and each artist's is made once,
for the file just created, so they're made ahead of the queue and don't come out
of its share. What fits in one pass is the only limit. With the check off,
nothing else is asked about.

**What's waiting is worked out, never stored.** History keeps the digest of a
file Harmonist created, so the file and History together say it still is one,
and the date of the stored answer says whether its artist has been read since.
A flag would be a second account of the same facts, left wrong by any edit made
while Harmonist wasn't running. Reading and writing are separate steps, so an
answer is written whichever read brought it, and being stopped between the two
costs no second request. An artist MusicBrainz says little about has still been
read, and goes back to the ordinary queue instead of being asked about at every
pass. Where History can't be read, nothing is written, and no list of updates is
claimed to be complete.

**One artist can't hold up the rest.** A MusicBrainz failure is tried again at
the next pass, unlike in the queue, because someone is waiting, but behind the
others. Five in a row end the filling in, as they end the check, and the check
goes on regardless: an artist MusicBrainz always fails on would otherwise stop
it for good. During an outage that costs one more request each pass. A file that
can't be written is said once and then waits as an ordinary update, as an album
the apply pass couldn't write does.

**Not its image**, which follows at its own pace (below).

The status bar shows this, though not the routine check, which nobody is waiting
for.

### Filling in artist images

An identified artist without an image has one looked up in the background, two
artists at each ten-minute pass
([why so few](external-services.md#fanarttv-and-wikimedia-commons)), and
fetched once: an image in place is never looked up again (#1303).

**Creating the NFO asks for the first lookup**, so it is made whether or not the
background check is on, as the filling in is. Looking again a week after finding
none, and looking for an NFO Harmonist didn't create, are routine checking, and
need it on.

**The NFO is filled in first.** An image written before MusicBrainz's answer
would leave the file no longer one Harmonist had only created, and so never
filled in without asking.

**An image taken away stays away.** Undoing one, or deleting it, is taken as not
wanting it, so only the ↻ fetches it again. History says that Harmonist had put
one there.

That has to hold when the artist's folder is renamed or MusicBrainz merges their
ID, so what History says is found by the artist, following each change of ID it
recorded, and not by where the file was
([history](history.md#undoing-an-nfo-write)). An artist who has had more than one
NFO is where that can fall short. Where nothing says which of them an image was
removed from, none is looked up for any: ↻ gets one that was wrongly held back,
while one brought back undoes what someone chose.

**A failure isn't a miss.** The artist stays in the queue, behind those not yet
looked up, so one a service always fails on holds up nobody. It also ends the
pass, since the next artist would most likely meet the same failure.

**The queue is worked out, not stored**: from the NFO, the last lookup and
History. The Artists page marks who is in it, because an artist with a biography
and no image otherwise looks like something that failed. One that was looked up
and has none isn't marked: nothing is about to change, and the artist page says
when it is next checked.

**The scan finds the images only another player shows**, since those keep an
artist out of the queue. The filter that counts the queue spans the whole
library (#1316), so checking while drawing the page would list a folder for
every artist waiting. A pass still checks its own two before looking them up.

### Applying without asking

**Two thresholds on one scale.** Apply takes the chosen level and those below
it, Inbox the chosen level and those above, so neither can treat a level more
cautiously than one further along. Applying wins where they overlap: reviewing
an update that is about to be written would be asking twice.

**Never Structure.** A changed tracklist can need its track assignments
reviewed, which has no unattended answer, and can call the match itself into
question.

**Written from the stored release.** The album was judged against the cached
payload, so that is what gets written, as a reviewed confirmation writes what
its review showed. Fetching afresh could write a release nobody had judged, and
would spend a MusicBrainz request per album. Each album is re-judged at write
time, and one whose update now reaches further than the user trusts is held
rather than written.

**Tags, and artwork additions.** The tag write leaves artwork alone. Artwork has
a setting of its own, and only ever adds: a replacement needs a backup before it
overwrites, and nobody asked for this write (see
[artwork](artwork.md#applying-artwork-without-asking)).

**Its own tick, independent of the update check.** The check's switch guards
the MusicBrainz budget, and applying spends none of it, so an update found by
an album page or a Settings re-check is applied all the same. Never by the page
visit itself: an album changing because someone looked at it would be
surprising, and its page already offers the update.

**What can't be written waits in the Inbox, with the reason.** An album missing
tracks (whose re-tag is a decision about that album), one needing track
assignments reviewed, one whose write failed. The hold is kept in memory against
the MusicBrainz version it was held at, like the flag it qualifies, so a failure
isn't retried every ten minutes, and is retried once MusicBrainz moves or
Harmonist restarts.

**One action per album.** Each write opens its own action scope, so its History
entry carries its own tag changes and its own Undo.

### Applying artists' updates without asking

**The albums' scale, and choices of their own** (#1382). At first artists went
by the albums' thresholds, as one setting less to keep in step. But a level only
says how far a change reaches, and how far it's trusted depends on what it's
written to: someone happy for a genre to reach their music files may want to
read what goes into an NFO they wrote themselves, or the other way round. Lyrics
have their own for the same reason. Settings and Structure aren't offered, since
no artist update reaches them.

**An upgrade changes only merges.** The Inbox and Activity follow the tag
choices until the artists' own are saved, so what waited still waits. Applying
follows nothing and starts off: being trusted with tags is no leave to write
another kind of file.

**A merge is written whatever is chosen** ([tagging](tagging.md#artist-nfos)),
alone where the rest of the update isn't trusted. That is the one time an
update is split. Otherwise its furthest-reaching change decides for all of it,
as an album's does.

**What a person has decided stays decided.** A biography that would replace
Harmonist's own waits, since the old one may be the one they want (#1074). An
ignored update isn't written, nor is the merge in it. And undoing one ignores it
([below](#ignoring-an-update)), or Undo would last ten minutes.

**A merge into an artist who has an NFO waits.** Written, two files would carry
one ID, and neither would be used until someone settled which
([the model](model.md#artist-identity-belongs-to-the-credits)). It was one
usable file before.

**What can't be written waits in the Inbox, with the reason**, held in memory
as an album's is, against what it would have written. It's the file that can't
be written, so a merge isn't then tried by itself.

**The albums' pass and its line in the status bar, the artist runtime's
writes.** Hundreds can be waiting, so once each is admitted it's worked out
afresh from the file, the stored answer and the settings, and what's due then
is what's written. Without a History that can be kept, nothing is: there would
be nothing to undo with, and no knowing what was ignored.

### Creating artist NFOs without asking

An artist with a folder of their own and no NFO goes by the same three columns
as an update (#1381). There is one kind of thing to do for them, so the grid has
one row, and each threshold is a switch.

**All off by default.** An NFO is optional, and an upgrade that filled the Inbox
with every such artist, or wrote a file into each of their folders, would be a
surprise.

**Applying overwrites nothing**, so there is no level to refuse and nothing to
back up. What it could do wrong is overrule somebody:

- **An artist left without an NFO is skipped.** That is a decision about them,
  and the setting is one about everyone else.
- **One Harmonist has already created an NFO for waits in the Inbox.** The file
  is gone because someone undid the creation or deleted it, and creating it
  again would take that back every ten minutes. History says it was created, so
  there is nothing new to store. Creating it from the Inbox, or leaving the
  artist without one, settles it.
- **Nothing is created while either can't be read**, or while a stand-in is
  serving for a History that couldn't be opened, since that starts out empty
  and would say nobody had decided anything.

One that can't be written waits in the Inbox too, held against its folder as a
failed update is held against its MusicBrainz version. So the Inbox lists these
artists even where its own column isn't ticked: it's the way out for whatever
Apply won't do.

**An artist's own Create NFO waits while Apply is about to create theirs**
(#1411), since pressing it would only repeat what's coming. By the same rules it
can be pressed wherever Apply won't act, when it may be the only way to have
one.

**The Log column is about finding them.** It records an artist who could have an
NFO created and couldn't when the library was last read: one new to the Library,
or one whose NFO was deleted by hand. The first scan is the baseline, since an
established library would otherwise announce everyone at once, and so is the
first after an NFO couldn't be read, which may have been anybody's. Creating an
NFO records itself, as undoing it does, so with Apply on there is nothing for
this to add.

### Writing many artist NFOs

Creating them, filling them in and updating them are passes of their own, so two
can be writing at once, and a scan can be walking the library meanwhile (#1389).

**Whichever is overtaken adds to the newer list.** After a write, the list of
NFOs is read again and published. Two readings made at once each lack the
other's file, and giving up the older left that file listed nowhere, and so
never filled in, until a scan nothing was written during. Taking turns would
prevent it too, but only by holding the list while files are read, and every
page draws from it.

**The file settles what the list hasn't caught up with.** A write is in History
a moment before the file is listed. A page drawn between the two would call a
new NFO removed, or offer an update that has just been written. So where the two
disagree, the file is looked at before either is said.

**A page is redrawn at intervals, not for each file**, as it is during the
startup checks. The files come faster than anyone reads, and an Inbox that moves
under the pointer every second can't be worked through. The status bar counts
each one, and whatever is still owed is drawn when the pass ends.

### Applying from the album page

**Apply updates writes the update the page shows** (#1060), from the stored
release it was judged against, as the unattended pass and a selection do.
Pressing it is a review of what's on the page, so that release travels with the
button: if a newer one has been stored since, nothing is written and the page is
drawn again with the update there is now. It asks MusicBrainz nothing, since the
page has already read a release past its TTL again, holding Apply until it
answered ([external services](external-services.md#the-cache)). Fetching afresh
at the press could write a release nobody had looked at.

### Local lyrics cleanup

Lyrics updates have their own significance levels. A decision to apply
cosmetic tag changes automatically says nothing about removing an embedded
copy of the lyrics. **Cleanup** is the first level. As with tags, the kind
of change is independent of the choices to apply it, send it to the Inbox
or log it.

Two copies can be deliberately kept for player compatibility. That makes
review the default. Automatic removal needs a separate opt-in and only
covers exact duplicates. A single matching language tag identifies which
copy to keep. When two languages match, the words alone cannot tell us
which language is right, so the decision stays with the listener.
Restoring duplicates while automatic removal is on carries the same
intent as keeping them. Otherwise the next pass
would reverse Undo. The scan already sees the tags
needed to propose a removal, so discovery and review can stay independent
of a provider search. The Library, Inbox and album editor share the same
test for a duplicate.

An album selection approves specific removals. A count would miss a
change to timing or to the copy being kept. The review covers both sides
of each pair and the full set of copies on each affected track. An album
that changes under review can wait without blocking other albums. Each
album retains its own History and Undo.

### Lyrics timing upgrades

Matching words are a stronger constraint than matching a recording.
A changed transcription needs a listener to judge the difference, even
when a file has only one copy. Restricting background suggestions to
[the same text](external-services.md#lrclib) makes the change small
enough to describe in an Inbox row. Timing can still drift between
editions, so even a match needs approval. Automatic cleanup grants no
permission to contact LRCLIB or replace a transcription.

The album and Inbox review the same set of copies and provider versions.
An album can gain another match as discovery progresses. A selection
covers exactly the set shown, so an extra match requires another review.

### Navidrome folder fixes

An artist folder’s spelling can hide a biography while a misplaced album
hides the same artist’s artwork. Neither finding is more severe than the
other. Each has its own Inbox choice and shares its dismissal with the
corresponding warning on the artist page (#1437). A warning can be useful
even when the spelling is unsafe or the destination uncertain. Only a
concrete, safe proposal belongs in the Inbox.

An Inbox selection approves each folder separately. Several albums may
prevent Navidrome from finding artist artwork, but a listener can choose
which paths to change now. A sibling moving first can change where
Navidrome starts looking while leaving the selected album’s files,
destination and artist artwork unchanged. Those still need to agree when the
write starts. A rename that changes a destination needs fresh review.
Even a safe change can break paths in another application, so no scan or
scheduled pass can move folders, including after Undo.

### Applying a selection

Updates waiting in the Inbox can be selected and applied together. It is the
same write as the unattended one, for the same reasons, with three
differences that follow from someone having looked.

**The selection is a review, so it is checked like one.** Each card was drawn
against one version of the stored release, and that version travels with the
selection. An update whose release has moved since is left alone, as a
reviewed confirmation refuses a release that changed under its review. The
apply threshold doesn't apply: the user chose these.

**A page at a time** (#1201). A new mapping can put hundreds of albums at one
level at once, and the Inbox redraws every card it shows at each refresh. So a
group shows a page of its cards, and a selection is made from the page shown:
what is applied leaves, and the next cards move up. Selecting across pages
would approve cards the user never saw, which is no review.

**Never Structure, still.** Selecting a card shows its field changes, but a
changed tracklist can need its assignments reviewed, which the album page does
and a list can't. Structure updates aren't selectable.

**A failure is reported, not held.** The unattended pass holds a failure so it
isn't retried every ten minutes. Here nothing retries: the reason goes to
Activity, and the card stays, unticked, so it is looked at again before it is
selected again.

**One pass at a time**, shared with the unattended pass, so no album is written
twice. A selection made while a pass runs is refused with a reason rather than
queued, since the Inbox it was made from may not survive that pass. The pass is
claimed before the request returns, so the Inbox the response redraws already
shows each selected card waiting its turn.

**Artists' updates are selected the same way** (#1078). A card carries a token
of the update it showed rather than a version of the answer, since an update is
the file and the answer together and either can move; each write judges the
file again once the artist runtime admits it, as the artist page's Apply does,
and writes nothing if the token no longer matches. The selection takes the same
pass, so artists and albums aren't written by two passes at once, but each
write goes through the artist runtime rather than an album folder reservation:
reserving an artist's folder would hold every album beneath it. A replacement
biography may be selected, since a person is applying it. An artist whose ID
two NFOs carry has no card: that's a conflict its page reports, and the page
shows no update to review or ignore.

### Where an update waits

**A threshold, not a choice per level.** The user picks the lowest level that
waits in the Inbox; that level and everything above it do, and the rest are
found through the Library's update filter. Five independent choices could send
an identity change to the Library while its album's enrichment waited in the
Inbox. The verdict is the album's furthest-reaching change, so that album would
then never be reviewed at all.

**Structure alone by default.** A changed tracklist can call the match itself
into question, so it is the one level that cannot sensibly wait to be looked
for. Everything else is a fact the Library already shows on demand.

**Library albums only.** An album still in an Inbox state is listed under that
state, which is the next thing to do about it, and listing it twice would
suggest two separate jobs.

**Identified artists' updates wait by a threshold of their own** (#1078, #1382),
in a group of their own, less what's about to be written
([above](#applying-artists-updates-without-asking)). A merge with nothing else
has no level to be placed by, and is only there when something keeps it from
being written.

**The setting applies immediately, so the timer always runs.** It checks the
current setting on each tick. A timer created only when the check was enabled at
startup would leave the setting saved, looking applied, and doing nothing until
a restart.

**The schedule is read from the cache.** Each cached release records when it was
fetched, so the check needs no queue of its own: the longest-unchecked albums go
first, and anything checked in the last week is skipped. A merged or deleted
release leaves no fresh row under the ID it was asked for, so the check also
remembers what it has asked this session, or it would ask about those every time.
An artist's answer is kept under the ID its file carries as well as a merge's
new one (#1054), so only an artist MusicBrainz has no record of needs that.

**The rate is derived from a goal, not chosen** (#349). A full pass over
everything due should take about a day, so each ten-minute tick takes that
fraction of the queue: usually two or three albums. A first run with the whole
library due takes proportionally more per tick and still finishes in a day, and
the steady state settles at the library's size divided by a week, which is the
real demand. Two consequences aren't obvious:

- **The day must be much shorter than the week.** Albums come due at
  (library ÷ week) per day and leave at (queue ÷ day), so a day-long pass keeps
  about a seventh of the library waiting, while a week-long one would leave the
  whole library permanently overdue.
- **Small slices stop bursts repeating.** Albums checked together come due
  together a week later. A fixed hundred-album batch stamped that shape on the
  library and replayed it weekly; a slice of two or three leaves nothing to
  repeat. There's no random jitter, because it isn't needed and would be one more
  thing to explain.

**It stands aside** for a sync, a reconcile, a library not yet scanned, or its own
previous pass still running. Anything the user started is waiting on the same
request budget, and albums that have waited a week can wait ten more minutes.

**It gives up when MusicBrainz keeps failing**, rather than spending a request per
album to learn the same thing. The run of failures is counted across ticks: with
only a few albums per tick, a count that reset every tick could never reach the
limit. Once reached, each tick stops at its first failure until something
succeeds. Releases and artists share the run, since either failing is
MusicBrainz not answering. A 404 isn't a failure, since it's an answer; otherwise
a library with a few deleted releases would end every pass early.

### What gets recorded

**Activity has a threshold of its own** (#1024). The Inbox answers "does this
need me?"; Activity answers "should this be on the record?" They're two
questions, and answering both with the Inbox threshold was the mistake
[significance and review](tagging.md#how-significant-a-change-is) had already
made once. It treated Activity as a notification the user had declined by
leaving an update in the Library. But Activity is a record, read when the user
chooses, and the Inbox is the notification. An update left in the Library also
has no other record of arriving: the flag is derived and never stored, so once
the update is taken, nothing says MusicBrainz ever changed the album.

**Every level from MusicBrainz by default.** Only transitions are recorded (see
[above](#what-decides-update-available)), and real edits across a library are
rare, so the feed stays quiet without being filtered. A burst, such as an artist
renamed across a discography, arrives a few albums per tick over the week's
schedule, and a pass that finds more than a handful still records one counted
line. The threshold is there for a library where that judgement is wrong.
Settings is the one level off by default: what it records is a spelling the
user chose, arriving.

**A threshold, like the Inbox's**, for the same reason: no level is treated as
less worth recording than one below it.

**Only a fresh answer from MusicBrainz can record anything**, wherever it was
asked for. The album page's refresh is a live check like the background one,
and an update it turns up is recorded by the same rules; leaving it out would
lose the update for good, because by the time the background check reached
the album it would no longer be new. An artist page's read behind itself and
its ↻ are live checks too (#1072). An answer served from the cache, at
startup, after a rescan or on a page view, says nothing new about MusicBrainz,
and a payload identical to the stored one says nothing either, so opening an
album records nothing however often it's opened. Two checks fetching the same
payload at once record it once: whichever judges the album second finds it
already judged against that payload.

**Not what's about to be applied.** The write records itself, with its changes
and its Undo, within minutes; an entry for the update as well would record the
same change twice. An applied level's tick on the Settings page is therefore
fixed: the write is always recorded, so the box can't say otherwise.

### Ignoring an update

A user who thinks an update is wrong should correct the release on MusicBrainz.
While that edit waits for approval, **Ignore until MusicBrainz changes** takes the
album off the list.

The ignore is a **bookmark, not a rejection.** A stored rejection of particular
changes can't be keyed. Keyed to the release's version, any unrelated edit
brings the rejected change back; keyed to the fields, it becomes a permanent
per-album override of MusicBrainz, which the project rules out
([principles](principles.md#musicbrainz-is-canonical)). An ignore instead records
the release version the user is waiting to see change, and any change lapses it.
That's the point: the change may well be their own edit landing, and Harmonist
can't tell whose it was.

Ignoring writes nothing to files, and the album keeps its update badge, because
the difference is still real. Re-tagging clears the ignore, since there's then
nothing to wait for. It's stored in `activity.db` rather than the sidecar (see
[storage](storage.md#activitydb)).

Ignore and Unignore are confirmed only after their database change succeeds.
A failure restores the checkbox and reports an error; an absent bookmark is a
successful no-op. After tags or an artist NFO have already been written, failure
to clear the bookmark is a separate Activity error under the same action. The
successful file write remains recorded, since undoing it would replace the
user's requested result merely to repair Harmonist's bookkeeping.

An unreadable bookmark store cannot authorize a write. Automatic and selected
album Apply stop before writing and report the failure; the next pass or a retry
can proceed once the store is readable. Listings may still show every update on
that failure: showing an ignored update is recoverable, whereas applying it
would discard the user's decision to wait.

**Ignore is about MusicBrainz**, so it isn't offered for an update that only
brings an album into line with the user's settings: nothing upstream is in
question, and the remedy is the setting. An ignore that still matches the
release never hides one either, since the album page would then offer no box to
take it back. An album ignored for a MusicBrainz change is muted whole, its
Settings change with it, which keeps a single bookmark keyed only on the release
and so nothing to migrate.

**An artist's update is ignored the same way** (#1078), on its page, by its
MBID, so the bookmark mutes every file carrying the ID. It's kept against the
stored MusicBrainz answer alone, not the biography lookup kept beside it: ↻
asks Wikipedia again and keeps the article's newest revision, which isn't
MusicBrainz moving, and Wikipedia's edits aren't followed
([tagging](tagging.md#artist-nfos)). A new Wikidata link is in the answer, so it
does lapse an ignore. Applying the update ends it, as re-tagging ends an
album's. A merge with nothing else can be ignored too, as it would otherwise be
written whatever its owner thought of it.

**Undoing an artist's update ignores it** (#1382), whether Harmonist or a person
applied it. Whoever undid it has seen it and said no, so listing it again would
only ask them twice, and writing it again would overrule them. Ignore already
says that, shows on the artist's page and can be unticked there. The alternative
was to keep it in the Inbox by reading from History that it had been written and
taken back, which told nobody what would end it. Undoing an identification
ignores nothing: the file goes back to another artist, whose update nobody has
said no to. Undoing the Undo ends the ignore, as applying does. If the ignore
can't be saved the Undo still stands, and says so.

**A bookmark is a hash of what was stored**, for albums and artists alike, so a
stored answer whose shape changes without MusicBrainz changing, such as a
release or artist read again after an upgrade that stores it differently,
lapses its ignore, and the update comes back once (#26).
