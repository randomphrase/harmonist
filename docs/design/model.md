# The model

## Artist identity belongs to the credits

Artists derive from the albums' credits. MusicBrainz artist IDs distinguish
people who share a name and keep collaborations associated with each artist.
Names alone cannot establish identity, and an album-scoped key would change
when the album is matched. A credit therefore needs an MBID to give an artist
a page. Special-purpose identities such as Various Artists do not represent a
person or group to browse.

The artist list reflects the tags as they are, without judging them. Album tags
can lag behind MusicBrainz, after an artist merge for example, and the user may
have chosen to ignore that change. A missing or outdated artist ID is the
album's concern, settled by its own tag update, not a problem with the artist.

NFO location is not identity: moving a file within the library must not change
who it describes. Its MBID must agree with the album credits rather than a
directory name, so a collaboration cannot inherit an arbitrary parent's profile.

The MBID is read from one spelling of the element, `musicbrainzartistid`.
Consumers disagree, and none reads both: Kodi and MediaElch read only
`musicBrainzArtistID`, Navidrome's artist-NFO plugin only the lowercase form,
and Jellyfin either. Reading both would make the spelling something a write
has to choose, change and undo, for a format whose readers can't agree anyway.
So Kodi's element is left alone like any field Harmonist doesn't map, and a
file carrying only that one reads as having no MBID (#971).

A file without an MBID describes no one yet, so where it is serves as its
handle until it's identified: a hash of its path, as for an album without a
sidecar. Moving it changes the handle, not anyone's identity, since it has none
to lose. It is listed on its own rather than beside the artist its folder
suggests, because a folder is a hint, never an identity. An empty file is such
a file rather than a broken one: placing one is how a user picks out the
artists whose NFOs they want, without one for every artist in the library.
Identifying it writes the MBID into the file, which moves it to that artist's
page; its old handle leads there through the write's record, since an artist's
MBID can't be an alias for one file (see
[history](history.md#what-an-artist-nfo-write-records)).

The folder still has something to say, so the Inbox, where such a file waits as
an unmatched album does, offers the artists its albums credit (#996). They stay
offers. An artist credited on every album there is marked as the suggestion,
but identifying is still the user's click: a folder is evidence about whom a
file describes, and a file in an information folder has none at all. Only
Library albums count, since an album still in the Inbox may carry credits its
match will change; that is also the set an artist page lists. Two artists on
every album are a pair the folder can't split, so neither is the suggestion,
and the top of the library holds every album, so it suggests no one. The
offers are worked out from the scan whenever the Inbox is drawn and never
stored, so they follow albums into the Library with nothing to keep in step.
Each is named as MusicBrainz names it, with its disambiguation, so that two
artists of one name can be told apart (#982). That comes from a release already
stored for one of the albums, whatever its age, because drawing the Inbox asks
MusicBrainz nothing; without one, the tags' credit names the artist.

**Where a new NFO goes depends on the folder's name**
(#1181). It isn't asked who the artist is: the page that creates the file says
that, by the MBID its albums credit. It is asked only where that artist's things
are kept, and it answers only when it can't be mistaken: one folder, named as
the artist is, above an album that credits them. The name alone
isn't enough, since two artists can share one, nor is holding the albums,
since a label's or a decade's folder does too. An album's own folder is left
out, because a self-titled album's has the artist's name and players would read
the file as the album's. Case doesn't count, since a folder is often capitalised
differently from MusicBrainz ("Boards Of Canada"), but a folder with exactly the
name is taken over one without. Navidrome's
[artist NFO plugin](https://github.com/metalheim/navidrome-plugin-artist-nfo-metadata)
looks in that order, and it is the reader that finds a file by its folder's
name. Nor does the way an accent is encoded count, since macOS and SMB change
that by themselves. Another spelling does. Anywhere short of that there is no
place, and the page says why rather than offering the nearest folder. Nothing is
stored: the place is worked out from the scan when it is shown, and again when
the file is written.

**Correcting a spelling takes stronger evidence** (#1420). Navidrome's NFO
plugin distinguishes even two encodings of the same accent. That can explain
a missing biography where Harmonist sees a perfectly good home for the file.
Ignoring punctuation and accents can suggest a folder to check. Only a
complete scan can establish that there is just one such folder, every album
under it credits the artist, including those in the Inbox, and the credits
give one spelling. A different display name in the NFO has no bearing on
the lookup. The usual rules for creating an NFO stay the same.

Two NFOs with the same MBID are conflicting evidence. Choosing one silently
would hide that disagreement, so the artist's page shows both. The conflict
belongs to that one artist, not to the whole list. Likewise, a file whose
artist no album credits still describes an artist, so it belongs among the
artists rather than in a list of warnings. An unreadable file is an error, not
proof of absence.

Artists have their own page because NFOs and artist pictures describe artists,
while origin and audio format describe albums. A separate collection gives
each kind of item the search and filters that mean something for it.

List and Cards offer name-led and picture-led browsing of the same collection.
Keeping both accommodates libraries with different picture coverage. The layout
is a browser preference, not artist metadata, so it does not belong in an NFO.

## An artist's names

An artist goes by several names, and each place that names one shows the name
that answers its question (#1001):

- The **canonical name** is what Harmonist calls the artist wherever it means
  the artist: the Artists page and the artist's own page. It is the NFO's
  name, or without an NFO a name the tags credit.
- The **MusicBrainz name** is the artist's own name on MusicBrainz, the one
  Picard calls standardized. It names every link to the artist on MusicBrainz
  and every MusicBrainz candidate.
- A **credited name** is how one release prints one artist, MusicBrainz's
  "credited as", and an **artist credit** is a release's or track's whole
  credit: its credited names and the words between them. Both belong to the
  album, and are what its tags hold.

The NFO comes first because it is the library's own record of the artist, so
the page agrees with the file. An NFO that has fallen behind MusicBrainz is
brought into step by updating the file, as an album's tags are by their
update, not by a page quietly preferring MusicBrainz: that would leave the
file wrong and hide that it is. The link to MusicBrainz names the artist as
MusicBrainz does, so a disagreement stays in view. That name comes from what is
already stored: MusicBrainz's answer about the artist, or a release crediting
them. With neither, the link has the canonical name rather than the ID, which
nobody can read, and no request is made only to name it.

Without an NFO, the tags name the artist. The MusicBrainz name was the
alternative, but browsing asks MusicBrainz nothing, so it would mean reading a
stored release for every such artist each time a page is drawn, a cost that
grows with the library. The tags cost nothing, and under the default
**Standardize artist names** they already hold the MusicBrainz name for all but
an artist's former names, following MusicBrainz as each album's tags are
updated. Where albums spell an artist differently (*GY!BE*, *Godspeed You!
Black Emperor*), which spelling names them is arbitrary; an NFO is the way to
choose.

An album's credit links each artist to their page in the credit's own words,
with the canonical name as the link's tooltip. Rewriting the credit in
canonical names (*GY!BE & Friends* reading *Godspeed You! Black Emperor &
Friends*) would make every link name the artist alike, but it means rebuilding
the album's wording around names it never printed. The simpler choice stands
until experience says the difference matters.

**Standardize artist names** decides whether an album's tags hold credited
names or MusicBrainz names ([tagging](tagging.md#artist-names)). It changes how
an album's credit reads, never the canonical name: the setting is about the
album, not about who the artist is.

An ID keeps two artists of one name apart, but it doesn't tell a reader which
is which. MusicBrainz's disambiguation does. Beside a canonical name, Harmonist
shows it only where another artist in the library shares the name, as
MusicBrainz does: a comment beside every name would bury the two that need one
(#982). An artist with an NFO has the NFO's, or none. Tags carry no comment, so
one without has MusicBrainz's, from a stored release; that is read only for a
shared name, so the common case reads nothing. Beside a MusicBrainz name it is
always shown, since a candidate is chosen from among artists who may share a
name.

## An album is its release, not its folder

A library assembled over decades keeps one release in several places:
`Album/CD1` and `Album/CD2`, a box set filed disc by disc, a live album filed
under "Live Albums" away from the rest of the artist. Treating each folder as an
album gives several Library tiles, each holding a fraction of the tracklist and
each wrong about what it has.

So an album is **the files that name its MusicBrainz release**, wherever they
are. The scan reads every file's release ID anyway, so grouping on it costs
nothing extra. A folder with no release ID is still one album on its own; there
is nothing else to group it by.

There is deliberately **no containment rule**, such as "the folders must share a
parent". `Hybrid/Wide Angle` beside `Live Albums/Hybrid/Live Angle` is a
reasonable way to organise a library, and a boundary would forbid merges that are
correct anyway. The earlier rule based on directory nesting failed on exactly
this layout (#197).

### Duplicates must not merge

Dropping the boundary is safe only because two folders of one release are merged
only when they demonstrably hold *different tracks* of it:

- by **release-track IDs** when the files carry them. Different discs have
  disjoint sets and two copies of one disc have identical sets, so this reads
  what the folders hold rather than what they claim;
- otherwise by **distinct disc numbers**, which is weaker (what the files claim)
  but still exact;
- a folder with any untagged file, or a mixture of the two kinds of evidence, is
  never merged. With half the files untagged, two copies would compare as
  disjoint on the tagged half.

No evidence either way means no merge.

### Two copies get two identities

When the same release is on disk twice, each copy's ID is the release qualified
by where the copy lives. Without that, both tiles opened the same album, and an
action taken from either reached whichever copy the scan met first (#424). The
qualified ID is derived from the path rather than allocated, so it's the same on
every scan and can't move between copies as folders come and go. A release on
disk once keeps the bare release ID, which is every album in an ordinary library.

A link holding the bare release ID, written before a second copy appeared, opens
that copy while it's the only one and otherwise lists the copies rather than
choosing one. The copies share one history, because every event is recorded
against the sidecar's release, and each record names the folder it touched.

### Nothing on disk changes

Grouping is only a reading of what's there. Each folder keeps its own complete
sidecar, none is primary, and a folder moved out of the group is still a correct
album on its own. That's the point, because tolerating reorganised folders is
why this exists. The album's view of its sidecar is a merge of its folders'
sidecars, and anything the user decided about any part is taken as decided
about the album.

Anything that writes to an album must be given the album's files, not a folder:
tagging only the primary folder would silently leave the other discs on their old
tags.

## State is derived

Every album is in exactly one state, worked out from its sidecar and its files
each time Harmonist looks (see [principles](principles.md#state-is-derived-never-stored)).

| State | Derived when | Shown as |
|---|---|---|
| **Inconsistent** | The files in one folder disagree about which album they belong to. Checked first, whatever the sidecar says. | Inbox |
| **New** | There is no sidecar. | Inbox |
| **Needs MBID** | The sidecar names no release. A suggested release may be attached. | Inbox |
| **Tagging** | The sidecar names a release the files don't carry yet. | Inbox, briefly |
| **Needs Linking** | Tagged, from Bandcamp, and not yet linked to its purchase. | Inbox |
| **Incomplete** | Tagged, and fewer tracks are on disk than the files' own tags say the release has. | Library |
| **Complete** | Tagged, and nothing above applies. | Library |

A few choices in that table are worth explaining.

**Inconsistent is decided by release ID first.** When every file names the same
release, the folder is one album whatever its titles say: a ripper may fold a
disc's name into the album title, and that isn't two albums. Only when some file
has no release ID do the titles have to agree, since nothing else vouches for a
stray file dropped into the folder. There's no "ignore" action for Inconsistent,
because it would be a sidecar field that later needs hand-editing to undo.
Splitting the folder is the way out.

**Needs MBID is one state, suggestion or not.** An earlier design split it into
"needs review" and "needs MBID", which made swapping a wrong suggestion a round
trip through two states.

**Incomplete is read from the files.** A tagging writes the release's track and
disc totals into every file, as Picard does, so the expected count is already on
disk from the moment of tagging. An adopted library therefore shows Incomplete
immediately, with no lookups. Storing the count in the sidecar as well was tried
and removed (#195): it duplicated the tags, and could drift from them. Four
rules refine it:

- a disc entirely absent makes the album Incomplete with no known total, because
  that disc's length was recorded only in the files that are missing;
- files with no totals at all derive Complete, so an album Harmonist has never
  tagged isn't accused of missing tracks;
- a pregap the owner explicitly says is included in track 1 counts as present
  while that decision still describes the same rip; other absent tracks do not;
- a medium that is entirely absent *and entirely video* doesn't count, since
  Harmonist can't tag video and the user can't act on it. A partly present video
  disc still counts: having some of it suggests a failed rip, not a choice.

**An unreadable file makes the album Incomplete, not Tagging.** A file that
can't be opened is, for every purpose the user cares about, a track they don't
have. Tagging would invite a re-tag, which is a write to the drive that just
failed a read.

**Incomplete beats Needs Linking**, because a defect the user can act on should
be visible even on an unlinked Bandcamp album.

**Needs Linking has three exits besides a sync:** several purchases could be the
album and no rule can tell them apart (see [Bandcamp](bandcamp.md)); the user says
it wasn't bought on Bandcamp; or a full sync found no purchase and the user
accepted that. Each is recorded in the sidecar, because none can be derived.

### When the files and sidecar disagree

If the files consistently name a different release from the sidecar's, the files
win: the user re-tagged in Picard, as Harmonist asks them to, and reconcile
re-points the sidecar while keeping its store link and purchase, which are about
the same album. A re-tag in Picard that keeps the release but changes other tags
is noticed by the files being newer than the sidecar's last tagging, and the
sidecar's timestamp catches up. Writing artwork and undoing a change also leave
the files newer without being a tagging, so the history decides: the files'
newest write is Harmonist's own when it recorded a write to them at that time.
Any write of its own since the tagging would not do, because one artwork update
would then hide every later re-tag of that album.

### Transitions

```mermaid
stateDiagram-v2
    direction TB
    [*] --> NEW: folder found, no sidecar
    [*] --> INCONSISTENT: files disagree
    NEW --> NEEDS_MBID: reconcile finds a store URL or barcode
    NEW --> NEEDS_LINKING: reconcile, tagged and from Bandcamp
    NEW --> COMPLETE: reconcile, tagged
    NEEDS_MBID --> COMPLETE: release confirmed
    NEEDS_MBID --> NEEDS_LINKING: release confirmed, from Bandcamp
    NEEDS_MBID --> INCOMPLETE: confirmed with tracks missing
    NEEDS_LINKING --> COMPLETE: sync links the purchase
    NEEDS_LINKING --> NEEDS_MBID: full sync finds no purchase
    COMPLETE --> NEEDS_MBID: wrong match, or undo of the matching tagging
    COMPLETE --> INCOMPLETE: re-tag after the release gained tracks
    INCOMPLETE --> COMPLETE: missing tracks appear on disk
    COMPLETE --> NEW: Forget
    COMPLETE --> [*]: Re-download
    INCONSISTENT --> NEW: folder split
```

**Re-download leaves the state machine.** Between the archive and the download,
the album has no folder, so it derives nothing. It's held in memory and shown as
an Inbox card, and on the album's own page, until the replacement appears (see
[Bandcamp](bandcamp.md#re-download)).

## Identity

An album's ID is what links, history and actions hang on, so it has to be stable.

- A **matched album** is identified by its release's MBID, qualified by location
  when there are copies (above).
- An **unmatched album with a sidecar** carries a temporary ID in the sidecar,
  which moves with the folder if it's renamed.
- Clearing a multi-folder album's match gives its parts the same temporary album
  ID. They remain one decision while the release is reconsidered; the existing
  disjoint-track check still keeps duplicate copies apart. Confirmation replaces
  that temporary identity on every part with the selected release.
- An **album with no sidecar** gets a hash of its path relative to the library
  root. Relative, so re-pointing a bind mount doesn't re-identify the library;
  hashed, because the ID goes in URL paths, where slashes don't survive reverse
  proxies. A rename re-identifies such an album, which is unavoidable without
  writing something to disk. An earlier random ID lost all of an album's history
  on every restart (#114).

IDs change: matching replaces a temporary ID with the MBID, and a MusicBrainz
merge replaces one MBID with another. Correcting an artist folder's spelling
changes path-based IDs, as does undoing the correction. The old ID is known
only at the moment it changes, so an alias from old to new is recorded then,
and history follows the chain of aliases. That's what keeps an album's
history and old links intact through re-identification.
