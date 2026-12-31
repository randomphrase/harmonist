# Tagging

## Pregap tracks

MusicBrainz supplies a medium's hidden pregap separately from its ordinary
track list. It remains track 0, and contributes one to the per-disc track total,
as Picard writes it. Positions come from MusicBrainz rather than list indices,
so including the pregap cannot renumber the ordinary tracks.

An absent pregap file does not establish that its audio is absent. A rip can
join it to track 1. When a uniquely identified track 1 is within two seconds of
the combined lengths, and no separate pregap is present, the assignment editor
offers an explicit owner decision. Duration makes that choice available; it
never assigns a file or establishes audio identity automatically.

Accepting the draft records the combined-rip decision in the sidecar and credits
only that pregap toward completeness. The release's totals and track identities
remain unchanged, as in Picard. The decision is scoped to the release, both
track identities, and the reviewed file duration and total: a changed duration
or tagged layout cannot silently reuse it. Scans need no cache or
network access to apply it. Other missing tracks still matter, and editing the
assignments can reverse the choice. Neither acceptance nor reversal splits audio.

## The owned set

Harmonist promises not to touch tags it doesn't understand. The **owned set** is
that promise made concrete: the fields Harmonist writes, overwrites and
removes, and no others. Everything else on a file is left exactly as found: the
comment carrying a Bandcamp URL, a genre set by another tool, ReplayGain, ratings.

