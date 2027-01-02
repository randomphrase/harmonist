# How Harmonist works

The few ideas behind everything Harmonist does. When it does something
surprising, the reason is almost certainly on this page. Fixes for specific
problems are in [troubleshooting](troubleshooting.md).

## MusicBrainz is the source of truth

[MusicBrainz](https://musicbrainz.org) is a free, community-edited database of
music releases. Harmonist tags your files with exactly what MusicBrainz says,
and keeps no exceptions of its own.

A few MusicBrainz terms come up everywhere:

- A **release** is one specific edition of an album: the 2003 UK CD, the
  Bandcamp download, the 20th-anniversary remaster. Each has its own tracklist,
  date, label and barcode.
- A **release group** gathers all the releases of the same album.
- An **MBID** (MusicBrainz ID) is the unique ID of a release. An album is
  *matched* once Harmonist knows its release's MBID.

Two things follow from MusicBrainz being the source of truth:

- **When MusicBrainz is wrong, the correction belongs on MusicBrainz.**
  Harmonist has no per-album override. Once a release is edited there, the
  correction reaches your files (and everyone else's) on the next check.
- **When a release isn't on MusicBrainz, it can be added.** Harmonist links to
  [Harmony](https://harmony.pulsewidth.org.uk), which imports a release from a
  store page (Bandcamp, Qobuz, Deezer and others) in a few clicks. A search in
  Harmonist then finds it.

Harmonist's tags are [Picard](https://picard.musicbrainz.org)-compatible, so the
two can be used on the same library.

## What Harmonist changes, and what it never touches

Harmonist writes:

- **Tags** in your audio files: FLAC, MP3, AAC/ALAC (`.m4a`), Ogg Vorbis and
  Opus.
- **Artwork** embedded in those files and, if that setting is on, a `cover.jpg`
  beside them.
- **Lyrics** embedded in those files, when you [apply them](#lyrics).
- **Artist details** in an `artist.nfo`, with a picture beside it, for
  [identified artists](#artists-and-local-metadata).
- A small **`.harmonist.json`** file in each album folder (the *sidecar*),
  recording which release the album is matched to and which purchase it came
  from.

Harmonist never:

- changes your folder layout automatically. You can confirm a change to an
  [artist folder's spelling](#artist-folder-names-in-navidrome) or move albums
  to the [artist artwork](#artist-artwork-in-navidrome). [Re-download](#bandcamp-sync)
  zips the old copy before replacing it.
- converts between formats;
- writes or clears genres, or overwrites comments;
- rewrites tags you haven't reviewed, unless you
  [turn that on](#keeping-tags-up-to-date). The only tagging it does unasked is
  of a new download whose release it found exactly.

Every change is recorded and can be undone. See [Undo and history](#undo-and-history).

### Lyrics

Lyrics can be embedded in a track or kept in a file beside it, such as
`01 Intro.lrc` or `01 Intro.elrc` beside `01 Intro.flac`. Both can contain
timestamps. Opening an album checks both sources locally.
An empty result means no readable words were found on disk. A recording can
still have vocals. An instrumental label from LRCLIB describes only that
particular search result.

**No lyrics** means the recording has no linguistic content. That can
include wordless singing. A single work explicitly marked
[No lyrics on MusicBrainz](https://musicbrainz.org/doc/Style/Work)
provides a link to the work. Harmonist suggests **No lyrics** only when
the track has no local lyrics or language tag.

When every track has a work marked **No lyrics** and there are no local
lyrics or conflicting language tags, Harmonist summarises the whole album
without offering a search. The individual work links remain available.
An unknown work or an unreadable file leaves the question open.

On editable tracks with zero or one embedded copy, **No lyrics** is also
a manual choice, even when the file contains words or a placeholder such
as “Instrumental”. Applying it removes the embedded lyrics and sets the
track language to `zxx`. Undo restores the previous lyrics and language.
Neighbouring files stay intact.
A track marked `zxx` stays out of automatic suggestions and **Likely missing
lyrics**. Choosing words manually clears that marker and leaves other
languages alone.

The Library counts an album if any track qualifies. **Has lyrics** includes
local text in any timing format and skips labels such as “Instrumental”.
**Likely missing lyrics** looks for an empty track where the cached
MusicBrainz work has a language indicating words or credits a lyricist or
librettist. Instrumental performances, works marked “No lyrics” and
inconclusive matches stay out of that list.

**Can upgrade lyrics** finds plain or line-synced text on eligible tracks
with at most one embedded copy. The album editor can also check tracks
with several copies. Only a search can tell whether a word-synced
version is available. **Duplicate lyrics** finds albums with a suggested removal.
All four filters work offline.

Background checks for LRCLIB are off by default. When enabled, Harmonist
sends eligible track titles and artists to LRCLIB in the background.
Every five minutes, when idle, it checks up to 20 files. It revisits
unchanged files after 30 days, including those with no match.

A **Timing** suggestion adds line or word cues to plain text, or word
cues to line-synced lyrics. The complete words must match exactly after
ignoring cues and whitespace differences. On a track with translations,
each suggestion identifies the one copy it matches. Identical copies,
tracks marked **No lyrics** and tracks with neighbouring lyrics files
stay out of these suggestions.

Timing upgrades always need approval. They appear in the Inbox and
Activity Log by default. They can be reviewed on the album or applied
across selected albums. In the album editor, **Don’t suggest this version**
declines an individual transcription.
A changed file or a revised transcription can require a fresh review.
History and Undo cover each album separately.

Opening the album stays local. **Find lyrics** sends the title and track
artist of every eligible song on the album to
[LRCLIB](design/external-services.md#lrclib), including songs that already
have timed lyrics. Both tags and a unique MusicBrainz release track ID on
the matched release are required. Other tracks stay visible for comparison.

After a search, **Next** can fill a gap or suggest timed lyrics in place
of plain text, or word timing in place of line timing. The title and
artist must match and the running times must be within two seconds.
The first eligible version in picker order goes into **Next**. Tracks
with a neighbouring lyrics file are left for manual selection.

The picker and **Next** load previews automatically, one at a time. If a
proposed upgrade from line to word timing turns out to lack word cues,
Harmonist tries the next eligible version. Recordings of similar length
can have different intros that put every line out of time.

One lyric can contain several languages. For example, a song with French
verses and an English chorus can have both languages on the same copy.
**Next** keeps the existing lyric’s known languages, since a translation
can differ from the original. Otherwise a single matching MusicBrainz
work can supply a clear list of languages. Missing or conflicting evidence
leaves the choice **Undetermined**. Languages can be added by name or
code and removed individually before applying.

**Artificial (Other)** (`art`) covers invented languages without their
own code. It can appear alongside English or another language.
**Multiple languages** (`mul`) stands alone when the languages are
unknown. A list of known languages takes its place.

An MP3 lyric holds one language code. For several languages Harmonist
writes `mul` and keeps the list in `.harmonist.json` alongside the LRCLIB
source. Other formats keep even a single lyric language in the sidecar.
The list applies only while the embedded words and timing still match.

When a track has several embedded copies, each has its own **Next**.
The copies share one set of search results. Harmonist suggests better
timing only when the full text matches exactly one copy, ignoring
timestamps and whitespace differences. The other copies stay as they
are. Changed words and ambiguous matches remain available through
**Use**. For example, one Apply can upgrade the English original to word
timing, keep a French translation and remove a duplicate. At least one
copy must remain. Two MP3 lyrics need distinct combinations of language
and description.

On MP3s Harmonist suggests removing an `XXX` copy
when exactly one copy tagged with a specific language has the same words,
timestamps and description. The copies can use different text encodings.
For example, if both `fra` and `eng` match the same `XXX` copy, all three
stay for review. A translation with different words leaves the match
unambiguous.

The **Cleanup** badge identifies these suggestions from the local scan.
The affected tracks can be reviewed on one album or across several albums
in the Inbox without contacting LRCLIB.
By default **Inbox** and **Log** are on and **Apply** is off. Log adds
new findings after the first scan to Activity Log, even when Inbox is
off. The Library filter always shows pending suggestions.

Enabling **Apply** in [Settings](configuration.md#gardener) starts cleanup
on albums already waiting. Later scans can find more duplicates for the
next automatic pass, which runs every ten minutes. Both manual and
automatic cleanup recheck the copies before writing. If automatic cleanup
fails, the suggestion waits in the Inbox with the reason. Each write is
logged and each album has its own **Undo** in History.

**Keep both** leaves the files alone and remembers the decision in
`.harmonist.json` for each affected track. A change to the copies, even
just their timing, makes them eligible for review again. **Suggest cleanup
again** on the album reopens the decision for one track. With automatic
cleanup on, Undo also marks restored duplicates **Keep both** so they
survive the next pass.

**Apply lyrics** writes every change in **Next**, including suggested removals.
An empty **Next** leaves that copy alone. Before making any changes,
Harmonist checks each selected or newly declined version with LRCLIB.
An unavailable version or a change since preview stops the batch.
Native ID3 synchronised lyrics and neighbouring lyrics files stay read-only.

When Harmonist embeds lyrics, it saves the LRCLIB record ID and a
fingerprint of the lyrics in the album’s `.harmonist.json` under the
release track ID. Each replaced copy has its own source link, even if two
copies have identical words. The links follow the album when copied with
its sidecar. Changing the words or timing hides the affected link. Renaming
the file or editing unrelated tags leaves the links intact.

The same action saves **Don’t suggest** preferences in the sidecar.
**Cancel** discards both the selections and any unsaved preference changes.
A declined version stays available to preview and choose manually. On a
later search, Harmonist compares its record ID and fingerprint. Corrected
words or timing make it eligible again, even when LRCLIB reuses the same ID.

Harmonist embeds word-synced lyrics as enhanced LRC, with timestamps
beside the words. When word timings are missing or unusable, it falls back
to line-synced LRC or plain text. The loaded preview shows which timing
will be written.
Harmonist leaves neighbouring files alone. Ordinary tagging never changes
lyrics. In the background, only automatic cleanup does, once it is turned on.

## Albums, folders and releases

Harmonist treats **each folder of audio files as belonging to one album**. A
folder holding several albums is marked *Inconsistent*, and stays that way until
it's split into separate folders.

The reverse is fine: **one album can span several folders**, such as per-disc
subfolders. If the folders are tagged to the same release and hold different
tracks of it, Harmonist treats them as one album. It doesn't move anything.

## Artists and local metadata

Artists come from the Library's embedded **album-artist credits**, including
separate collaborators. MusicBrainz artist IDs keep different people with the
same name apart and let one collaborative album appear under each artist. A name
without a usable ID does not create an artist page. MusicBrainz's
special-purpose artists, including Various Artists, do not have artist pages;
other collaborators remain listed under their own IDs.

When only some tracks lack artist IDs, consistent artist credits on the other
tracks can identify the album's artist if all tracks name the same release.
The artist remains a single entry. Artists reflect the tags as they are: an
album whose artist IDs are missing or out of date with MusicBrainz is brought
up to date by that album's own tag update, and browsing does not write them.

Existing Kodi/Jellyfin `artist.nfo` files can supply a biography, dates, sort
name and other artist information. Navidrome reads them only through its
[artist-NFO plugin](https://github.com/metalheim/navidrome-plugin-artist-nfo-metadata).
An NFO belongs to the artist whose ID it carries in `<musicbrainzartistid>`,
the spelling Jellyfin, Lidarr and Navidrome's artist-NFO plugin use. Kodi and
MediaElch write `<musicBrainzArtistID>` instead, which Harmonist doesn't read.
One whose artist no album credits is still listed, with no albums.
An artist with an NFO is named by its `<name>` on the Artists page and the
artist's own page; one without is named by the album credits. Each album keeps
its own credit's spelling, and its link to the artist names them in full on
hover. Where two artists share a name, each shows its disambiguation: the
NFO's `<disambiguation>`, or without an NFO MusicBrainz's.
An NFO without an artist ID, including an empty file, describes no artist yet:
it is listed on its own, under its `<name>` or else its folder's name, and
marked **Not identified**, even when its folder holds that artist's albums.
NFOs can live anywhere inside the music library, including directories without
audio. Two NFOs naming the same artist ID are shown as a conflict on that
artist's page, with both paths. Unreadable NFOs are recorded in the log rather
than treated as absent.

An NFO is filled in from MusicBrainz on its artist page, and a Not identified
NFO also waits in the Inbox with the same choices. **From contained albums**
lists the artists credited by the Library albums beneath its folder, most
credited first, and is the first choice whenever there are any. Each is named
as MusicBrainz names it, with its disambiguation, from a release Harmonist has
already stored for one of those albums, or by the album's tags when none is
stored. The one credited on every album there is the suggestion, but nothing is
identified until **Identify** is pressed. Otherwise an NFO finds its artist by
name, or by MBID from the artist's MusicBrainz address, as an album finds its
release. Each artist found is listed with a link to
MusicBrainz for everything not shown. **Identify** writes the artist ID, name, sort
name, type, gender, disambiguation and dates (`born` and `died` for a person,
`formed` and `disbanded` for a group). A field MusicBrainz has no value for is
removed. Where the file has no biography, Identify also fills one in from
Wikipedia: the introduction of the article that the artist's Wikidata item,
linked from MusicBrainz, leads to, in the first of the
[biography languages](configuration.md#artists) that has one. It's written as
HTML, the form Navidrome and Jellyfin show a biography in, so its paragraphs
survive there; Kodi shows the markup as text. A biography the file already has is left as it is, and nothing else
in the file is touched. The artist page credits Wikipedia beside the biography
while it is still the text that was written. Where the file has none, its
Biography row says why, as of when MusicBrainz was last read: the
**MB checked** time at the top of Artist info.

Where the NFO's folder has no picture of the artist, Identify also puts one
beside it, as `artist.jpg` (or `artist.png`), the name Navidrome and Plex read.
It is the first of the artist's thumbnails on [fanart.tv](https://fanart.tv),
found by the artist's MusicBrainz ID, or failing that the image Wikidata gives
the artist's item, from Wikimedia Commons. A folder already holding an
`artist`, `folder`, `cover`, `poster` or `thumb` image, or an NFO whose
`<thumb>` names a local file, keeps what it has. The artist page credits the
picture's source under it while it is still the file that was written, and an
identified artist without one says why on its Image row. Kodi reads `folder.jpg` and
Jellyfin `folder.jpg` or `poster.jpg` instead, so their users can copy the file
to one of those names. A [personal fanart.tv key](configuration.md#artists)
gets newer pictures.

Navidrome's artist NFO plugins read an image's address from the NFO rather than
the file beside it. So an image from fanart.tv has its address written to the
NFO's `<thumb>` too, unless one is there already. An image from Wikimedia
Commons has none written, since the file at that address can be replaced by
another. Where an image from fanart.tv is beside the NFO but its address isn't in
it, applying the same image again in the **Image** section adds the address.

Both services often have several images of an artist, and the first isn't always
the one you'd pick. The **Image** section of an identified artist's page offers
all of them, and works as the album page's Artwork section does. The one you
apply takes the place of any `artist.*` in the folder, while an image under
another name, such as `folder.jpg`, is left there. Its address takes the place of
the one in the NFO, which is taken out if the new image is from Commons. A better
image belongs on [fanart.tv](https://fanart.tv), where every player that uses it
can find it.

**Create NFO** writes a new `artist.nfo` holding what Identify would. It
goes in the folder with the artist's name, however it's capitalised, above
an album that credits them. An album's own folder doesn't count, so a
self-titled album needs an artist folder around it. Creating an NFO leaves
folder names alone. With no suitable folder the button is disabled and
its tooltip says why. The **Can create NFO** filter lists artists with a
suitable folder. An empty `artist.nfo` placed by hand in any other folder
can be identified instead, as above. Undoing a creation removes the file,
unless something has changed it since.

[**When an artist has no NFO**](configuration.md#artists), under **Update
Routing** in Settings, decides what else happens to those same artists.
**Inbox** lists them there, a page at a time, to tick and create together.
**Apply** creates them without asking. **Queued for creation** means the
artist is eligible for the next automatic pass, usually within ten minutes.
In both cases the NFO starts with just the name and MusicBrainz ID.
Harmonist fills it in from MusicBrainz shortly after, even when background
checks are off. During a batch the status bar counts each NFO, and an
open page catches up every half minute and at the end. Artist images
follow more slowly, two artists every ten minutes, because fanart.tv's
terms exclude bulk downloads. Most arrive within a day, and the Artists
page shows **Image queued** until then. With the background
check on, an artist neither source has an image for is looked up again each
week, and so are NFOs that Harmonist didn't create. An image that was undone or
deleted isn't fetched again except by the ↻.

A card whose folder has moved since it was drawn creates nothing, and Activity
says why. An artist's page has a box to keep them out of the list, **Don't offer
in the Inbox**, which is **Don't create automatically** where **Apply** would
create theirs. Either stops both until it is unticked; creating their NFO ends
it too. An NFO that Harmonist created and that was then undone or
deleted isn't created again without asking: its artist waits in the Inbox.

The ↻ beside **MB checked** reads the artist from MusicBrainz again and fills in
a biography or picture that is missing, so one linked on MusicBrainz since
arrives without identifying the artist again. A page whose artist was last read
longer ago than the [MusicBrainz cache time](configuration.md#musicbrainz) reads
it again by itself once it's open, as an album page does, filling nothing in.
Anything else MusicBrainz now says
that the file doesn't is shown on the page as an update: each field that would
change, ranked on the same scale as an album's
([keeping tags up to date](#keeping-tags-up-to-date)), with **Apply updates**
to write it. A name or type changing is **Identity**, the same name spelled
differently **Cosmetic**, and the rest **Enrichment**. An artist MusicBrainz has
merged into another is written as the artist it became, as a merged release
is. A biography is part of the update too, at **Enrichment**: one Wikipedia has
for a file without one, or the article for a new Wikidata item where
MusicBrainz has since linked the artist to another, in place of the biography
Harmonist wrote from the old one. Only Harmonist's own biography, as it wrote
it, is ever replaced. The Artists page's **Updates** filter lists the artists with one, as of
when each was last read. With MusicBrainz background updates on,
identified artists are checked along with the albums, reading
MusicBrainz, and Wikipedia where a biography is wanted.

[**When an artist update is found**](configuration.md#gardener), under
**Update Routing** in Settings, decides what happens to each level, as **When
a tag update is found** does for albums. Until it is saved, the Inbox and
Activity Log follow the choices made for tags, and nothing is applied. In the
Inbox, updates wait under **Artist updates**, a card for each NFO, and cards can
be ticked and applied together, as an album's tag updates can. Each card's
update is written as it was shown, or not at all.

An artist MusicBrainz has merged into another has their ID updated whatever is
ticked, since the merge has already happened. Some updates wait in the Inbox
whatever is applied, each saying why: a biography that would replace the one
Harmonist wrote, a merge into an artist who already has an NFO, and an update
that couldn't be written. **Ignore until MusicBrainz changes** under an artist
page's update takes it out of the Inbox and the **Updates** filter, and keeps it
from being applied, until MusicBrainz next changes the artist. Undoing an update
ticks it too.

An identified NFO has the same finder
behind the edit button beside its MusicBrainz artist, with its own ID already
filled in: for an artist that turns out to be the wrong one, or to fill in what
the file lacks. Where an artist has two NFOs, each is identified on its own.
Harmonist only fills in files that exist: an empty `artist.nfo` is how to ask
for an artist to be filled in. Each write is listed in the artist's
**History**, field by field, with **Undo NFO changes**, which also removes a
picture the write added while it is still that file. An image you replaced has
its own **Undo image change**, which puts the old one and its address back.

An incomplete NFO scan keeps readable profiles, biographies and local pictures
available, with the affected paths and a warning that other matching files may
be unreadable. Missing-metadata filters are unavailable until coverage
recovers. Known duplicate paths remain visible as observed conflicts; the
conflict filter's total is unavailable, and neither file supplies the profile.
Positive filter counts are lower bounds while coverage is incomplete. An image
read error preserves the NFO's text and artist ID, without calling its picture
missing. Generic folder pictures require a complete walk to verify their context.
Repeated scans keep errors visible; logs and Activity report new or changed
conditions, and a recurrence after recovery, rather than repeating the same
failure on every scan.

Artist pictures prefer the NFO's local `<thumb>` reference. Relative paths
start at the NFO's directory; absolute paths must stay inside `music_dir`.
If that reference is absent or its file is missing, `artist.*` images beside
the NFO take precedence over `thumb.*` and then `folder.*`. Supported formats
are JPEG, PNG and WebP.

Generic `thumb.*` and `folder.*` pictures are used only in a verified artist
directory: its descendant albums must credit that artist, and the directory
must not be an album or disc container. An ambiguous folder supplies no generic
picture, since it might be an album cover. An explicit `<thumb>` can still
name a folder cover; that is the owner's choice.

Artist browsing reads local tags, NFOs and local raster artwork. It makes no
MusicBrainz or image-provider requests, doesn't create NFOs and never changes
tags based on them; only finding or identifying an artist asks MusicBrainz, and only **Identify** writes. Opening an artist's **Image** section asks fanart.tv and Wikimedia Commons for the images they have. Remote image URLs in an NFO are not downloaded. With local
NFOs and image files, the artist pages remain available offline. The MusicBrainz
link opens the artist's page separately. An NFO's `<album>` entries stay in the
file and aren't shown: an artist's albums are the Library's. The file watcher
updates the inventory after local changes settle;
the hourly rescan covers missed notifications, including on network mounts.
Open artist pages and the artist list follow those updates automatically.

### Artist folder names in Navidrome

Navidrome can find artist artwork and still miss the biography.
The [artist NFO plugin](https://github.com/metalheim/navidrome-plugin-artist-nfo-metadata)
looks for `Angélique Kidjo/artist.nfo` directly under its configured library
root or subpath when the album artist tags say *Angélique Kidjo*. Capitalisation
can differ. Accents and punctuation count, even when two spellings look
identical. The `ö` in *Björk* can be a single character or an `o` followed by
a combining mark.

**Folder name mismatch** means one folder differs in this way and every
album beneath it credits the artist. The warning applies with or without
an NFO. Dismissing it remembers that folder and credit independently of
artwork warnings and the choice to leave an artist without an NFO.

A confirmed rename changes just that folder's name. Its contents stay
together and the usual NFO rules apply on the next pass. Links and playlists
outside Harmonist may still use the old path. A later Bandcamp purchase
with different punctuation may start a second folder. Navidrome needs
[separate scans for a move and a tag change](https://www.navidrome.org/docs/usage/configuration/persistent-ids/)
to keep its links to the music.

### Artist artwork in Navidrome

Harmonist can show artist artwork beside an identified NFO anywhere in the
library. **Missing artwork** lists artists with no local artist artwork.
The Navidrome warning only appears when there’s a file to find.
Navidrome can find artist artwork without an NFO. Its local search starts from
the albums, so the folder name can differ from the artist’s name and
`artist.png` works as well as `artist.jpg`.

**Inaccessible artwork** means Navidrome’s search would miss a file
Harmonist can show.
**Ambiguous artwork** means the artist or file is unclear, for example
when two NFOs give the same artist ID or a different file comes first
in the search.

Only albums with a single album artist count. Guest tracks make no
difference, but a joint album contributes no folder to either artist.
Each album contributes one folder, the nearest common parent of its tracks.
Navidrome starts in the closest folder those albums share, or one level
above a single distinct album folder.

For example, two albums under `Boards of Canada/` and two under
`Warp Records/` put the start of the search at the library root, above
`Boards of Canada/artist.jpg`. **Disrupts artist artwork** picks out both
albums under `Warp Records/`. Filing just one under `Boards of Canada/`
still leaves the search at the library root. Once both are there,
Navidrome can find the artist artwork. Searches and filters leave the calculation
unchanged.

On an artist or album page, **Move album** moves the whole folder immediately,
including booklets and album artwork. If several albums need to move, the button shows how many and
moves them together. Each folder keeps its name.
Harmonist needs one clear destination and one whole folder per release.
It leaves split albums, duplicate copies and shared folders in place, and
never merges folders or replaces existing files.

Harmonist’s album links and history follow the release. Playlists and links
in other applications may still use the old paths. Navidrome needs to scan
the move before a tag change. Undo in the artist’s or album’s History can put the
folders back while the same albums occupy them and the original paths are free.

**Don’t warn me about this** removes the warning from the Navidrome
filters and hides the badges on the artist and album tiles. On the
album page the badge turns grey, just as it does for an incomplete album.
The artist and all affected albums share the choice. Any of their pages
can restore the warning. A change to the artist artwork, album layout or search
priority can bring it back automatically.

Harmonist assumes one library and [Navidrome’s default search order](configuration.md#navidrome).
Navidrome first checks the shared folder and up to two folders above it
within the library (`artist.*`), then the individual track folders
(`album/artist.*`), then external sources (`external`).
If the search includes a separate image folder (`image-folder`), a file
named for the MusicBrainz artist ID takes precedence there over one named
for the artist in the tags. A link to the same file counts as a match.

Harmonist checks only files in the local scan. Navidrome may show
uploaded, cached or external artwork instead.

## The Inbox

Harmonist works out each album's state from its files and sidecar every time it
looks. Albums that need a decision from you are in the **Inbox**, grouped by
what they need, and each group says what will clear it.

![The Inbox, "5 need attention", in three groups. "New · 1": "These albums need
a MusicBrainz release — search by name to locate it, or paste an MBID", above an
album card with search fields. "Needs MBID · 3": "No confirmed MusicBrainz
release yet. Where a suggestion was found, review the side-by-side and confirm;
otherwise search by name, barcode or store URL, paste an MBID, or seed a missing
release via Harmony and search again", above three cards that each offer "Find
release:" By name, By barcode and By MBID, one also by Store URL with the
release it found listed below. "Needs Linking · 1": "Sync Bandcamp to link
these albums. While any remain, that sync links your existing albums and
downloads nothing new; new purchases download on the next run", above a card
with MusicBrainz and Bandcamp badges and a × button.](images/inbox.png)

| Inbox group | What it means | What clears it |
|---|---|---|
| **New** | Harmonist has found the folder but doesn't know which release it is. | A search of MusicBrainz, or a pasted MBID. |
| **Needs MBID** | No confirmed release yet. There may be a *suggested match* waiting for review. | Confirming the suggestion, or finding the release by search. A release missing from MusicBrainz can be added with Harmony. |
| **Needs Linking** | Matched, but not yet linked to the Bandcamp purchase it came from. | A Bandcamp sync. For an album bought elsewhere, the **×** beside the Bandcamp badge. |
| **Inconsistent** | Files in one folder disagree about which album they belong to. | Splitting the folder (Picard can help). |
| **Tagging** | Harmonist is writing tags right now. | Nothing; it clears by itself. |
| **Navidrome folder fixes** | An [artist folder rename](#artist-folder-names-in-navidrome) would help Navidrome find an NFO, or [moving albums](#artist-artwork-in-navidrome) would help it find artist artwork. | Approving the change or dismissing that warning. |

The two kinds of folder fix are [opt-in](configuration.md#gardener) and
independent. **Apply** changes only the selected folders, even when
automatic updates are on. Each album has its own row and Undo. Moving
one of several albums leaves the others in the Inbox. Navidrome may miss
the artist artwork until the last one moves. If a selected artist folder rename
changes an album’s path, the move waits for review with the new path.
Dismissals on the artist or album page clear the corresponding Inbox
rows. When there’s no safe change to offer, the warning stays on the
detail page.

Harmonist only tags an album on its own when the match is exact. Anything less
certain, such as a release whose track lengths don't quite line up, becomes a
suggestion to confirm.

## The Library

Albums with nothing to decide are in the **Library**. Its filters narrow the
collection by origin or audio format, or find albums that could be better.
Filters combine: an album must match every selected filter, as well as any
artist or album search. Origin, codec, artwork observations, tag updates,
artwork updates, lyrics and AcoustID results each have one choice at a time, so
changing origin keeps the other restrictions. Counts describe albums, not
individual images or tag fields.

![The Library: a search box, then filter chips with counts (All 9, Incomplete
1, Partially tagged 0, No artwork 0, Mixed formats 0, Update available 1,
Possible mismatch 0, MB contributions 0), then a row of album tiles. The tile
for Fever Dog carries an "Update" badge and a "3 of 4" badge; two others are
marked "New".](images/library.png)

| Filter | Shows albums that… |
|---|---|
| **Origin** | came from Bandcamp, Qobuz, Amazon, Beatport or CD, or have an Unknown origin, using the same detection or explicit choice as the album page. |
| **New** | were added to Harmonist within the last seven days, regardless of source, matching the New badge. |
| **Structural gaps** | have files that don't line up with the release's tracklist. Gaps can be narrowed to **Incomplete** (missing tracks or discs, based on the totals in their tags; albums accepted with **Don't warn me about this** are left out), **Tracks unassigned** (a file not assigned to a track) or **Partially tagged** (a file without the release's MusicBrainz ID). |
| **Artwork** | have no local album artwork, tracks without embedded artwork, different images across tracks, or an image [over the size limit](#artwork). These are observations; different track images may be intentional. **Disrupts artist artwork** finds albums whose location [keeps Navidrome from finding artist artwork](#artist-artwork-in-navidrome). |
| **Audio** | contain a file of the selected codec. **Mixed formats only** finds albums with more than one codec, such as one MP3 among FLACs. **Decoding errors only** finds albums with [saved audio gaps](#audio-integrity), including muted warnings. These filters combine at album level, so the gap can be on a different track. |
| **Tag updates** | have tag changes waiting for review, including missing metadata and differences from MusicBrainz or the current tagging settings. Updates can be narrowed to **Structure**, **Identity**, **Enrichment**, **Cosmetic** or **Settings**; [keeping tags up to date](#keeping-tags-up-to-date) explains each. |
| **Artwork updates** | have an **Addition** or **Replacement** waiting for review. An addition fills empty places; a replacement overwrites at least one existing image and may also fill gaps. |
| **Lyrics** | have a track with lyrics, one that's likely missing them, or one with a possible upgrade or duplicate removal. See [lyrics](#lyrics). |
| **AcoustID** | have a particular [audio check result](#checking-audio-with-acoustid) or files still to check. Available when AcoustID is configured. |
| **Possible release mismatch** | may be matched to the wrong release. See [when the match might be wrong](#when-the-match-might-be-wrong). |
| **MB contributions** | have a release that's missing something you could add. See [giving back to MusicBrainz](#giving-back-to-musicbrainz). |

After a restart, the Library can show M4A and FLAC albums while Harmonist
checks their embedded covers in the background. The status bar tracks each
album. An open Library shows new tag and artwork findings in batches during
long checks and shows any remaining changes when each check finishes.

Each album has its own page with everything Harmonist knows about it: your tags
beside MusicBrainz's, the tracklist, the artwork, and its history.

Files that belong to the release but aren't paired with a MusicBrainz track are
marked **Tracks unassigned**, separately from partial tagging. The tracklist
shows the gaps; [track assignments](troubleshooting.md#files-are-paired-with-the-wrong-tracks)
can be reviewed. Missing or inconsistent tag values appear in the comparison
with MusicBrainz. Files that disagree about which album they belong to go to
**Inconsistent** in the [Inbox](#the-inbox).

## Bandcamp sync

**Sync Bandcamp** reads your Bandcamp collection, downloads new purchases, and
tags them. It needs your Bandcamp login cookies (see
[getting started](getting-started.md#setting-up-bandcamp-sync)).

A sync runs in one of two modes:

- **Link-only**, automatically, while any album is in **Needs Linking**. It
  connects purchases to albums you already have and **downloads nothing**. This
  is what stops a first sync re-downloading a library you already own.
- **Full**, once everything is linked. New purchases download as normal, up to
  the **Max downloads per sync** limit in Settings. The rest wait for the next
  sync.

A purchase Harmonist can't confidently tie to an album on disk is never
downloaded on a guess. It appears in the Inbox as a **potential download**, with
three choices: download it, link it to an album already on disk, or don't
download it. Purchases set aside are listed under **Won't download** in
Settings, where they can be restored.

**Re-download** on an album's page fetches it from Bandcamp again, for a better
format or tracks the artist added later. The current copy is zipped into the top
of the music folder first, and the new copy keeps the same match.

## Keeping tags up to date

MusicBrainz keeps improving: a date gets corrected, ISRCs get filled in, a
duplicate release gets merged into another. When an album's tags fall behind, it
appears in the Library's **Tag updates** filter, and its page shows exactly
what would change. Nothing is written until **Apply updates** is pressed, and
then it writes what the page showed: if MusicBrainz has changed in between,
nothing is written and the page shows the new update instead.

Harmonist checks an album whenever its page is opened. Turning on **Background
updates** for **MusicBrainz** under **Settings → Services** extends that to
the whole library, identified [artist NFOs](#artists-and-local-metadata)
included: a few every ten minutes, so each comes round about weekly. Checking only finds updates; what happens to them is set
separately, below. It's off by default to go easy on MusicBrainz, a
volunteer-run service.

Each update is labelled by how far it reaches:

- **Settings**: tags that don't yet follow a tagging setting, such as an album
  title without the disambiguation the setting adds, or an artist written as
  credited on the release where the setting writes the artist's own name. These
  come from Harmonist's settings, not MusicBrainz, so they can't be ignored;
  changing the setting back withdraws them.
- **Cosmetic**: a title that differs only in capitalisation or spacing.
- **Enrichment**: details added or corrected, such as a catalogue number, a
  more precise date, a track's composer, writer or work, or a collaboration's
  artists stored as one value (`Artist A/Artist B`) written out as separate
  artists.
- **Identity**: the album now points at a different release, for instance
  after a merge on MusicBrainz.
- **Structure**: tracks added, removed or renumbered. If Harmonist can't be sure
  which file is now which track, it asks for the pairing to be checked.

An album's update takes the label of its furthest-reaching change, in the order
above. **When a tag update is found** in Settings decides what happens to each
level, beside the number of albums currently waiting at each. Each level is
ticked in at most one of **Apply** and **Inbox**:

- **Apply**: ticks run up from Settings, never as far as
  Structure. Nothing is applied by default. Saving applies the updates already
  waiting at once, and later ones are applied within about ten minutes of being
  found. Each is recorded in the album's History, where **Undo tag changes**
  reverses it; only tags are written, never artwork.
- **Inbox**: ticks run down from Structure. By default that is
  Structure alone, since a changed tracklist can call the match itself into
  question. Updates other than Structure can be applied from the Inbox several
  at once. As with automatic applying, only tags are written, each album gets
  its own History entry and Undo, and an update that changed on MusicBrainz
  after it was selected is left for another look.
- A level ticked in neither is left in the Library, under the **Tag updates**
  filter.

An update Harmonist was trusted to apply but couldn't, such as one needing its
track assignments reviewed or an album missing tracks, waits in the Inbox with
the reason.

**Log**, the third column, is separate from the other two: its ticks run down
from Structure, and by default cover every level except Settings. When a fresh
answer from MusicBrainz, to the background check or to an album's or artist's
page, turns up a new update at a ticked level, the update is added to Activity
Log, linked to its album or artist, wherever it waits. An applied update is
always logged, as the write that applies it, so an applied level's Log tick
can't be changed. Nothing is logged:

- for an answer served from what Harmonist already had,
- when MusicBrainz changes the release or artist again before an update is
  taken,
- the first time Harmonist looks at a release or artist, such as on a new
  install, since the update may have been waiting for years,
- for a Settings update that changing a setting caused.

An update that looks wrong is a problem with the release on MusicBrainz, and
[the correction belongs there](#musicbrainz-is-the-source-of-truth). An edit can
take a while to be accepted; meanwhile, **Ignore until MusicBrainz changes** on
the album's page takes it off the list. It comes back the next time the release
changes on MusicBrainz, which is usually when the edit lands.

## Checking audio with AcoustID

A file can have the right tags for track three and play a different song.
With [AcoustID configured](configuration.md#acoustid), **Check audio** on a
matched album asks which recordings people have linked to similar audio.

Harmonist calculates a fingerprint locally for each file and sends AcoustID
the fingerprint and duration. The audio, filenames and tags stay on the server.
Opening the album uses saved results.

Background checks are optional and independent of MusicBrainz and artwork
updates. The first pass reads and decodes audio throughout the matched library.
Every five minutes, an idle server can start up to 20 files, one at a time.
Manual checks take priority. Each file's result is saved as it finishes, so a
restart can pick up where the last batch left off.

Each track on a MusicBrainz release has an assigned recording. AcoustID
can link similar audio to that recording alone, to it and others, or to
different recordings altogether. Harmonist compares recording IDs, so
differences in spelling alone don't matter.

A track agrees when any of the linked recordings is the expected one.
An extra link to another mix can coexist with that agreement. A possible
mismatch means AcoustID linked the audio only to other recordings. Neither
outcome establishes which edition or mastering you have.

The coloured strip summarises the local fingerprint from start to finish.
AcoustID scores how closely the file’s fingerprint matches fingerprints in
its database. Each result has one score, even when it links to several
MusicBrainz recordings. The assigned recording plays no part in the score.
When several results link to the expected recording, the one with the
highest score appears first. Other links and scores remain available.
A high score can go with a different recording if a link is missing or
wrong, or two versions sound alike. The [MusicBrainz guide](https://musicbrainz.org/doc/Guides/AcoustID)
explains some common cases.

Even a fingerprint similarity of 1.000 can go with different lengths.
The file length comes from the audio on disk. The release track length
belongs to that track on the selected MusicBrainz release. Different
amounts of silence at the start or end can change the length. If the track
length is missing, the [recording length](https://musicbrainz.org/doc/Recording#Length)
may still be known from other releases.

A comparison needs both an assigned recording and at least one recording
linked to the audio. AcoustID can find a matching fingerprint without any
recording links, or it can find no matching fingerprint at all.
None of these observations affects tagging, assignments or the Inbox.

The Library counts an album once for each kind of finding. For example, one
track could have a **Possible track mismatch** while another has **No recording
linked**. **All agree** means every file could be compared and each expected
recording was among its matches. An unassigned track prevents that conclusion.

**All coverage gaps** combines **No fingerprint match** and **No recording
linked**. The first means AcoustID returned no similar audio. The second
means it found similar audio but none of the results linked to a MusicBrainz
recording. An album with both kinds counts once. A failed or pending check
provides no evidence of a gap.

Coverage searches count the files affected by the selected kind of gap.
**Just one gap** finds albums with one affected file across both kinds.
Missing coverage alone says nothing about whether a track is correctly
assigned or suitable for a contribution.

Harmonist keeps agreements indefinitely. It compares saved links again
whenever the expected recording changes. A manual check can refresh any answer.
Background checks revisit missing matches or recording links after 30 days
and other inconclusive or conflicting links after 180 days. **Check failed**
means the last attempt failed. An earlier answer for the same file remains
visible with its date. Failed checks are eligible for retry after a day
unless Harmonist has confirmed a [gap in the audio](#audio-integrity).
Background checks skip that file until a scan detects a change, whether
the warning is visible or muted. A manual check can still retry it.

Harmonist keeps the fingerprint and result when it edits tags, embedded
artwork or lyrics in place, and when a folder is renamed or moved within the same
disk. Renaming, replacing or editing the file itself outside Harmonist counts as
**Not checked** once the library scan picks it up. Even an external tag edit can
look like a change to the audio. Searching and filtering use saved results only.

## Audio integrity

Harmonist can read and update a track’s tags even when parts of the audio
won’t play. The **Audio decoding errors** section in the Inbox links to
the affected tracks on the album. Short gaps have a playback time and a
duration in milliseconds. Longer gaps have start and end times and a
duration rounded to the nearest second. These mark the parts the decoder
couldn’t play. Some players conceal the damage.

During an optional [AcoustID check](#checking-audio-with-acoustid), local
fingerprinting can flag invalid audio data. When that happens, a second
decoder tries to read the whole track on your server. Harmonist reports
a gap only if the decoder can read some of the audio and identify
an unreadable section with a start time and a positive duration. A failed
lookup, a short track or a zero-duration error at the end of a file won’t
trigger a warning on its own. Some Apple Lossless files have an extra
packet after the music ends. If that packet is the only error and the
second decoder confirms every sample is present, Harmonist can still
use the fingerprint to check the track.

The times survive restarts and stay available even if AcoustID is later
turned off. Muting the warning removes it from the Inbox. The album still
appears under **Audio → Decoding errors only** in the Library, where you
can open it to review the times or restore the warning. A newly affected
file can bring the warning back. Replacing the file clears its old warning
on the next scan. Harmonist’s own tag changes preserve it.

## Artwork

MusicBrainz background updates also check the Cover Art Archive
independently of tag changes. The checks are paced in small
batches, using the archive cache's freshness interval (a week by default).
They propose changes without writing to the music files. With background checks
off, opening an album still checks the archive when its cached answer is stale;
the CAA refresh control asks again immediately.

**Better artwork wanted** considers alternatives on an album's matched release
and release group, including smaller images that may be more appropriate than a
borrowed cover. They appear through the ordinary artwork update proposal.
**Don't suggest this image** excludes an image until that checkbox is cleared;
it stays available for manual selection. Applying artwork ends the watch.
The watch runs even when general background checks are off, and never applies
artwork automatically.

The Library's artwork findings use the same proposal as the album page. A missing
cover can have no image available to add, while an album that already has a cover
can still have tracks without embedded artwork. **No artwork** and **Addition**
can therefore overlap. Unchecked or unreadable artwork is not a claim that the
album needs no changes. Ignoring a tag update does not hide an artwork proposal.

**When an artwork update is found** in Settings decides what happens to each:

- **Apply**: additions can be applied automatically, never replacements, so
  nothing is overwritten without someone looking. Nothing is applied by
  default. Saving applies the additions already waiting at once, and later ones
  are applied within about ten minutes of being found. Each is recorded in the
  album's History, where it can be undone.
- **Inbox**: replacements, or additions as well. Cards can be ticked and
  applied several at once, replacements included, each with its own History
  entry and Undo; an album whose artwork changed after it was selected is left
  for another look. The album's page shows every image and is where an update
  is changed before it is applied: another image chosen, a row kept as it is, or
  an image no longer suggested.
- Anything ticked in neither stays in the Library under **Artwork updates**,
  which is where all of them stay by default.

**Log** works as it does for tag updates: a newly found artwork update, from
the background check or an album's page, is added to Activity Log wherever it
waits, additions and replacements by default. An applied addition is always
logged, as its write, and nothing found the first time Harmonist asks the Cover
Art Archive about a release is logged.

An album whose update both adds and replaces artwork counts as a replacement,
so none of it is applied automatically. An album with **Better artwork wanted**
waits in the Inbox, and is logged, whatever is chosen. An
addition Harmonist was trusted to apply but couldn't waits in the Inbox with
the reason.

Album art lives in two places: **embedded** in each track, and as a
**`cover.jpg`** (or `cover.png`) in the folder. Players differ in which they
read, so an album can look right in one and blank in another. Plex, Navidrome
and Jellyfin show an image file in the folder as the album's cover, and fall
back to the embedded image. Navidrome, by default, shows a track's own embedded
image wherever that track's art is shown, such as while it plays, so a small
embedded copy beside a large `cover.jpg` is what's seen then. The **Artwork**
section on an album's page shows both.

Harmonist's rules:

- A track with **no** embedded artwork gets the album's image when it's tagged.
- Existing embedded artwork is **not** replaced unless you choose to replace it,
  with one exception. On an album with no `cover.jpg`, a larger image from the
  Cover Art Archive is offered for the tracks when embedding it costs little:
  on lossless audio (ALAC or FLAC) always, and on lossy audio while it adds at
  most 10% to the album's size. Like any replacement, it's never applied
  without someone reviewing it.
- For `cover.jpg`, the largest image wins, whether it comes from your files or
  the [Cover Art Archive](https://coverartarchive.org) (MusicBrainz's image
  library). When there's a bigger one, the album's page offers it. A missing
  `cover.jpg` is only suggested when **Create cover.jpg in album folders** is enabled in
  Settings, though you can choose an image for it either way.
- Albums where tracks have different images, such as compilations, keep them
  unless you choose an image for one of them.
- A larger `cover.jpg` isn't offered for tracks that already have an image,
  since one large file beside small embedded copies is a common layout. Any of
  the album's own images can be chosen for a row, `cover.jpg` included.
- A folder cover is named for the image it holds: `cover.jpg` for a JPEG,
  `cover.png` for a PNG. One under the other name, such as a `cover.jpg` that's
  really a PNG, is offered a rename, as an addition.

An image larger than 20,000,000 bytes is **over the image size limit**, the
largest a player is known to read. Navidrome won't read an image over its
`MaxImageSize` setting, which is 20 MB by default. When Harmonist writes an
image over the limit, it reduces it to fit, re-encoding it as a JPEG at a
slightly lower quality and keeping its dimensions where it can; After Apply says
"will be reduced to fit". That includes an image the album already has: keeping
it means writing it again, reduced, so it's offered as an artwork update, a
Replacement, like any other. The Library's **Artwork → Oversize artwork** filter
lists albums carrying one, and the album's Artwork section marks the image
beside its size, as it does an image the Cover Art Archive offers that is over
the limit.

![The Artwork section, with columns Now, After Apply and Available. "cover.png,
320×320" becomes "the Cover Art Archive, 960×960", with an × beside it. The "All
3 tracks, 320×320" row is selected and has an empty box after it: the embedded
art is kept. Under Available is the archive's "This release, 960×960" image,
with a Use button pointing at the selected row and an arrow to the next
image.](images/artwork.png)

Bigger isn't always better, so any row can take any image the Cover Art Archive
has for the release, its release group or the group's other releases,
regardless of size, or keep the image it has instead of the one suggested for
it. A choice reaches only its own row, so a compilation's other covers stay as
they are.

## Undo and history

Every tagging is recorded field by field, and the album's **History** shows what
changed. **Undo tag changes** puts the old values back. It won't touch a field
that has changed since, and it checks every file before writing any.

Artwork has its own undo. Harmonist keeps a copy of any image it replaces, an
artist's included, up to 1 GB in total (adjustable in
[configuration](configuration.md#artwork_store)). Backups are removed only when
the store is full, prioritising the last five artwork changes to each album or
artist. If it can't keep a copy, it leaves the image alone rather
than replace it.

Embedded lyrics have their own **Undo** in album History. It can remove an
addition or restore the previous words, timing, source link or **No lyrics** marker.
A later edit, even to a single timestamp, stays in place. Undo leaves
**Don’t suggest** preferences intact.

Writes into an artist NFO are recorded the same way, in the artist's
**History**. **Undo NFO changes** puts the fields back, again leaving alone any
that have changed since; undoing an identification leaves the file Not
identified. Undoing an update from MusicBrainz also ignores it until MusicBrainz
changes the artist, so it isn't applied again.

The **Activity** tab lists everything Harmonist has done, newest first, across
the whole library.

## Where the files came from

An album's page shows its **Origin**: Bandcamp, Qobuz, Amazon, Beatport, CD or
Unknown. Nothing records where a file came from when it's copied into a library,
so Harmonist deduces it from marks that particular stores and rippers leave in
the tags: a Bandcamp URL in the comment, Qobuz's track id, Amazon's or
Beatport's purchase note, or AccurateRip's verification of a ripped disc. The
stores' marks survive converting FLAC to ALAC with XLD. The tags the origin
rests on are listed under **Additional tags**.

Only those marks count. A barcode isn't enough, because CD rippers write one
too, and neither is hi-res audio, which vinyl rips have as well. When there are
no marks, or they disagree (a rip's and a store's, or two stores'), the origin
is Unknown. An album Harmonist downloaded from Bandcamp itself is detected as
Bandcamp.

An album linked to a Bandcamp purchase counts as Bandcamp too, even when a
conversion or another tagger has dropped the comment, and its Origin links to
the purchase's page. The link is evidence alongside the tags, not instead of
them: the origin describes the files, not the purchase, so a CD bought on
Bandcamp and ripped with AccurateRip verification is Unknown until you choose.

For Qobuz albums with several barcode matches, a single release linked to Qobuz
can become the suggested match when its digital format and track count agree
with the files. It still needs confirmation, and any track-length differences
remain visible in the comparison.

An explicit Origin choice takes precedence when the tags tell the wrong story:
for example, a CD rip may retain Amazon comments copied from an older download.
The choice affects mismatch checks, contribution checks and Qobuz barcode
suggestions without changing those tags.
It survives scans, retagging and rematching, and applies to every folder of the
album. Re-download archives that choice with the old files; the replacement uses
automatic detection. Choosing Unknown suppresses detection, while Automatic
detection removes the choice. Files replaced outside Harmonist keep the choice
until it is changed or removed.

## When the match might be wrong

A download often matches more than one release in its release group: the
Bandcamp edition, the CD, a regional release. Picking the wrong one gives your
files the wrong barcode, label or tracklist. For albums you downloaded, your
files carry evidence of which release you actually bought: the store's URL
(Bandcamp puts it in the comments), or the album's barcode (UPC), which stores
like Qobuz embed.

An album counts as a download only when its
[origin](#where-the-files-came-from) is a store. When the origin is Unknown, the
album isn't checked.

Harmonist compares that evidence with every release in the group. An album goes
into the **Possible release mismatch** filter when the evidence points somewhere other
than its current match, for example:

- your store URL, or your barcode, belongs to a different release;
- the matched release has a barcode, and it isn't yours;
- your download came from a Bandcamp page that another release links to, and
  the matched one doesn't;
- the matched release is a CD or other physical release.

A CD rip is checked against the release's media even without an original UPC:
a match to a digital release is suspect. The other releases it could be are the
group's CDs and other physical releases. If its ripping software wrote a barcode
(UPC), that also checks the match. That barcode came from the ripper's metadata
lookup rather than off the disc, so it's never offered to MusicBrainz.

The album's page lists the reasons, then the matched release beside the other
releases in the group it could be, with the evidence that supports each. From
there, the album can be switched to another release (after reviewing its tracks
and artwork), the correct release can be added to MusicBrainz through Harmony,
or its warning can be silenced until a better match is found. New compatible
siblings of a mismatched media type, or new exact store URL or barcode evidence
on a sibling, bring the warning back. Unrelated metadata edits do not. These
are candidates for review; the match never changes automatically. Background
discovery follows the configured MusicBrainz update checks; opening the album
also checks the group. Changing the Origin choice clears the dismissal.

Earlier **Don't warn me about this** decisions and explicitly confirmed release
choices retain their original meaning. Removing that acceptance restores
warnings; a subsequent dismissal uses the conditional behaviour.

Nothing is flagged until the whole release group has been compared, and a group
that can't be compared in full (more than 100 releases, or releases with no
media listed) is left alone. So the filter fills in gradually, as albums are
opened or checked in the background.

## Giving back to MusicBrainz

Once an album's release is settled, the same evidence can show what that
release is missing on MusicBrainz: your store URL, or its barcode. Those albums
are in the **MB contributions** filter.

A store URL already linked from another release in the group is not offered,
even when the current match is accepted. A store's tracklist can change over
time while an older download still belongs to the original release.

A download provisionally matched to a physical release does not establish that
its URL or barcode belongs on that release. Where a source URL or UPC is known,
adding the missing release through Harmony remains available after dismissal.

The album's page shows one finding at a time, with a link to the release's
editor on MusicBrainz and the value ready to copy. After the edit is accepted,
refreshing the album's MusicBrainz check moves on to the next finding, if there
is one.

A barcode that disagrees with the one on MusicBrainz is shown as something to
look into, not a replacement to make. Private Bandcamp downloads are never
suggested as links, since their URLs aren't public. And Harmonist never edits
MusicBrainz itself.
