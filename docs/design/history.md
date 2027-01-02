# History and undo

[Transparency](principles.md#transparency-over-perfect-automation) depends on
two things: a record of everything Harmonist did, and the ability to reverse it.
The records are shaped for reversal first and for reading second.

## Two records, one store

- **Activity** is for the user: one plain-language entry per outcome ("Matched",
  "Unlinked"), shown in the Activity tab and on album pages. A suggestion is not
  an outcome: finding one is only flashed, and confirming it is the entry, naming
  the release and how it was found (#639). Nor is ticking a box such as **Don't
  warn me about this** or **Better artwork wanted**: the box already shows where
  the setting stands, so the toggle is neither entered nor flashed, and only the
  audit log has it (#911).
- **The audit log** is for finding out exactly what happened: structured
  `event key=value` lines, as many as an operation takes, for every download,
  file change, sidecar change, demotion and cleared checkpoint.

Both are appended to the same table in `activity.db`, marked by kind, so a
single query returns everything about an album. The audit log also goes to the
server log under its own logger name, so it can be filtered with grep.

**Warnings reach the user without anyone deciding to tell them.** Anything logged
at warning level or above is mirrored into the Activity feed, because on an
unattended NAS the log is otherwise unread. The consequence is that a warning must
be news the user should see. Measurements, like "this operation was slow", are
kept out of the feed, and a condition that repeats on a timer is reported once,
not on every tick.

**Everything one action causes is grouped under one action ID**, so an entry in
the feed can show exactly the audit lines beneath it. The grouping is per
*outcome*, not per run: a sync that downloads ten albums is ten actions, so each
can be understood and undone on its own.

An independent background job starts outside the triggering request's action,
then groups its own outcomes. Otherwise a scan's discoveries can appear beneath
an unrelated write, and later coalesced passes remain attached to that old
request. Work completing an accepted write keeps the initiating action instead:
its audit records, history and outcome still belong together if the request
disconnects before the write finishes.

**The application owns an album write through its record and publication**
(#1051). A disk write finishing is too early to admit the next operation: its
Undo detail or new identity may still be pending. Ownership therefore covers
every physical folder touched, including split albums and folders added in a
review, until audit, History, Activity and inventory agree on the outcome.
Sidecar actions and maintenance participate too; a second entry point must not
bypass an accepted write's exclusion.

**Background checks leave the album available during discovery** (#1223,
#1226). A provider can take seconds to answer a question that leads to no
change. Even with every file worker free, a folder reservation would turn away
an edit for that entire time. A check first establishes a change worth making,
then reserves the folders and verifies that the evidence still applies. An
edit that won the race takes precedence over the earlier observation.

The boundary is acceptance. Discovery can be abandoned. Once Harmonist accepts
a write, even its final checks and refresh belong to that operation. A download,
for example, already owns its destination while completing the
[post-download tagging](bandcamp.md) that goes with it.

Unrelated albums can be written together under bounded capacity. A bulk pass
owns its selection, not the whole library, and interactive work takes the next
available slot before the pass starts another album. Pending work is bounded as
well, so a slow NAS cannot turn clicks into an unlimited backlog. Waiting does
not occupy an execution worker. Page writes and Apply passes share dedicated
write workers, with the same bound as active-write admission; general file reads
cannot consume them. A slot must represent capacity to perform an accepted
mutation, rather than a promise waiting behind unrelated reads.

Waiting does not make a proposal current: reviewed cache answers and local inputs
are checked again before mutation. Refusal releases admission; graceful shutdown
finishes accepted operations through recording but does not start the rest of a batch.
The browser can leave after acceptance because completion belongs to the
application. Forced process termination cannot provide that guarantee.

**Records name the album as it was.** An entry keeps the album's name from the
time it was written, and follows the album through re-identification by way of
the recorded aliases (see [the model](model.md#identity)).

The store is append-only, and nothing prunes it. Text is cheap; the images that
aren't are kept elsewhere, under a size limit
([artwork](artwork.md#a-backup-is-what-permits-a-replacement)).

## Album folder moves

History follows the scope of approval. The move on an artist or album page
restores artist artwork in one decision (#1430). A partial move may leave the
search unchanged, so the whole group is reserved, moved and undone
together. If a later move fails, earlier ones go back in reverse order
wherever the old names are still free. In the Inbox each album is a
separate decision (#1437). Each gets its own History entry and Undo, so
one stale path can leave the others free to move.

A scan can finish after a move even though it read the old path first.
Combining the two lists by path would keep the old copy alongside the
new one. The scan under the move’s reservation has the final say over
both trees. Changes to unrelated folders still count.

The release ID keeps History attached to each album. Only a single folder
with a unique release ID can move. A common parent of several discs could
contain unrelated files, and a duplicate copy's address depends on its path.
Undo needs both relative paths and the identity of the moved directory.
An album with the same tags at the same address could be a replacement.

## What a tagging records

Every tagging records each field's value before and after, **per file**. Per
file, because the "before" values need not match across an album's tracks: an
album tagged unevenly over the years has different values on different tracks,
and a single album-level "before" would have to pick one and then write that
guess over the tracks it didn't come from.

**The record is complete, not filtered.** Harmonist only writes fields it owns,
so "everything written" is already bounded, and deciding what's interesting is
the display's job, not the record's.

**Each file's record names its track four ways**: file name, release-track ID,
recording ID and disc-and-track position. Each fails under a different later
change (a rename, a re-match, a renumbering) and no two fail together. Which file
carried which identity can only be observed at the moment of writing, and the
table is append-only, so a record can't gain a better identifier later.

**Images are recorded as digests**, which double as the keys of kept artwork.

**A tagging that changed nothing records only that it ran.** "Found the files
already correct" is a different fact from "never ran", but it needs one line,
not one per file.

**The history is shown by field, not by file**: one row per field that changed,
saying how far it reached ("all tracks", "track 9", "4 of 18 tracks"). Nobody
asks what happened to track 9; they ask what changed, and a per-file listing of
an eighteen-track album buries the answer in near-identical rows.

**Where tracks disagree, no one value is the album's**, so the row lists each
track's own before and after beneath the field instead of passing one track's
off as the album's. Picking the commonest pair, or counting the distinct ones,
were both tried: the first is a guess dressed as a fact, and the second (a count
beside a count of tracks) said nothing about the change. The lines are capped
per field, with the rest folded on that row, so a release switch that rewrites
every recording ID still costs a few lines per field and the list's height stays
bounded by its fields.

The rejected alternative is grouping those changes by track, one entry per track
listing the fields that moved. It tells some updates' story better (a track
moved to a remix recording changes title, ISRC and recording together) but its
height grows with the tracklist on a release switch, and it would set a second
layout beside the field rows on every list.

The records use the owned tags' names, which makes those names a permanent
vocabulary: a record written today may name a field a later version has renamed.
The display falls back to the raw name rather than failing.

## Undoing a tagging

**The tagging is the unit, not the field.** Undo puts back everything one tagging
changed. Reverting one field while its neighbours keep their new values (the
artist but not its sort name or ID) would build a state the files never had, and
one that looks out of date forever.

**A field changed since is left alone.** A field goes back only if the file still
carries what that tagging wrote. Anything edited since, by a later re-tag or in
Picard, is kept and named in the result. That's what makes offering Undo on an
old entry safe rather than a trap.

**Everything is read before anything is written.** A missing or unreadable file
refuses the undo, rather than leaving the album half reverted.

**Renamed files are still found**, by release-track ID, then recording ID and
position, then position alone, always within the album. Ambiguity refuses the
undo rather than weakening the evidence: putting one disc's tags on the other
disc's file would be a lie about the user's tags that reports success.

**The release ID moves on every file or none**, and the sidecar follows it.
Reverting it on some files would leave the album disagreeing with itself. When
the undo takes the album off its release, the album goes back to Needs MBID with
that release offered as a suggestion, so confirming it again is one click. The
"wrong match" pencil makes the same move but offers no suggestion, since the
user has just called that release wrong.

**The pencil has an Undo of its own** (#639), and it needs nothing stored: the
pencil leaves the tags alone, so the files still name the release it cleared.
The Undo links the album back to that release, as adoption links an album from
its own tags. It is offered only while the album has no release and every file
names the same one, since a file changed since leaves no single release to go
back to.

**An undo is itself recorded**, and can be undone. An undo with nothing left to
change records nothing, like a re-tag that changed nothing.

## Undoing embedded lyrics

Lyrics follow artwork’s rule that the ability to restore a field comes before
permission to replace it. A release track can occur in only one file on the
matched release. That identity survives a rename, while a recording ID or a
filename alone could point to a different performance or disc.

A provider ID and digest can verify a new download. They cannot recover
a listener’s original words, timing, language or description. The original
set of fields, including absence, belongs in private text detail in
`activity.db`. Removing one copy requires the whole set because a preview
can hide differences in timing. Language and description identify ID3
frames even if a save reorders them. Repeated values in other formats
depend on their position, so their order matters.

For every credited copy the backup keeps the LRCLIB record ID, digest
and any languages stored with the source. One write can replace a copy,
remove another and leave a translation in a different position. Undo
needs the original association between each copy and its credit, even
when two copies have identical words. Changing the languages of a multilingual
lyric can leave the audio file and lyrics digest untouched, even on an
MP3 whose frame still says `mul`. Undo also checks the saved languages
so it cannot silently discard a later choice.
The same rule applies when Undo removes or replaces lyrics. A failed backup
stops the batch. Only completed writes appear as changes, so a partial run can
still be undone. The History window includes the whole action when its oldest
visible row would cut a change off from its backup.

The `zxx` marker belongs to the recording’s [language tag](https://picard-docs.musicbrainz.org/en/latest/appendices/tag_mapping.html#language).
Putting a placeholder in the lyrics field would make it look like words to
readers. Choosing **No lyrics** can replace both words and a track language,
so the two share a backup and an Undo. Restoring a language requires its
original values and encoding. Choosing words clears a standalone `zxx`.
Ordinary text changes leave other languages alone, including later edits
to them when undoing the text change.

An exact fingerprint protects later edits, including timestamp-only changes
that leave the preview identical. Undo has no dependency on LRCLIB and leaves
suggestion preferences, other tags, artwork and neighbouring files intact.

## Undoing an artwork change

Artwork has its own Undo, separate from tags, because it has its own store and
its own availability. One button per store, each honest about what it can do.

- A **replacement** is undone by putting the kept image back. If the backup has
  gone, no Undo is offered.
- An **addition** is undone by removing the image, or deleting a folder cover
  Harmonist created, so it needs nothing from the store.
- A target that no longer holds what the change wrote has been changed since,
  and is left alone and named.
- The undo keeps a copy of anything it overwrites, and refuses entirely if it
  can't: an undo is itself a destructive write.

Undoing artwork never rewrites tags, and undoing tags never touches artwork.

What to undo is worked out from the album's own records, by the history entry the
user clicked. A request can name an entry, but never a file or an image.

## What an artist NFO write records

A write into an `artist.nfo` (#981) is recorded the way a tagging is: each
mapped field's value before and after, and no copy of the file. Whole-file
backups were proposed (#917) and turned down. A whole-file restore can only work
while nothing else has touched the file, and Kodi and Jellyfin rewrite NFOs as a
matter of course, so the first rescan by a media server would end the undo for
good. Field values survive that. The price is that a write the writer gets wrong
has no backup to fall back on, which is why the writer checks its own work (see
[tagging](tagging.md#artist-nfos)).

**History follows a write, not an alias.** An album's ID is the album's alone,
so an old ID can be aliased to its new one. An artist's MBID belongs to the
artist, not to one file. Identifying a file takes it off its path-hash page and
onto the artist's, but undoing that can't alias the MBID back to the path hash,
or every link to the artist would lead to one file's page. So each write records
the page key it moved the file away from, beside the one it's under afterwards.
An artist's History is the writes that brought a file to its key or took one
away, so both pages show an identification and its undo. An old link to a
path-hash page leads, through the newest write away from it, to wherever the
file went.

**A biography's source is the write's, not the artist's** (#1018). The write
that fills one in records the Wikipedia article and the revision its text came
from. MusicBrainz's link already says which article is the artist's, but only
as it is now; once the link moves on, it no longer says where the file's text
came from, and crediting it would name the wrong article. The artist page
credits Wikipedia only while the file holds exactly the text that write put
there. An edit since, by hand or by a media server, makes the text no longer
Wikipedia's as written, and the credit goes with it.

The write records the Wikidata item the text was found through as well
(#1074), because the item is what says the text may now be about someone else:
once MusicBrainz links another, an update offers that item's article in its
place, and only while the credit stands (see
[tagging](tagging.md#artist-nfos)). A write from before the item was recorded
can't be compared, so its text stays; recording it now is what makes a later
correction on MusicBrainz reach the file.

**A picture is part of the write that fetched it** (#1020). It is a file beside
the NFO, not one of its elements, so it is recorded beside the fields rather than
among them: its name, its digest, and where it came from. It belongs to that
write all the same, because it came from the identity the write recorded: a wrong
identification's picture is of the wrong artist, and undoing the one should take
the other. The artist page credits the picture's source under it while the file
is still the one written, by digest, as the biography's credit lasts while the
text does.

**Its address in `<thumb>` is recorded apart from the fields** (#1433). The
fields are what MusicBrainz decides, and what an ignored update is judged by; an
address is neither. What the write took out is kept as it was written, with its
attributes and its place in the file, because a person or a scraper put them
there and Undo owes them back. It has a column of its own rather than a place in
the picture's record: a write can add an address to a picture that was there
already, and 1.39.0 would take such a record for a picture the write added, and
remove it.

## Undoing an NFO write

**An accepted write belongs to the application, not its HTTP request** (#1040).
Identify, Refresh and Undo serialize the final file check, mutation and recording
for the same NFO, with provider waits outside that boundary. The original NFO is
checked even when only a picture changes: its identity is why that picture was
chosen. Cancelling before acceptance abandons the proposal; after acceptance,
verification, audit and Undo detail, Activity and inventory refresh finish even
if the response is abandoned. Graceful shutdown stops new work, cancels pending
lookups and drains accepted writes through recording. Forced process termination
cannot give that guarantee. A changed file whose Undo detail could not be saved
is reported as a partial outcome, since claiming success would promise an Undo
that does not exist.

The same rules as a tagging's undo, for the same reasons. **The write is the
unit**: Undo puts back everything one write changed. **A field changed since is
left alone** and named in the result, so an Undo offered on an old entry is safe
after a media server or a person has edited the file. Undoing an identification
removes the MBID, and the file is Not identified again. An undo is itself a
write, recorded the same way, so it can be undone; one with nothing left to put
back records nothing. Undo isn't offered once the file has gone, or when it
can't be written safely, since a button that would only fail is worse than none.
Undoing a MusicBrainz update also ignores it, so that it isn't written again
([staying current](staying-current.md#ignoring-an-update)).

**A picture the write added is removed while it is still that file**, by digest,
as an album's artwork addition is: an addition needs no backup, since removing it
loses nothing that was there before. A picture replaced since is left alone and
named, as a field changed since is. Undoing that Undo puts its fields back but
not the picture, since nothing kept a copy; its services still have it.

**A picture a person replaced is put back** (#1400), from the copy kept before it
went ([artwork](artwork.md#a-backup-is-what-permits-a-replacement)). The one it
made way for is kept in turn, so this Undo can be undone. The record names each
picture that went, by the name it had and its digest. A name read back from it is
used only if it's one an artist's picture has, so a damaged record can't point a
write anywhere else.

**The picture's address goes back with it** (#1433), while the NFO still holds
the one the write put there. It's compared by the address and not the element,
since a media server that rewrites the file may write the same one differently.
One that has changed is left alone and named. An address the write took out,
leaving none, comes back only as the write's own picture goes: over a picture
put there since, it would name another.

**Undoing a creation removes the file, and only while it is untouched** (#1181).
Putting back the fields would empty it and leave it behind, as a Not identified
NFO nobody asked for. But deleting is the one undo that could lose something
Harmonist didn't write, and here fields aren't enough to tell: a media server
can have added its own beside ours, which all still hold what was written. So
the write records the digest of the file it made, and one that differs at all
since is left whole, with no Undo offered; every field in it can still be
corrected by identifying it again. The artist's page outlives the file, so the
removal is recorded under the page it was created from. It has no Undo of its
own, as there's nothing to put fields back into, and **Create NFO** is on the
page again.

**Filling in a new NFO is undone with its creation** (#1186). They're two
writes, and History shows both, but Harmonist alone has made the file, and
undoing only the second would leave one waiting to be filled in again
([staying current](staying-current.md#filling-in-a-new-artist-nfo)). So the
second write records the digest of the file it left, as the creation did, and
undoing it removes the file. The creation's own digest no longer matches by
then, so its entry offers nothing, and the Undo is on the write that finished
the file.

**An address written since doesn't end that Undo** (#1433). The picture can
arrive a day after the file was filled in, and its address changes the file, so
the Undo would otherwise go with nobody having touched anything. A write that
changes only the address records the file's digest before and after, and Undo
follows those back from the file as it is to the one that was made. Anything
else written in between leaves a gap, and the file is left whole as before.

As for albums, a request names a History entry and never a file: the file and
the values are worked out from the stored record, and only from an entry in
that artist page's own History.

**The file is the artist's, wherever its folder is now** (#1425). The record
keeps the path the write was made at, but a renamed folder takes its NFO with
it, and the MBID the write left in the file is what still says whose it is. So
once nothing is at that path, Undo works from the one NFO in the library with
that MBID. The path still decides between several, and is all there is to go by
for a file with no MBID. The background pass finds what was written to an
artist's NFO in the same way, before filling it in or looking up its image.

It isn't guessed at. With several to choose from and none at the path, or part
of the library unreadable, Undo isn't offered. Nor is it where the file at the
path no longer has the MBID and another does. That is how a mistaken
identification looks once it's put right, and the other file is then the
artist's own, which the write never touched.

**Undoing an artist folder rename** needs the two library-relative paths and
the directory's identity on disk (#1420). A replacement at the same path
could hold quite different files. Only the latest move of that same directory
can go back, subject to the same ownership and destination checks. Even an
empty folder at the old name belongs to someone. Going back also makes the
old path-based album IDs current again, so their links reverse direction
without forming a loop.