Each format maps the owned set to its own tag names and **clears that mapping
before writing**. So a field the new release doesn't have, such as a catalogue
number, is removed rather than left over from the previous release. When only one
format did this, correcting a wrong match left the wrong label on MP3 and M4A
files indefinitely (#149). Defining the set once, for every format, is what makes
the formats agree.

Fields are split by **scope**: album fields have the same value on every track,
track fields may differ. Some track fields look album-level but aren't: media,
disc subtitle, disc number and track total come from the *disc*, so they differ
between the discs of a set. Scope decides how a change is recorded and shown: an
album-level change is listed once, not once per track.

**Artwork is not in the owned set.** A compilation's per-track covers are user
data a re-tag must not destroy, and clearing artwork with the other owned fields
would erase them. Artwork has its own rules (see [artwork](artwork.md)).

**Audio format is read-only file evidence.** It follows the track view's scope:
one value when the files agree, individual readings when they differ, so the
reader can locate a different encode beside its track. It has no MusicBrainz
counterpart and never counts as a tag change. Ordinary variable-bitrate
variation is part of one encode, not evidence of inconsistent formats (#720).

**The comment is the user's.** It carries the Bandcamp URL that matching depends
on, and other tools use it too. Picard puts the release's disambiguation there;
Harmonist shows that on the album page instead.

## Picard compatibility

Harmonist writes the tags Picard writes, under Picard's names, so a library can
move between the two and players read it the same way. A few details matter more
than they look:

- **Track and disc totals have two spellings in Vorbis comments.** A ripper
  may write only one, so either spelling counts as the same fact. When they
  disagree, Picard's `TOTALTRACKS` and `TOTALDISCS` take precedence over
  `TRACKTOTAL` and `DISCTOTAL`. A missing duplicate alone warrants no write.
  A tagging writes both spellings together so readers agree. Undo needs the
  original comments, including any total in a number like `3/11`, because a
  single count cannot say which spellings were there or whether they agreed.
- **Release type is multi-valued and lower-case**: the primary type then the
  release group's secondary types (`album`, `live`), as Picard builds it.
  Navidrome has no other source for "this is a live album".
- **Labels and catalogue numbers are multi-valued**, collected separately, since
  a release can name several of each.
- **Compilation is decided by identity, not by name.** The flag is written when
  the release artist is MusicBrainz's *Various Artists* entity, by ID. Matching
  the string "Various Artists" would flag a real band of that name and miss a
  release credited in another language. It is deliberately *not* the release
  group's "compilation" secondary type: a single artist's greatest hits carries
  that, and flagging it makes players split the album into one album per track
  artist, the failure the flag exists to prevent.

### Why Picard parity is audited by hand

The tests that check the tag mappings are built from Harmonist's own constants,
so they catch a missing or extra tag but can never catch a *name*, *case* or
*number of values* that disagrees with Picard. The facts they'd need live in
Picard's source, which isn't a dependency.

So parity is checked by periodically auditing the mappings against Picard's
source, across five things per tag: its name in each format, how many values it
holds, its case, how values are joined, and which part of MusicBrainz's data it
comes from. That audit found release type written as a single value, original
date in the wrong case, and labels cut to the first one. All three were
invisible to the tests, the album page and the update check at once, because a
reader that truncates compares equal to a writer that truncates.

Last audited 2026-09-01, against Picard 3.0.0rc1. Worth repeating after each
major Picard release. The credits below were checked against Picard's
`release-3.0` when they were added (#680), and their native names are tested
as Picard's literal strings rather than as Harmonist's constants.

### Composer, lyricist, writer and work

Picard writes these from MusicBrainz **relationships** rather than artist
credits: a recording is linked as a performance of one or more works, and the
people who wrote a work are credited on the work. A release can credit a
composer itself, which soundtracks sometimes do. A track's credits are the
release's, then each performed work's.

**Always written, with no setting.** Picard fetches track relationships only
when its "Use track relationships" option is on, and it's off by default. Its
stated reason is cost: a larger download that loads albums more slowly and
loads MusicBrainz more. Harmonist's cost is different. The relationships come
in the release request it already makes, and its budget is per request, not per
byte, so the cost is a larger stored release and nothing else. There was no
remaining case for not writing them.

**What MusicBrainz answers is what's written.** A release that links no work to
a recording has answered: the track's credits are cleared like any other owned
field the release lacks, including a composer that came from another tool.
That follows from [MusicBrainz being canonical](principles.md#musicbrainz-is-canonical),
and Undo reverses it. Keeping such a value would be an exception with no rule
proving it equivalent. The exception is a release MusicBrainz *can't* answer.
Above 500 recordings, its web service leaves out every recording's
relationships (to avoid timeouts on audiobooks), and the response is
indistinguishable from one with no works. There the tagging keeps the file's
credits as they are, and records no change.

**One entry per person.** Picard collects composer names, sort names and IDs
into three lists independently, each without duplicates, and players pair them
by position. Two composers sharing a name then leave one name beside two IDs.
Harmonist removes duplicates by person instead, so the lists always pair up; the
output is Picard's whenever no two people share a name.

**Picard's names, format by format.** On MP3 the work goes in `TXXX:WORK`, not
`TIT1`: Picard writes the work to `TIT1` only under its iTunes compatibility
option and uses it for grouping otherwise, so `TIT1` isn't owned. On M4A the
work goes in `©wrk`; Picard also reads `----:com.apple.iTunes:WORK` as the work,
but doesn't write it, and Harmonist leaves it alone. The MP4 writer atom is
lower-case, as `originaldate` is, because Picard has no mapping for it and
writes the name as it stands.

**A credited name follows the artist-name setting** ([below](#artist-names)),
as an artist credit does. The XML carries no aliases on a relationship's
artist, so a composer credited under a former name is standardized where
Picard, reading the JSON, may keep it (#690).

Lyricist and writer have no sort name or ID in Picard's tags, so Harmonist
writes their names only. An instrumental performance credits no lyricist, as in
Picard. Performers, conductors, arrangers, the work's language and the parent
work of a movement are separate questions, not part of this.

### What isn't written, and why

"Not written" doesn't mean "removed": anything outside the owned set is kept, so
a library tagged by Picard with composers and performers keeps them.

| Picard tags | Decision | Why |
|---|---|---|
| Genre | Deferred (#12) | Every other tag is a fact MusicBrainz states; genre is folksonomy: user-voted, contested, inconsistent between an artist's releases. Picking one isn't an exact match. It's also the tag most likely to be curated by the user, and players keep their own. A genre from elsewhere is never touched, and isn't shown on the album page: there is nothing to compare it with, so all it could report is the files disagreeing among themselves (#224). |
| Performers, conductor, arranger, producer, engineer and the other relationship credits | Undecided | The relationships are already fetched for [composer, lyricist, writer and work](#composer-lyricist-writer-and-work), so the cost is no longer the request. What remains is how far to go: Picard's performer tags carry an instrument or role in the tag name, and each credit added is more for the update check to report as MusicBrainz is edited. |
| Comment | Never | The user's; see above. |
| Original album and original artist | Leaning no | Needs a second lookup per release group; the original date already covers what users sort on. |
| Lyrics and track language | Separate write | Only applying the reviewed [lyrics choices](external-services.md#lrclib) authorises a change. Keeping them outside the owned set prevents a re-tag from clearing them and gives them [independent Undo](history.md#undoing-embedded-lyrics). |
| BPM, key | No source | Would need tempo and key analysis, which Harmonist doesn't do. The AcoustID check only fingerprints the audio. |
| AcoustID, MusicIP fingerprints | Never | [Audio inspection](external-services.md#acoustid) is independent of tagging. Existing fingerprint tags belong to the owner. |
| Disc ID | Never | Comes from a physical CD's table of contents. |
| Album and title sort | Nothing to write | MusicBrainz has sort names for artists only, which are written. |
| Copyright, encoder, original filename | Never | Facts about the file, not the release. |
| Podcast, TV and iTunes-store tags | Never | Not music-library data. |
| Release date | Nothing to write | Picard doesn't fill it from MusicBrainz either. |

## Tags read for provenance

The other half of the split the owned set draws: tags read **only** as evidence
of where an album's files came from (#632). They're never written, never cleared
and never compared with MusicBrainz, and a tag joins the set only when something
reads it. What they decide is whether an album is a download, which
[contributions](contributions.md#which-albums-qualify) depends on.

Automatic detection needs positive evidence: a store's own mark or a linked
Bandcamp purchase for a download, or AccurateRip's verification for a rip. Neither, or both, is no answer. Marks
can survive copying metadata between files, so the owner's explicit choice can
overrule them without erasing the evidence.

| Tag | Proves | Why |
|---|---|---|
| `UPC` | Nothing on its own | The barcode a download was sold under, once something else proves it's a download. CD rippers write it too; dBpoweramp does, from its metadata providers. |
| Comment with a Bandcamp URL | Download (Bandcamp) | The first comment, as Bandcamp writes it. Names the release as well as the store. |
| `QBZ:TID` | Download (Qobuz) | Qobuz's per-track ID. It survives XLD's FLAC-to-ALAC transcode. |
| Comment `Amazon.com Song ID: …` | Download (Amazon) | In any comment frame. |
| Comment `Purchased at Beatport.com` | Download (Beatport) | In any comment frame, since Beatport's genre comment comes first. |
| `AccurateRipResult`, `AccurateRipDiscID` | Rip | dBpoweramp's verification of a physical disc. Nothing but a rip produces one. |

Deliberately not evidence:

- **Hi-res audio** proves the files aren't from a CD, not that they were
  downloaded: vinyl, SACD and Blu-ray rips are hi-res too.
- **A CD table of contents** (`iTunes_CDDB_1`) is synthesised by XLD from the
  track lengths on any transcode, so a download can carry one. It's read only
  for a [disc ID search](matching.md#disc-id-search), which lists candidates for
  review.
- **`MEDIA`** is owned: Picard and Harmonist write it from the release, so it
  describes the match, not the files.
- **Juno's and eMusic's marks** don't name their store clearly enough.

### The origin

All of that evidence comes to one conclusion: the album's **origin**, the single
place it points to (Bandcamp, Qobuz, Amazon, Beatport or CD), or **Unknown** when
it points to none or to more than one (#634). Two stores' marks are as
inconclusive as a store's mark beside a rip's. Harmonist's own Bandcamp download
settles automatic detection.

A link to a Bandcamp purchase counts as Bandcamp evidence beside the tags
(#867). Only an exact match in the owner's own collection makes one, and the
commonest reason a purchase's files lack Bandcamp's comment is a conversion or a
retag that dropped it, which leaves the album no other evidence. Counting it as
evidence rather than as a settlement keeps the rule below. A purchase beside a
rip's or another store's marks is still Unknown.

The origin names the files, not the purchase. A CD bought from Bandcamp and then
ripped is a CD. Inherited purchase comments cannot disprove the owner's knowledge
of that rip: replacing an iTunes library entry's audio can retain the old
download's metadata (#694).

An explicit choice overrides both tags and Harmonist's download record, since
files can be replaced outside Harmonist. It survives retagging, rematching and
scanning; a new Re-download starts with the replacement's provenance. Unknown
is a real choice, distinct from returning to detection. The choice is recorded
in every folder of the album; conflicting choices on separately adopted parts
derive Unknown until resolved. The tags stay visible, and a user choice is never
described as verification of the audio.

It's one conclusion shared by its readers. The album page shows it, and
[contributions](contributions.md#which-albums-qualify) treats an album as a
download exactly when its origin is a store. Barcode discovery also uses it to
[narrow Qobuz suggestions](matching.md#barcode-search). So the page can't name
an origin the checks disagree with.

### Origin and additional tags

The album page groups origin with the album's identity. These tags and the
comment appear by their literal names in a section of their own. They answer
"where did these files come from", not "does this match MusicBrainz", so they don't belong in the Album
section's comparison. The comment was shown there, never compared, until #634
moved it.

A tag's value follows the Album section's consensus: the value most tracks
carry, with the tracks that disagree one click away. The exception is a tag
where every track carries its own value. There's no majority to show, and
calling track 1's value the answer and the rest outliers would read as a
problem, so the row says the values differ on every track and lists each one.
`QBZ:TID` and AccurateRip's per-track CRCs always look like that, but Harmonist
doesn't need to know which tags are meant to vary.

The section shows only tags Harmonist reads for analysis, which keeps it from
becoming a tag dump. An album with none of them, and nothing else settling its
origin, has no section at all.

## How significant a change is

Every owned field has a **significance**, which says how much of the album a
change to it calls into question:

- **Settings**: a value moving from one spelling the release legitimately has
  to the one the user's [spelling settings](#transforms) select. The lowest level,
  because it's the only one whose content the user chose: whoever trusts
  MusicBrainz's casing fixes trusts the changes they asked for, and not
  necessarily the reverse. Never declared for a field; only reached when the
  release proves the value on disk is one of its own spellings.
- **Cosmetic**: the same value spelled differently (case, spacing,
  punctuation). Never declared for a field; only reached when a change turns out
  to be small.
- **Enrichment**: MusicBrainz filling in or correcting a detail: a date, label,
  catalogue number, ISRC, sort name, or a track's composer, writer or work,
  IDs included.
- **Structure**: the layout: track and disc numbers and totals. The layout is
  evidence of which release this is, so a changed tracklist is always reviewed
  track by track before it's applied (#530).
- **Identity**: what the album or a track *is*: titles, artists, release type,
  and the MusicBrainz IDs of the release, its tracks and its artists.

**Significance is not whether a change needs review.** Those are two questions,
and answering both with one word was an earlier mistake: a slight change can
still want a look, and a far-reaching one can be something a particular user is
happy to have applied. Significance is a property of the change; review is a
policy over it. Today every level needs review, deliberately: the classification
hasn't been watched against a real library yet, and starting closed means an
unattended pass can't write anything. Letting a user trust a level is the planned
next step (#273).

**A field is declared at its highest significance and lowered, never raised.** A
title change is Identity unless it's only a spelling of the same title, in which
case it's Cosmetic. Overstating a change costs the user a glance; understating a
retitle as a spelling fix would, under a trust setting, be a write nobody agreed
to.

**"The same spelling" canonicalises and never strips.** It folds Unicode forms,
every kind of dash, every kind of quotation mark and apostrophe, whitespace and
case, and nothing else, because an adopted library arrives with straight
apostrophes where MusicBrainz has curly ones, full-width brackets in CJK titles,
and decomposed accents. It's a rule over Unicode's own character classes rather
than a list of characters, since a list is never finished and runs out first in
the scripts Harmonist handles least. It never removes characters: `Live?` and
`Live!` stay different titles.

**A credit list appearing is Enrichment; a credit list changing is Identity.**
The multi-artist tags are recent additions to Picard, so most libraries lack
them. Filling one in where the single credit already said the same thing is
MusicBrainz adding detail; names that *change* mean the album is credited to
someone else.

**A credit list split out of one joined value is Enrichment too (#804).** ID3v2.3
can't hold several values in a frame, so Picard writes a collaboration there as
`Astral Projection/DJ Jörg`, and its artist IDs likewise. Writing the same names
or IDs back as a list, in the same order, credits nobody new: what arrives is
where one artist ends and the next begins. The split must give exactly
MusicBrainz's list, with no trimming, case folding or reordering, because
anything looser would be guessing at who made the track. A name can itself
contain a slash (*AC/DC*), so the names alone can't rule out a single artist
becoming two; the IDs can, since a genuine change of artist changes them, and
an album takes the level of its furthest-reaching change.

**The album's and its tracks' identifiers never drop below Identity when they
move**, even when the change is probably a merge on MusicBrainz. A release
merge is provable, once, when the fetch redirects
([external services](external-services.md#merges-and-deletions)). An ID that
simply arrives different inside a release gives no such evidence: it could be a
merge, a re-pointing, or a track replaced outright.

**Work and composer IDs are Enrichment however they change** (#1191). Identity
is what the album or a track is, and these IDs identify what a track credits:
the composition it performs, and who wrote it. Neither says which recording the
track is or how a player groups the album, as an artist credit does. A work or
composer ID can move for every reason the album's own IDs can (a merge, a
re-pointing, somebody else entirely), and under each the album and its tracks
are the same ones, with at most a credit corrected, which doesn't warrant
review. The names were always Enrichment for that reason. The earlier rule held
the IDs at Identity unless they were arriving where there were none (#680), and
it put albums in the Inbox over a band re-credited from composer to writer on
its own songs: Picard writes no ID for a writer, so the composer ID went with
nothing in its place, though nothing about the album had changed.

**Artwork isn't on this scale.** It says nothing about a picture. An image write
is described by what it does instead (see [artwork](artwork.md)).

## Accepted spellings

Some fields have more than one correct value for the same release, because Picard
can be configured to write them differently. Each accepted spelling is derived
exactly from the release in hand, never from a pattern, which would be a guess.

- **Album title with the release's disambiguation**, as Picard's option writes it:
  *Selected Ambient Works Volume II (expanded edition)*. Only that exact string is
  accepted. A looser rule accepting any bracketed suffix would guess at an
  identity the release states outright.
- **Artist names as credited or standardized** (see [artist names](#artist-names)):
  *Florence and the Machine* or *Florence + the Machine*, in the display credit, the sort credit and
  the artist lists, and in the composer, lyricist and writer credits.
- **Any country the release was issued in.** MusicBrainz reduces a release's
  events to one country; Picard lets the user prefer another of the release's own
  countries. A country the release doesn't list is still reported.

They're treated differently, because only some have a setting. The title and
artist spellings a library carries are the user's [settings](#transforms) to
choose, so a supported spelling other than the chosen one is an update of the
Settings level. A **supported spelling** is exactly a value some combination of
the settings writes for this release: Harmonist runs the write under each and
collects the results, rather than describing them by rule. That keeps the set to
the release's own strings and in step with the write by construction, and it
means a value mixing two settings (one artist standardized, another not) is no
setting's spelling and keeps its ordinary significance. No setting chooses a
country, so a second one is tolerated: it isn't an update, and the album page
doesn't show it as a difference, because a difference the user can only silence
by giving in isn't worth showing. Counting it would put a Picard-tagged library
in the Inbox on the update check's first night (#283, #346).

Either way, accepted spellings matter only where Harmonist decides whether
there's **an update to take** and how significant it is, never in the record of
what a tagging changes. That record is also what undo is built from, and a write
replaces the whole tag set regardless. Filtering an accepted spelling out of it
once made a re-tag replace the user's album title and leave no way back (#545). A
change that isn't a reason to tag is still written, and still recorded.

### Transforms

A **transform** is a named, user-enabled choice of which accepted spelling a
tagging *writes*: the exactly derivable equivalent of a Picard option or tagger
script. Album disambiguation can be applied always or conditionally.

**A transform only chooses among spellings the release has.** The accepted set
never depends on which transforms are enabled; the setting picks a member of it.
That's what lets a change be classified Settings at all: the release proves the
value on disk was one of its own spellings, and the new value is the one the user
chose. A value that isn't in the set, such as a MusicBrainz retitle arriving at
the same time, keeps its ordinary significance. A transform reads the release
and any library context, never the existing title tag, so unchanged inputs give
the same result on every application.

Conditional disambiguation (#722) also takes a snapshot of library membership:
another distinct release in the same group selects the disambiguated spelling.
Membership chooses between the same two accepted spellings, so it does not
broaden what counts as a Settings change. Counting release IDs avoids adding an
identical suffix merely because the same release is held in two encodings.
Missing or identical comments are allowed; uniqueness is not what the rule
promises, and independent reviewed updates can temporarily leave equal titles.

Membership comes from scanned tag identities and the latest stored release
data, never from title similarity or new MusicBrainz requests. It is derived in
memory, because persisting the decision would go stale when another album
arrives, leaves or changes its match. A rematch excludes this album's old
identity while keeping any other copies; its candidate supplies its new group.
Reviews bind the resulting title as well as the release snapshot, since a
library change can now change the proposed tags without MusicBrainz changing.

**The library converges on the setting**, existing albums included, whichever
way the setting points (#685). The update check plans exactly what a re-tag would
write, under every spelling setting, so an album carrying another supported
spelling has an update and one carrying the chosen spelling has none. Changing a
setting re-judges the albums whose stored release would be written differently
under the new settings, without reading any files to decide or making any
requests. Changes in group membership re-judge the affected groups after the
scan publishes them, including albums whose own files have not changed.

That replaced "transforms affect future taggings only", which kept the update
check free of settings and turning a transform on free of consequences, but left
a library permanently split between conventions, with no way to bring the albums
on disk into line short of re-tagging each for some other reason. Convergence is
what a user setting a convention wants; the costs are contained by the level
rather than by hiding the change:

- **Off is a choice like any other.** A tolerant "leave existing titles alone"
  option was considered and not taken: a user who turns disambiguations off wants
  them off everywhere. Turning one off offers updates that remove data from
  titles, so the Settings page warns before it's saved that the updates will be
  pending.
- **It's a flood the user caused**, so it isn't news. A Settings change that
  changing a setting brought is never announced. The same goes for one an
  upgrade produces.
- **Ignore doesn't apply.** Ignore waits for MusicBrainz to change, and nothing
  about MusicBrainz is in question; the remedy is the setting. An album with
  only a Settings change offers no Ignore, and an album ignored for a
  MusicBrainz change keeps its Settings change waiting until the ignore lapses.
  Per-album exceptions to a setting are a separate question.

The accepted spellings and the write that chooses between them are kept together,
because the album page and the tagger computing "the same album" separately has
already caused one library-wide false alarm (#283). Only choices that can be
derived exactly from the release will ever become transforms (#284).

### Artist names

Picard 3.0's **Standardize artist names** (#678) is copied as Picard has it:
the same three choices, the same multi-value checkbox, under Picard's own option
names and values so a user can match the two tools by name. A credit names an
artist twice: the name printed on this release (*Florence and the Machine* on
*Dog Days Are Over*) and the artist's own (*Florence + the Machine*). "Do not
standardize" writes the first; "variations and name changes" writes the second;
"variations only" writes the second unless the credit is a **former name**, a
name the artist used to go by (*Mos Def*, now *Yasiin Bey*). What counts as a
former name is MusicBrainz's alias typing, not how famous the change was:
Prince's releases as *The Artist (Formerly Known as Prince)* use a name
MusicBrainz records as a search hint, so both standardizing choices write
*Prince*, as Picard does. "Always standardize
multi-valued artist tags" applies the artist's own name to the lists players
group by, whatever the display credit says. A kept name sorts under its own
alias's sort name where it is one, as in Picard; Harmonist used to sort it under
the artist, which is what "name changes" writes, so that change is a Settings one
too.

**The default is "variations only"**, Picard 3.0's own. That's a change for
existing Harmonist libraries, which were written as credited: albums with a
credited variation get a Settings update after upgrading. Matching where Picard
is going was preferred to matching where existing Picard libraries came from;
older Picard installs defaulted to not standardizing, and a user with that
library can choose it.

**A former name is an ended alias, and the evidence comes with the release.**
Telling a former name from a variation needs the artist's aliases, so they're
included in the release request rather than fetched per artist: the request
budget is per request, and an alias edit then moves the release's version like
any other edit, so it reaches the update check and lapses an ignore. Adding them
orphaned the release cache once, refilled as albums are looked up again.

Harmonist reads MusicBrainz as XML, and the XML has no "ended" flag for an
alias, only dates. So an alias counts as ended when it has an end date. One
marked ended without a date reads as current, and the credit is standardized
where Picard, reading the JSON, keeps it. That divergence is visible as a
Settings update, and dating the alias on MusicBrainz removes it; reading
MusicBrainz as JSON would remove it everywhere (#690). Fetching aliases from
the JSON service separately was considered and declined: a second request per
artist, for a gap MusicBrainz's own data can close.

No warning accompanies the choice, unlike turning the disambiguation off.
Standardizing changes how a credit is displayed, not what the files know: the
artist's identity stays in the IDs either way.

## Writing only what changed

A tagging first reads each file's owned tags and works out what would change. A
file with nothing to change isn't written at all, and nothing is recorded for it.

That matters beyond saving work. An untouched file keeps its modification time,
and a file newer than the sidecar's last tagging is how Harmonist notices that
someone re-tagged it in Picard. Rewriting unchanged files would make every
tagging look like an outside edit.

The one thing a per-field comparison can't see is an old spelling of an owned
tag that a write would remove, such as an MBID under a name Picard used to use. A
file carrying one is written even when nothing else changed. A derived tag, like
original year beside original date, isn't treated as leftover: a write produces
it again, so its presence is normal.

**Absent is one state.** No value, an empty string and an empty list all mean
the tag isn't there, because Harmonist never writes an empty tag; a field with no
value is removed.

## Artist NFOs

An `artist.nfo` gets the owned-set promise too (#981). Its **mapped fields** are
the ones MusicBrainz decides: the artist ID, name, sort name, type, gender,
disambiguation, and the dates the type uses. Everything else, the genres, style,
mood and discography, is the file's, and a write leaves it alone, as
it does a biography the file already has, or a picture beside it. `<thumb>` goes
with the picture, below. A mapped field MusicBrainz has no
value for is removed, as an owned tag is. There is no choosing fields one by
one: MusicBrainz is canonical, so a value that's wrong there is corrected there.

**A biography is filled in, and replaced only when MusicBrainz's link moves**
(#1018, #1074). MusicBrainz has no
biographies, but it links an artist to their Wikidata item, and the item links
to an article in each Wikipedia. Following those links finds the article with no
name matched, so it is MusicBrainz's say on who the artist is. A wrong article
means a wrong link, put right on MusicBrainz. The text is the article's
introduction, from the first Wikipedia in the configured languages that has one.
It's a third kind of field, between mapped and the file's: written where the
file has no biography, and otherwise left alone, as an artwork addition is
written and a replacement waits for a person. The file's own biography may come
from Kodi's scraper, from Jellyfin, or from the user, and nothing about it says
it is worse than Wikipedia's.

Nor is a biography written once kept current. Introductions are edited
constantly and sometimes vandalised, and rewriting one would set off every
media server's rescan of the file, for text that says nothing about who the
artist is. A different Wikidata item is another matter: MusicBrainz has
corrected who the artist is, and the text Harmonist wrote may describe someone
else. So once MusicBrainz links another item, Harmonist's own biography is
replaced by the new item's article, as an update a person applies whatever the
threshold, as an artwork replacement waits for one. Only the item counts: an
article renamed, or one appearing in a language listed earlier, is closer to a
revision, and changes nothing. Only Harmonist's text is replaced, by the test
behind its credit (see [history](history.md#what-an-artist-nfo-write-records)),
and only where its write recorded the item; one written before the item was
recorded has nothing to compare it with, and stays. A new item with no article
leaves the text as it is, since there's nothing to replace it with.

A missing biography arrives as an update too. The read behind an artist page
and the background update check look one up and offer it, at Enrichment
([staying current](staying-current.md#the-background-update-check)), and
**Apply** writes the text that lookup kept, asking Wikipedia nothing. Reading
the artist from MusicBrainz again with the ↻ beside **MB checked** on the
artist page (#1022) fills in one that is missing at once, as does identifying
it again. That's how a biography arrives once someone adds the
Wikidata link on MusicBrainz, the correction belonging there. The ↻ fills in
and writes nothing else: an album's re-read doesn't re-tag either, and a mapped
field MusicBrainz has since changed, or a replacement, is an update, below. Why a file
has no biography is said on its Biography row rather than in the answer to a
click, which is gone once read; the row takes it from what the last read found,
and the page asks nobody when it is drawn.
Wikipedia's text is CC BY-SA, so the write records the article and revision it
came from, and the artist page credits Wikipedia while the file still holds that
text (see [history](history.md#what-an-artist-nfo-write-records)). The file
holds only the text, with no credit, since players show whatever is there.

**A biography is written as HTML.** The players that read the file render a
biography as HTML. Navidrome turns every newline into a space first, and
Jellyfin reads the text as Markdown, where a lone newline is a space too, so
Wikipedia's plain text, a paragraph to a line, reached both as one block. The
paragraphs are escaped and kept apart by line breaks rather than paragraph
elements, whose margin would push the first line down Navidrome's three-line
preview. Kodi shows the markup as text, but Kodi's NFOs already part ways over
the ID element (#971): no form suits every reader, so supporting Kodi is a
choice of reader, not a better form (#1031). Harmonist's own pages read a
biography as HTML too, so Artist info shows what the players show, except that
a plain-text biography's newlines, Kodi's or a person's, still break its lines.

**A picture is filled in beside the file, never replaced** (#1020), by the
biography's rule: written where the folder has none, and otherwise left alone.
"None" means no local `<thumb>` and no `artist`, `folder`, `cover`, `poster` or
`thumb` image in the NFO's folder. Each of those is a picture some player
already shows, so it isn't second-guessed, even where Harmonist's own page
doesn't show it; the page says which file stopped the lookup instead. The
picture comes from fanart.tv, or else Wikimedia Commons, both reached through
the artist's MusicBrainz identity (see
[external services](external-services.md#fanarttv-and-wikimedia-commons)), and
is written as it comes, whatever its shape: players crop to their own, and
Harmonist crops nothing anywhere else. Only a JPEG or a PNG is written.

**The picture is `artist.jpg`, or `artist.png` for a PNG.** No one name works
for every reader. Navidrome reads `artist.*` in the inferred artist folder or
up to two folders above it, and Plex reads `artist` among others. Those are
Harmonist's destinations, and its own page reads `artist.*` too. Kodi reads
`folder`, `cover` or `thumb`, and Jellyfin `folder`, `poster` or `cover`, so
their users can copy the file under one of those names, which then counts as
the folder's picture.

**A fanart.tv picture's address goes in `<thumb>` as well** (#1433). The local
file is what lets every player show the picture offline, but Navidrome's two
artist-NFO plugins read only an address, so they show nothing from an NFO kept
in a separate artist information folder. The file and the address have to name
one picture, or two players would show two, so whatever writes the one writes
the other:

- **A picture filled in brings its address only where the NFO has none.** One
  that is there is someone else's choice, by the rule a picture itself is filled
  in by, even though a player reading it then shows another picture than the
  folder's. A person's choice replaces both.
- **Only fanart.tv's.** Its addresses are made for players to fetch and name one
  upload each. A file on Commons can be replaced under the same address, so
  choosing one takes the old address out and writes none.
- **One plain `<thumb>`, after any other.** The plugins disagree on which to
  take: one the last, whatever it's of, and the other the first that isn't a
  banner or the like. A portrait's `<thumb>`, with an `aspect` of `thumb` or
  none, makes way for ours. A banner, a logo or fan art stays.
- **A local file named in `<thumb>` is never replaced.** It has already made
  the choice, as below.

**What a person chose stands or falls whole**: if either can't be written, the
other goes back. The NFO goes first, because it can be refused, by a file that
changed or that can't be edited safely, before the folder is touched. A picture
filled in goes first instead and stays if its address can't follow, since it's
what every player reads, and withholding it would leave it to be fetched again
for good. The address is then left to a person, in the **Image** section, which
offers the picture the artist already has where its address is missing.

**A missed picture belongs to the artist first** (#1424). A picture
identified through the NFO can be out of reach of
[Navidrome’s search](https://github.com/navidrome/navidrome/blob/v0.66.0/core/artwork/resolve.go#L265-L325)
even when every album is filed consistently. Local pictures are optional.
Without a picture, a failed search says nothing about which albums
disrupt discovery. A warning needs an existing picture Navidrome may miss.

Each album outside the picture folder can keep the search too high.
Those albums earn the warning together when excluding the whole group
lets Navidrome find the same picture from the remaining albums. If links
offer several solutions, the smallest group keeps the most albums in
place. A tie leaves the warning on the artist because neither group
uniquely explains the problem.

A lone album can still have a useful place to go. The suggested folder
is where Navidrome would find the picture, which may be above the search
start or contain a link to the file. A folder name alone cannot establish
ownership, and a picture already reachable through another lookup needs
no warning. Counting the whole Library keeps the finding stable when a
search hides some of the albums.

**Only a person replaces a picture** (#1400), by choosing another on the artist
page. Every `artist.*` in the folder then makes way for the one chosen, since
two of them would leave each player to pick. A picture under any other name
stays: Harmonist didn't write it, and `artist.*` is read before it. What is
written is what the page showed. A picture that has changed since, in the folder
or at its service, is shown again instead, because the choice was between other
images. An NFO whose `<thumb>` names a local file has already made the choice,
so none is offered.

**The row is the review.** The only decision is which artist, and the row that
offers one already says who it is, with MusicBrainz a link away, so its
**Identify** writes. A dialog repeating the row was built and removed: it added a
click and no fact. A release's confirmation has tracks to assign and an artist's
has nothing, while History lists each field once it's written, with an Undo for
the wrong click. With no review behind it, the write uses what MusicBrainz says
at that moment.

**A created NFO holds what identifying an empty one would write** (#1181), so
how a file came to be there makes no difference to what's in it. Harmonist
creates one only when asked, one artist at a time, and only in a folder that is
already the artist's (see
[the model](model.md#artist-identity-belongs-to-the-credits)): making folders would
be deciding the library's layout. The file's name is claimed empty before its
content is written, so a file that appeared meanwhile is never replaced, and
being cut off between the two leaves an empty NFO, already a file waiting to be
identified.

Where one holds no more than a name and an ID, the background pass fills it in
without asking again, as long as nothing has touched it
([staying current](staying-current.md#filling-in-a-new-artist-nfo)).

**Several at once go through the Inbox** (#1186), and only where Settings asks
for it: an artist with a folder of their own is otherwise no reason for
Harmonist to raise anything. Ticking cards is still asking for each one, so the
rule above holds. What the Inbox writes is the name and ID alone, with no
MusicBrainz request, and the background pass fills each in after. Asking about
each while writing would hold the whole selection to MusicBrainz's rate, and
writing nothing more than a name and an ID means there is nothing on a card to
review. Each card carries the folder it showed, and a file goes there or
nowhere. They come a page at a time, as tag updates do
([staying current](staying-current.md#applying-a-selection)): a library can
have hundreds. Leaving an artist without one is the way out short of creating
one, set and taken back on the artist's page
([storage](storage.md#activitydb)). It never lapses, since how long the user
meant isn't something Harmonist could know.

**What MusicBrainz says later is an update** (#1034, #1054), worked out as an
album's is ([staying current](staying-current.md#what-decides-update-available)):
a dry run of writing the stored answer's mapped fields into the file, with the
biography its last lookup kept where one would be written (above), through
the writer's own comparison, so the page and the write can't disagree. It
compares the file with MusicBrainz, never one answer with another, and is
judged from the stored answer, which the page reads again behind itself once
it's past the TTL, as an album page reads its release
([external services](external-services.md#the-cache)). Each change is
ranked on the albums' scale, so a level means the same for both, though what to
do at each is chosen apart
([staying current](staying-current.md#applying-artists-updates-without-asking)):
the name and the type are Identity, the type because it is what the artist is,
as a release type is, and because it decides which dates apply. A name or sort
name spelled differently is Cosmetic, and the rest is Enrichment. There's no
Settings level, since no spelling setting reaches an NFO, and no Structure, since
an artist has no tracklist. **Apply** writes what was shown or nothing, as any
reviewed write does: the update is judged again when it's pressed, and if the
file or the answer has moved since the page was drawn, the page is drawn again
instead. The background update check finds one nobody went looking for, as it
does an album's, and a new one is recorded in Activity by the albums' rules
(#1072, [staying current](staying-current.md#the-background-update-check)).

**A merge is written with the rest, never reviewed**, as a release's is (see
[external services](external-services.md#merges-and-deletions)): it has already
happened on MusicBrainz, and nothing is left for the user to decide. So the ID
moving gives an update no level of its own; the fields that change with it keep
theirs. Where those are for the user to agree to, the ID is written alone, and
they wait under the artist it became.

**Dates follow the type, as Kodi's own MusicBrainz scraper places them.** A
person's or character's life span goes in `born` and `died`, a group's,
orchestra's or choir's in `formed` and `disbanded`. Any other type, or none, gets
no dates, and so does the pair a type doesn't use: those elements aren't
MusicBrainz's to decide, so they're left as they are rather than removed.

**One spelling of each element.** Consumers disagree on case, and none reads
both spellings, so Harmonist reads and writes only `musicbrainzartistid` (see
[the model](model.md#artist-identity-belongs-to-the-credits)) and `sortname`,
the spelling Kodi and Jellyfin both read. Another spelling is just an element
Harmonist doesn't map.

**The file is edited, not re-serialised.** A parsed tree would keep the same
content but respell all of it: quote marks, empty elements, character
references, indentation. Every write would then rewrite the whole file, and an
undo couldn't leave it as it found it. So a write replaces, removes or inserts
the text of the elements it changes and leaves every other byte where it was.
A new element goes where Kodi would write it, `biography` between `formed` and
`died`.

**The promise is checked, not assumed.** History records fields, not files (see
[history](history.md#what-an-artist-nfo-write-records)), so there is no copy to
fall back on if the writer gets one wrong. Before writing, the new text is
parsed and compared with the old outside the elements the write changes, a
biography it leaves alone included; afterwards the file is read back. A
difference in either refuses the write, and puts the original back if it was
already on disk.

**What would be a guess isn't written.** A file with a mapped element twice, or
with other elements inside one, has no single value to replace. Keeping one, or
flattening it, would be choosing for the user, so the file is refused and the
review says why.

Only a file that exists is filled in, and Harmonist creates one only when asked
(above): an empty `artist.nfo`, **Create NFO** or a ticked Inbox card is how a
user asks for an artist to be filled in, so nobody gets an NFO for every artist
in their library.
