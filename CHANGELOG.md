# Changelog

User-visible changes to Harmonist, newest first — read this on upgrade.
Format loosely follows [Keep a Changelog](https://keepachangelog.com);
versions follow [semantic versioning](https://semver.org).

## [Unreleased]

### Added

- **Navidrome's artist NFO plugins show the fanart.tv image** Harmonist puts beside an NFO, from its address in `<thumb>` (#1433).
- **Find and correct artist folder names** that can hide a biography from Navidrome’s NFO plugin, with a preview and Undo (#1420).
- **Move albums so Navidrome can find artist artwork** from the artist or album page, with a preview of each folder’s destination and Undo in History (#1430).
- **Find artist artwork Navidrome may miss** and see which albums belong together. The **Disrupts artist artwork** badge follows each affected album from the Library to its page, where you can dismiss the warning (#1424).
- **Find better timing for embedded lyrics** with optional background LRCLIB checks. Apply upgrades to selected albums in the Inbox or review individual versions on the album page (#1414, #1442).
- **Preview lyrics updates on the album page** with proposed timing and copy counts highlighted beside the current values (#1418).
- **Find AcoustID coverage gaps** in the Library, sort albums by affected files or focus on just one gap. **Possible release mismatch** distinguishes release checks from track checks (#1393).
- **Create artists' NFOs automatically**, or log artists found without one, with
  new choices in Settings beside the one to list them in the Inbox (#1381).
- **Choose separately what happens to artist updates**, including applying them
  automatically, under **Update Routing** in Settings (#1382).
- **Click the main image on an artist's or album's page to see it full size**,
  whole rather than cropped to a square (#1396).
- **Choose an artist's image** on their page from all those on fanart.tv and
  Wikimedia Commons, with Undo to put the old one back (#1400).

### Changed

- **The artist page's sections fold** as the album page's do, opening by themselves when there's something to look at (#1438).
- **Activity and album History** list the tracks and proposed lyric timing changes together for each album checked (#1434).
- **Settings** groups personal keys and background checks under **Services**, with **Update Routing** directly below (#1416).
- **Find lyrics** suggests better timing for individual copies when the words match exactly one of them, leaving translations intact (#1406).
- **AcoustID shows file and release track lengths** and distinguishes extra recording links from other fingerprint matches (#1391).
- **Artists merged on MusicBrainz have their ID updated automatically**, instead
  of waiting in the Inbox (#1382).
- **Undoing an artist update also ignores it** until MusicBrainz changes the
  artist, so it isn't listed or applied again (#1382).
- Artist pages show **Queued for creation** while an NFO is due and label the
  opt-out **Don't create automatically** or **Don't offer in the Inbox** (#1411).

### Fixed

- **Downloads go in the artist's existing folder** when Bandcamp spells the name with different case or accents, instead of starting another (#213).
- **New artist folders with accents in their names** are found by Navidrome's artist NFO plugin (#213).
- **Renaming an artist or album folder** no longer repeats its AcoustID and lyrics checks, brings back dismissed audio warnings and removed artist images, or loses Undo for the artist's NFO (#1425).
- **An artist NFO in a folder that also has a symlink to it** is no longer reported as conflicting with itself after an edit (#1421).
- **Activity names and links the artist** when MusicBrainz couldn't be read for
  them, instead of showing their ID (#1409).
- **Pages reload once** if their controls fail to start, then show an error if the retry fails (#1384).
- **Artist NFOs written at the same moment, or during a library scan, are all
  listed**, so none is left without its details filled in (#1389).
- **The Inbox no longer redraws after every file** while many artist NFOs are
  written, but every half minute and at the end (#1389).
- **The Inbox no longer shows a "Scanning your library…" box** during a sync or
  later scan, only until your library first loads (#1443).

## [1.39.0] - 2026-12-27

### Added

- **Dark mode**, following your system's setting (#1377).
- **Choose the languages of a track's lyrics as you embed them**, suggested from
  the lyrics already there or from MusicBrainz (#1371, #1378).
- **Replace or remove one of a track's embedded lyrics** and keep the others,
  such as translations (#1358, #1375).
- **Duplicate embedded lyrics in MP3s are listed in the Inbox** for removal, or
  removed automatically if you turn that on under **Background Updates** in
  Settings (#1359, #1367, #1369).
- **Lyrics from LRCLIB link to their page there**, both while you choose and
  once embedded (#1333, #1348).

### Changed

- **Find lyrics suggests a version for more tracks**, including word-synced ones
  to replace line-synced lyrics (#1334, #1354).
- **Mark a track as having no words even if it has lyrics**, such as a
  placeholder “Instrumental”, with **No lyrics** (#1343).
- **The light theme is easier to read**, with stronger contrast and a clearer
  keyboard focus outline (#1345, #1349, #1355).
- **The Library appears sooner at startup**, and redraws less while tags and
  artwork are checked (#1046, #1337, #1341).
- **Background AcoustID checks skip tracks already known not to decode**, until
  the file changes (#1329).

### Fixed

- **Word-synced lyrics keep their word timing when embedded**; for any that
  1.38.0 embedded as line-synced, **Find lyrics** suggests the upgrade (#1331).
- **Track and disc totals are read under either spelling** in FLAC, Ogg Vorbis
  and Opus, such as the `TRACKTOTAL` that Whipper writes (#1363).
- **Applying or undoing lyrics is no longer reported as an external re-tag**
  (#1351).

## [1.38.0] - 2026-12-23

### Added

- **Find lyrics for a whole album on LRCLIB and embed them**, with line or word
  timing when available, and Undo in the album's History (#1275, #1281, #1291,
  #1298, #1299).
- **The album page shows the lyrics you already have**, embedded or in an
  `.lrc` or `.elrc` file beside the track (#1270, #1287, #1307).
- **Mark a track as having no words** with **No lyrics**, suggested where
  MusicBrainz says so (#1321, #1325).
- **Filter the Library by lyrics**: albums that have them, are likely missing
  them, or could upgrade them (#1301).
- **Check an album's audio with AcoustID** to spot tracks that may be playing
  the wrong song. It needs a personal key, under **Services** in Settings, and
  outside Docker, Chromaprint's `fpcalc` (#1263).
- **AcoustID can check matched albums in the background**, turned on under
  **Background Updates** in Settings (#1279).
- **Filter the Library by AcoustID result**, such as **Possible track
  mismatch** (#1278).
- **Audio that won't decode is listed in the Inbox** when an AcoustID check
  finds it, with the times to listen to; **Decoding errors only** in the
  Library's **Audio** menu finds it too (#126).
- **Artists whose NFOs were created from the Inbox now get images**, usually
  within a day; the **Image queued** filter on the Artists page lists those
  still waiting (#1303, #1316).

### Changed

- **The Inbox stays usable during a sync, scan or reconcile**; only
  **Potential downloads** and **Needs Linking** wait for a sync to finish
  (#1260).
- **The status bar says how far along a sync is** (#1260).
- **The album page is shorter**: every section folds to a one-line summary, and
  opens by itself when it has something to look at (#1277).
- **The fanart.tv key is under Services in Settings**, beside AcoustID's
  (#1262).
- **A failed artwork or MusicBrainz check takes one line in the log**, with the
  reason and any retry delay (#1310).

### Fixed

- **Undo covers every track of an older change**, where a long album History
  could make it miss some (#1299).
- **Next and Previous in the Inbox no longer miss a click** during a background
  refresh (#1266).
- **Badges and Download buttons no longer crowd out an Inbox card's title** on a
  phone (#1229, #1230).
- **An Inbox card being tagged says "Tagging…"**, not what its section is for
  (#1260).
- **Artwork an album would get no longer covers its caption** on a narrow
  screen (#1283).

## [1.37.0] - 2026-12-19

### Added

- **Tailscale PAM can sign you in** as the verified library owner, with your
  name in the footer; with `mode = "tailscale_pam_setup"` under `[auth]`, the
  first verified sign-in saves the owner (#1067, #1193).
- **Settings → Server shows how Harmonist is secured**: the authentication
  mode, the allowed hosts and, for Tailscale PAM, the verified owner (#1193).
- **Create an artist's NFO from their page**, where their albums are in a
  folder with their name; the **Can create NFO** filter on the Artists page
  finds them (#1181).
- **Create several artists' NFOs at once from the Inbox**, turned on under
  **Artists** in Settings; each is filled in from MusicBrainz in the
  background, and **Leave without an NFO** on an artist's page takes them off
  the list (#1186).
- **Decide several potential downloads at once** from the Inbox: tick them and
  choose from the section's heading. One chosen for download stays listed,
  with an **Undo**, until the next sync (#1221).

### Changed

- **Every Inbox section has the same heading**, which folds the section and
  pages it 20 at a time, or 10 or 40, in place of **Show all**; artwork
  updates show three to a row (#1201, #1217, #1221).
- **Docker queues connections while Harmonist starts**, and reports
  configuration errors in the container log (#1193).
- **A composer's or work's MusicBrainz ID changing is an Enrichment update**,
  not Identity, like their names (#1191).
- **An artist's update is laid out as an album's is**, in its own section,
  with each field listed once (#1185).
- **An artist's MusicBrainz link always shows their name**, never their ID
  (#1181).
- **Artist biographies load on demand**, and `/debug/memory` reports more,
  including container memory and filesystem cache (#15).
- **Harmonist stays responsive while it works**, through a busy music drive, a
  slow log, password checks and large scans, and sync and cover checks no
  longer mark an album busy just to look at it (#1091, #1223, #1226).

### Fixed

- **A potential download you chose to Download survives a restart** before the
  next sync (#1243).
- **Re-download no longer skips downloading the new copy** (#1212).
- **Bandcamp sync keeps a correction you make while it's matching the album**
  (#1233).
- **Shutdown no longer hangs** on a cancelled album write, or records a failed
  tag update check in Activity (#1234, #1255).
- **Docker honours the configured host and port**, for listening and for its
  health check (#1199).
- **Re-reading MusicBrainz in a review waits for the review's last action**, so
  a quick click no longer undoes it (#1215).
- **Only the Inbox group being applied says "Applying…"** (#1219).
- **An artist's page no longer flickers while Harmonist checks for tag
  updates**, and a cover that can't load no longer leaves an empty frame in
  the Library (#1183).
- **The Library no longer redraws while it's hidden** (#1242).
- **Potential downloads stays folded once folded** (#1202).

## [1.36.1] - 2026-12-11

### Fixed

- **Going back to 1.35.0 after upgrading keeps your history**, which 1.36.0 made
  unreadable to it; from 1.36.0, upgrade to this version first (#1178).

## [1.36.0] - 2026-12-11

### Added

- **Identifying an artist fills in their picture** from fanart.tv or Wikimedia
  Commons, where the folder has none; your own fanart.tv key is optional, in
  Settings (#1020, #1038).
- **An artist's page shows what MusicBrainz now says that its NFO doesn't**,
  with **Apply updates** (#1054).
- **The background update check covers identified artists too** (#1072).
- **Artist updates wait in the Inbox**, at the levels set for tag updates, and
  can be ignored as an album's can (#1078).
- **An artist update can fill in a missing biography from Wikipedia**, or
  replace Harmonist's own when MusicBrainz links a different one (#1074).

### Changed

- **Harmonist's internals have moved to asyncio**, so pages stay responsive
  while it waits on MusicBrainz, the Cover Art Archive, its database or a slow
  disk, and a graceful shutdown finishes writes already under way (#1091).
- **A review closes as soon as it's confirmed, and the album is written in the
  background**, as **Apply updates**, artwork changes, Undo and **Reconcile from
  tags** now are, with progress in the status bar (#1051, #1053, #1167).
- **Apply updates on an album's page writes the update it showed**, without
  asking MusicBrainz again (#1060).
- **Every difference from MusicBrainz has an arrow**, with an empty outline for
  a missing value: "▭ → Demo Records" is added, "Demo Records → ▭" removed
  (#1103, #1124).
- **A track's work and credits have columns of their own** in the track list,
  rather than lines under the track (#1035, #1101).
- **An update you've ignored may reappear once** after upgrading (#26).

### Fixed

- **Automatic and bulk Apply stop when the updates you've ignored can't be
  read**, rather than writing them (#1104).
- **A failure to read or save Harmonist's history is reported**, in Settings, an
  album's History and Undo, old album links and **Ignore until MusicBrainz
  changes**, rather than shown as an empty or successful result (#1109, #1130,
  #1140, #1142).
- **Activity refreshes again after a temporary database failure** (#1138).
- **An old link to a release you now have several copies of says so**, rather
  than that the album is missing (#1142).
- **An action that gets no answer says so in the status bar**, such as when a
  reverse proxy times out (#1052).
- **The Library and Artists pages no longer flicker** while Harmonist checks for
  updates after a start (#1081).
- **A disc of both audio and video, with its videos ripped, is no longer flagged
  as a Structural update** (#1056).
- **An album page says what its Structural update is** when its track list shows
  nothing wrong (#1057).
- **The track list marks a tag that a re-tag would remove**, which it showed as a
  match (#1103).
- **A wrapped value in the track list keeps its hexagon and its MusicBrainz line
  beside it** (#1120).
- **Changing an album's artwork preference no longer reloads its page** or
  reports an outside change (#1069).
- **Albums found by a background scan have their own Activity entries**, rather
  than appearing under the action that started the scan (#1044).

## [1.35.0] - 2026-11-24

### Added

- **Identifying an artist NFO fills in its biography from Wikipedia**, through
  MusicBrainz's link, where the file has none; `biography_languages` under
  `[artists]` picks which Wikipedia (#1018).
- **Artist info shows when MusicBrainz was last checked**, with a ↻ that fills
  in a missing biography, and says why an artist has none (#1022).

### Changed

- **Activity Log records tag and artwork updates left in the Library**, not
  only those sent to the Inbox — on by default, set by a new **Log** column in
  Settings (#1024).
- **Harmonist serves its own web fonts**, so its pages no longer load anything
  from Google (#1029).
- **A long artist biography shows its first lines**, with **Show all** (#1025).

### Fixed

- **An artist's finder closes after Identify** even when the file already held
  what MusicBrainz says (#1021).

## [1.34.0] - 2026-11-17

### Added

- **Find a CD rip's release by its disc ID**, from the table of contents XLD
  leaves in the tags (#984).
- **Artist NFOs without an ID wait in the Inbox**, offering the artists their
  folder's albums credit (#996).
- **A library scan counts the artists it finds**, as it does albums (#997).
- **Artists who share a name are told apart** by their disambiguation (#982).
- **The artwork picker offers the album's own images**, so a larger `cover.jpg`
  can be put into tracks that already have art (#1012).

### Changed

- **The artist page is laid out like an album's**, with the NFO's facts under
  **Artist info**; its discography is no longer listed (#938).
- **An identified artist NFO's finder opens from the edit button beside its MB
  artist**, in place of **Identify again** (#938).
- **An artist with an NFO is called what the NFO calls them** (#1001).
- **A file left unassigned takes the release's album-level tags**, so players
  file it with its album. Albums confirmed that way before will show one tag
  update (#1004).
- **The Library's Incomplete and Partially tagged filters move into a
  Structural gaps menu**, which adds **Tracks unassigned** (#1009).
- **The track assignment editor's buttons say whether they write**: **Done**
  within a release's review, **Apply assignments** on an album (#1005).
- **Re-download stays on the album's page**, and the status bar follows its
  archiving file by file (#1003).

### Fixed

- **A page opened just as a library scan or artwork check finishes shows what it
  found** (#1013).
- **A release's cover sits under its checkbox when you review it** (#1005).
- **An album confirmed with a file left unassigned no longer waits for a review
  with nothing to assign**, or refuses its tag updates (#1004).
- **Every filter chip on the Library and Artists pages lines up with the rest of
  its row** (#991).
- **Filling in an artist NFO no longer rescans the whole library** (#995).

## [1.33.0] - 2026-11-09

### Added

- **Browse artists on their own page**, with search, filters and links from
  album credits (#813).
- **Read local artist NFOs and pictures throughout the library** (#813, #936,
  #939).
- **Fill in an artist NFO from MusicBrainz on its artist page** with
  **Identify**; **Undo NFO changes** is in its **History** (#981, #917).
- **The artwork picker shows the Cover Art Archive's comment on an image**
  (#973).

### Changed

- **A release is reviewed in a dialog over the page**, opened by **Review**
  (formerly **Use**) (#933).
- **A track's credits are listed under it in the track list** rather than in
  columns (#948).
- **A track's title leads its row in the track list** (#942).
- **Every MusicBrainz value in the track list has its own hexagon beside it**
  (#967).
- **A link's underline says where it goes**: solid within Harmonist, dotted out
  to MusicBrainz (#935).

### Fixed

- **A Bandcamp sync no longer fails at login with "Failed to locate
  HomepageApp"** (#983).
- **A Bandcamp sync says when items failed to download** (#987).
- **A potential download that shares a Bandcamp slug with another album stays in
  the inbox**, and **Download** fetches it. To bring back one that has already
  vanished, delete `.bandcampsync-state.json` from the music folder once (#988).
- **Updating an album's artwork no longer reports its files as re-tagged
  outside Harmonist** (#979).
- **An open album page redraws when a background pass writes into its album**
  (#975).
- **An album page that finds a front cover on another release asks the Cover
  Art Archive again** (#974).
- **A track's row and its MusicBrainz line stay together when the file includes
  a pregap** (#953).
- **A per-track tag that doesn't fit the track list's columns is listed under
  every track** (#951).
- **The artwork picker offers a new archive front as soon as an artwork update
  is reported** (#927).
- **Embiggened, the artwork picker's two images are square** (#929).
- **Embiggened, the artwork picker's ↑ and ↓ step the rows when clicked** (#931).
- **The artwork picker's loading box is the size of the image it waits for**
  (#946).
- **An album the archive has no images for looks at its other releases itself**
  (#946).
- **Albums tagged at the same time keep their place in the Library** (#963).

## [1.32.0] - 2026-11-01

### Added

- **Embiggen compares a row's image with an archive image side by side**,
  zooming and panning the two together (#918).
- **Artwork an album already has over the 20 MB limit is offered reduced to
  fit**, as an artwork Replacement, so Navidrome reads it (#893).
- **A folder cover named for the wrong image type is offered a rename**, such
  as a `cover.jpg` that's really a PNG (#907).

### Changed

- **The album page reads each file once, and not again until it changes**,
  saying "Reading tags…" while it does (#904).
- **Forget returns an album to the Inbox with one click**, without a
  confirmation dialog (#915).
- **The Artwork section is more compact**, its images one size with their
  details beside them (#918).
- **The image viewer steps with ‹ ›, and a click on the image switches between
  Fit and 100%** (#918).
- **The artwork picker's Front only checkbox is now Show Front covers only**
  (#918).
- **After Apply says an image over the limit "will be reduced to fit"** (#893).
- **Ticking Don't warn me about this, Better artwork wanted or Don't suggest
  this image no longer adds to Activity or flashes the status bar** (#911).

### Fixed

- **Choosing a release after Forget opens its review** (#915).
- **A folder cover is named for the image it holds** — `cover.jpg` for a PNG
  reduced to fit, `cover.png` for a PNG another tagger labelled a JPEG (#905).
- **The album page's sections are evenly spaced** (#902).

## [1.31.0] - 2026-10-27

### Added

- **Tracks are tagged with composers, lyricists, writers and works** (#680).
  Composers MusicBrainz doesn't credit are removed, and Update available
  refills after upgrading.
- **A missing disc can be filled from another unmatched folder** (#876).
- **A changed archive front is offered as a replacement** (#886).
- **The Library's Artwork filter finds oversize artwork** (#889).

### Changed

- **Tracks can take a larger archive front when there's no `cover.jpg`**:
  lossless always, lossy if it adds at most 10% (#872).
- **A pasted MBID opens review instead of tagging at once** (#880).
- **Name searches list up to 15 releases**, not five (#878).
- **Tag changes with no tracklist column show under their track** (#863).
- **Times follow the `TZ` environment variable**, and Activity rows show the
  date (#865).
- **Background artwork check failures stay out of Activity** (#864).
- **An artwork row covering every track no longer lists them all** (#882).

### Fixed

- **Images over the 20 MB limit are reduced to fit when written**, so
  Navidrome reads them (#888).
- **Startup and sync no longer scan the library twice** (#891).
- **A linked Bandcamp purchase shows Bandcamp as the Origin** (#867).
- **An empty tag counts as unset**, not "removed" (#896).

## [1.30.0] - 2026-10-22

### Added

- **Artwork updates can wait in the Inbox**: **When an artwork update is
  found** in Settings picks which. Albums with **Better artwork wanted** always
  wait there (#852, #859).
- **Artwork additions can be applied automatically**: tick **Apply** for
  Addition under **When an artwork update is found**. Replacements never are
  (#853).
- **Inbox artwork updates can be applied several at once**: tick them, or a
  whole group, and press **Apply** (#859).

### Fixed

- **Choosing Use from a name search opens review before tagging**, even when
  the tracks match exactly (#848).
- **Settings refuses a malformed MusicBrainz user agent** with the form it must
  take, instead of saving it and failing the next startup (#856).

## [1.29.0] - 2026-10-20

### Added

- **Inbox tag updates can be applied several at once**: tick them, or a whole
  level, and press **Apply**; Structure updates stay on the album page (#814).
- **MusicBrainz IDs in tag changes show as the names they identify**, linked
  to MusicBrainz (#801).

### Changed

- **A tag change that differs per track lists each track's value** under its
  field, instead of "N different values" (#820).
- **The startup update check runs about five times faster** (#793).
- **Inbox tag update cards are more compact**, showing up to three changes
  before a **Show all** (#801, #811).
- **The status bar names the album an update pass is writing** and counts its
  tracks (#815).
- **Browser interactions no longer depend on a JavaScript CDN being reachable**
  (#825).
- **Splitting a collaboration's `/`-joined artists into separate artists ranks
  as Enrichment**, not Identity (#804).

### Fixed

- **Keyboard focus in an Inbox card stays put when the Inbox refreshes** (#802).
- **An Inbox refresh while a suggestion is loading no longer loses its release
  artwork** (#821).
- **An open Library filter menu stays open when the Library refreshes** in the
  background (#823).
- **Status bar reports clear after ten seconds**, errors excepted (#816).
- **The startup update check reports the counts the page shows** (#818).

## [1.28.0] - 2026-10-18

### Added

- **Tag updates can wait in the Inbox**, each showing its two most significant
  changes. **When a tag update is found** in Settings picks the levels;
  Structure by default (#273, #784).
- **Tag updates can apply themselves** at levels ticked in the same setting,
  never Structure; each write is in History with Undo (#273).
- **Docker images support 64-bit ARM**, including Raspberry Pi with a 64-bit OS
  (#766).
- **Albums with a pregap joined to track 1 can count it as present**, a
  per-album choice in the track assignment editor (#242).
- **The main track listing can switch between titles and filenames** (#762).
- **The status bar shows background update checks and artwork reads while they
  run** (#757).

### Changed

- **Library updates is now Check MusicBrainz for updates**, with **In the
  background** in place of Find updates for review (#273).
- **The status bar is live on every page** (#757).
- **Mismatch dismissals last until a better sibling or new source evidence turns
  up**; existing acceptances are unchanged (#779).
- **The Activity feed only announces tag updates bound for the Inbox**; the rest
  stay under the **Tag updates** filter (#273).
- **Structure now ranks above Identity** in severity badges and the Tag updates
  menu (#273).
- **Tag changes are listed in one order everywhere**: titles and artists first,
  identifiers last (#784).
- **Track assignments are edited from the pencil beside the Tracks heading**
  (#756).
- **The track assignment editor matches the main track listing's styling**
  (#762).
- **Settings uses bordered sections with shaded headings** (#777).

### Fixed

- **Hidden pregap tracks appear as track 0 and count toward the album total**,
  and re-tagging no longer drops them from it (#242).
- **Tagging an album rescans only its own folders**, not the whole library
  (#787).
- **Albums no longer drop out of Tag updates when their files change or a rescan
  rebuilds them** (#758).
- **Using a MusicBrainz search result opens the updated album**, not an
  album-not-found error (#798).
- **Tag and artwork writes show per-file progress, lock the album's controls,
  and refresh the album when they finish** (#786).
- **Release selection falls back to name search when the files cannot identify
  a release group** (#769).
- **Store URL searches show selectable releases even for a single match**
  (#773).
- **Confirming a reviewed suggestion applies it once, without false layout
  warnings** (#772).
- **Required track-assignment reviews say what triggered them** (#750).
- **The track identifier hint only names actual differences from MusicBrainz**
  (#242).
- **Extra videos no longer offer a tag update with nothing to change** (#770).
- **Read again works while an album page is still loading its comparison**
  (#775).
- **Cancelling the track assignment editor stays cancelled** when the album's
  comparison refreshes (#776).
- **Inbox refreshes no longer lose track-assignment moves and resets** (#795).
- **Open artwork previews survive Inbox refreshes** (#792).
- **Artwork selected in the Inbox is no longer lost when the Inbox refreshes**
  (#800).

## [1.27.0] - 2026-10-15

### Added

- **Library updates finds Cover Art Archive artwork to add or replace**, under a
  new **Artwork updates** filter; every proposal waits for review, and **Update
  available** is now **Tag updates** (#269, #276).
- **An album can be marked Better artwork wanted**, so new Cover Art Archive
  images are offered even when smaller than its current cover (#586).
- **Library filters combine with each other and with search**, and add
  **Format** (by codec) and **New** (#732, #736).

### Changed

- **An album's release is replaced on its own page**: the pencil beside the MB
  release link opens the release picker there, its release group's other
  releases first, instead of sending the album to the Inbox (#743).
- **The New badge marks every album added in the last seven days**, CD rips and
  other stores' downloads included (#733).
- **The Artwork panel shows while it is checking the Cover Art Archive**, and
  keeps a retry when the check fails (#739).

### Fixed

- **Confirming a different release for an album spanning several folders keeps
  it one album**, instead of splitting it into incomplete parts (#730).
- **A chosen Cover Art Archive image shows in the After Apply preview**, instead
  of a broken image (#742).

## [1.26.0] - 2026-10-12

### Added

- **Album titles can carry the release disambiguation only when it's needed**,
  when the library holds another release of the same album: **Title + release
  disambiguation if needed** under Album title (#722).
- **Library updates can be filtered by significance**, and album covers carry
  the same Identity, Structure, Enrichment, Cosmetic and Settings badges (#368).
- **The Library can be filtered by Origin** (#728).

### Changed

- **Audio formats are shown with their tracks**, and album warnings sit below
  the header facts; a muted completeness warning no longer badges the Library
  cover (#720).

### Fixed

- **A Bandcamp download linked from both a digital and a physical release is
  tagged as the digital one**, instead of waiting for you to choose (#715).
- **Background Library refreshes no longer undo a filter, search or page
  change** (#724).
- **Choosing a possible mismatch no longer jumps the page** (#725).

## [1.25.0] - 2026-10-08

### Added

- **An album's Origin can be corrected by hand**, with **Change origin** on its
  page; mismatch and contribution checks use the choice (#694).
- **Qobuz albums can get a barcode suggestion** when only one compatible
  release links to Qobuz (#704).

### Changed

- **WAV and AIFF are no longer offered as download formats**, since albums
  downloaded that way never appeared. If either is configured, Harmonist won't
  start until it's changed (#627).
- **The album page no longer lists Genre among its tags**; Harmonist doesn't
  write it, and it stays in your files untouched (#224).

### Fixed

- **Bandcamp downloads stop at a destination conflict** instead of mixing files
  into, or skipping, a different purchase with the same folder name (#703).
- **CD rips matched to digital releases can raise a possible mismatch** without
  an original UPC tag (#701).
- **On a phone, the header, the Tracks heading and a History entry's tag
  changes fit the screen** (#710, #708).
- **A deleted release on re-tag, a failed Bandcamp sync and a failed artwork
  step each add one Activity entry**, not two (#466, #713).
- **Re-download from Bandcamp says "Archiving…"** while it archives the album,
  not "Tagging…" (#259).
- **A History entry's Undo sits at the right of its first line** (#261).

## [1.24.0] - 2026-10-06

### Added

- **Artist names can be standardized as Picard 3.0 does**, under **Settings →
  Tagging**. By default, as in Picard 3.0, an artist credited under a variant
  of their name is tagged with their own name. After upgrading, albums tagged
  with the credited spelling show a **Settings** update, and every cached
  release is fetched again, so Update available starts nearly empty and
  refills (#678).

### Changed

- **The album-title disambiguation setting applies to albums already in your
  library**: after upgrading, any album whose title doesn't match it shows a
  **Settings** update (#685).
- **Cover Art Archive images move to their own `caa-cache` folder**, apart from
  undo backups, automatically on upgrade (#688).
- **Settings puts tagging and background updates first**, with a Save button
  that stays in view (#687).
- **Settings shows the space and location of artwork backups and the artwork
  cache**; backups now default to 1 GB, as the cache does (`max_bytes` under
  `[artwork_store]`) (#687).
- **Applying reviewed artwork no longer asks for a second confirmation**
  (#683).

## [1.23.0] - 2026-10-05

### Added

- **A new artwork picker** chooses each row's image from everything the Cover
  Art Archive has for the release, its release group and the group's other
  releases (#659).
- **A cover borrowed from the release group or another release gives way** to
  the release's own front once it has one, whatever its size. Covers borrowed
  before this version aren't recognised as stand-ins (#663).

### Changed

- **Origin sits beside the MusicBrainz release** at the top of the album page:
  where the files came from, deduced from the marks stores and rippers leave in
  their tags. Each refresh control now sits beside the section it refreshes
  (#665).
- **Activity names the album when a scan starts tracking just one**, linking
  to it, instead of "Started tracking 1 album" (#672).
- **Release review marks artwork "Identical to existing artwork"** beside the
  image it matches byte for byte (#595).

### Fixed

- **Tagging an album whose tracks carry their own artwork no longer warns** that
  the artwork was kept (#670).
- **An album already tagged with a MusicBrainz release no longer looks itself
  up by barcode** on arrival, which logged a spurious "Barcode lookup failed"
  (#671).

## [1.22.0] - 2026-10-01

### Added

- **An album's page shows where its files came from** — Bandcamp, Qobuz,
  Amazon, Beatport, CD or unknown — under Additional info (#634).

- **A CD rip with a UPC tag is checked for a possible mismatch**, as a download
  is (#633).

### Changed

- **A possibly mismatched download gets its own Library filter, Possible
  mismatch**, separate from MB contributions; **Don't warn me about this**
  accepts the match (#618). Both filters fill in as albums are opened or checked
  in the background after upgrading.

- **Settings shows where the background update check is** — albums checked this
  week, how many are waiting, when the next batch runs — replacing **Check now**
  (#623).

- **An album's History records the match you confirm and how it was found**,
  not each suggestion before it (#639).

- **Clearing a MusicBrainz match with the pencil can be undone** from the
  album's History (#639).

- **A suggested or tagged release is named, disambiguation included**, rather
  than shown as a bare MusicBrainz link (#635).

- **Release titles in release choices link to MusicBrainz**, replacing the
  separate MB button (#618).

- **Cover Art Archive images kept for album pages are capped at 1 GB**; tune
  with `image_cache_max_bytes` under `[cover_art]` (#439).

- **The documentation is rewritten around solving problems**: getting started,
  how it works, troubleshooting, configuration and security (#626).

### Fixed

- **A CD rip with a UPC tag is no longer treated as a download**: MB
  contributions now need a store's own tags (#632).

- **A release suggestion stays put until you confirm or dismiss it**, rather
  than being replaced by a later lookup (#638).

- **An album's cover updates as soon as its artwork changes**, rather than the
  browser showing the old image for days (#636).

- **An open artwork viewer no longer closes when the background artwork check
  finishes** (#644).

- **Suggested-match reviews show current artwork while the Cover Art Archive
  loads**, keeping the confirm controls in place (#654).

- **Activity names the album whose artwork was updated**, as it does for other
  album actions (#658).

## [1.21.0] - 2026-09-27

### Added

- **Albums with consistent UPC or barcode tags get a MusicBrainz release
  suggestion automatically**, and release search can look up by **Barcode**
  (#607).

- **MB contributions use original UPC tags**, such as Qobuz supplies, to suggest
  a digital release and to flag a barcode missing from or conflicting with
  MusicBrainz (#608).

### Changed

- **MB contributions look for a better-matching release first, and show one
  finding at a time** (#617).

- **Recheck is now Search, with Store URL selected**, and a single match waits
  for your review instead of tagging straight away (#607).

- **A pending release suggestion hides the search and MBID tools** until you
  dismiss it (#610).

- **Release search results and MB contributions' release choices share one
  layout**, with **Store URL matches** or **Barcode matches** beside **Use**
  (#615).

- **The interface calls MusicBrainz releases "releases" throughout**, not
  editions (#615).

### Fixed

- **MB contributions no longer offer to add a store URL that another release in
  the group already links to**, and offer that release for review instead
  (#612).

- **Artwork Fit sizes the selected image to the viewer**, and opening or
  switching covers no longer pops open the image menu in Safari (#604).

## [1.20.0] - 2026-09-24

### Added

- **An MB contributions filter finds Bandcamp downloads MusicBrainz could
  describe better** — a possible media mismatch or a missing store URL — and
  the album page offers the fix: a digital edition to switch to, a Harmony
  import, or the store URL to add (#10, #587).

### Changed

- **After upgrading, the Update available filter starts empty** and refills
  over the following days as the background update check re-reads each release
  (#599).

- **A required track-assignment review now opens by itself**, with the
  proposed pairings already shown (#576).

- **Activity names each album the update check finds a new update for**, and
  no longer repeats updates that were already waiting (#600).

- **The Cover Art Archive's candidate gets a column of its own** in an album's
  Artwork section, on a wide enough window (#447).

### Fixed

- **Re-tagging an album whose release MusicBrainz merged into another pairs
  its files by recording**, instead of leaving every one unassigned (#602).

- **Confirming a reviewed release applies it in one step**, with no second
  confirmation dialog when artwork is replaced or files are left unassigned
  (#589).

- **Confirming a release says whether its artwork will be kept or changed**,
  and which files that touches (#593).

- **Artwork thumbnails in a comparison stay the same size**, and the full-size
  view can show an image at 100% (#594).

- **The Cover Art Archive's candidate no longer breaks apart on a narrow
  window** (#577).

- **VBR MP3, AAC and Opus tracks no longer count as differing in format**; the
  Format row shows the album's mean bitrate instead (#582).

## [1.19.0] - 2026-09-21

### Added

- **Demo mode is now a well-kept example library** rather than a set of recovery
  cases — mixed formats, working purchase and artwork workflows, and a history
  that survives a restart. An existing demo library resets itself on upgrade
  (#558).

- **The tracklist now marks a track whose artwork isn't the album's** — one that
  carries a cover of its own, or none at all — and the mark links down to the
  row in the Artwork section that shows it (#404).

### Changed

- **A tracklist MusicBrainz has changed now goes through assignment review**
  before any tags are written; Harmonist keeps the tracks it can still identify
  and proposes the rest (#530).

- **Needs Link is now called Needs Linking**, and the controls for correcting
  its release or marking it purchased elsewhere sit beside the album's badges,
  on the album page as well as the inbox (#565).

- **A MusicBrainz merge is now one of the album's findings**, named as the
  re-tag it is and linking the surviving release, rather than a warning beside
  the badges (#566).

- **A suggested release's MusicBrainz link now sits inside the review panel**,
  where it can't be read as the album's confirmed identity (#562).

- **Editing track assignments during a suggestion returns you to the review**
  instead of writing tags (#562).

- **An album with no store URL now opens straight into the MusicBrainz search
  controls** (#564).

### Fixed

- **A disc MusicBrainz doesn't have now gets a heading of its own**, named from
  your files, instead of being listed under another disc's name (#402).

- **Artwork in the release review now behaves like the album page's** —
  equally sized previews you can open full size, and the same CAA refresh
  (#559).

- **The Activity feed no longer lists an action's changes twice** (#572).

- **A merge's Activity entry now names its album "Artist — Title"**, like every
  other entry beside it (#571).

- **Demo tagging after a download is one History action with one Undo** (#450).

- **Resetting the demo no longer risks a crash or a dropped history entry**
  (#569).

## [1.18.0] - 2026-09-18

### Added

- **Mixed formats** — a Library filter for albums whose files don't all use the
  same codec (#316).

- **Tag transforms** — Settings → Tagging can now match a choice you've made in
  Picard about what gets written. The first is **Add the release disambiguation
  to the album title**, and it ships off (#544, #547, #548).

### Changed

- **Creating a missing `cover.jpg` is now a setting, and it ships off** — set
  `[tagging] folder_cover = "if_missing"`, or tick it under Settings → Tagging,
  for the old behaviour (#516).

- **A tag a re-tag would delete now says "→ removed"**, instead of being drawn
  as a match (#552).

- **A track length that differs is no longer a finding**, though the lengths are
  still shown (#550).

- **The album page's tag comparison is headed "Album" rather than "Tags"**, and
  the section below it **Tracks** (#553).

- **The album page names the tracks whose format differs** (#541).

### Fixed

- **An album tagged by a ripper other than Picard pairs with its tracks again**
  (#538).

- **A re-tag that rewrites your album title or release country now shows in
  History, and Undo puts it back** (#545).

## [1.17.0] - 2026-09-16

### Added

- **A release can be confirmed with only some tracks assigned** — the rest are
  left alone, and the Library flags the album **Tracks unassigned** with a
  review action beside it (#517).
- **Track assignments can be corrected before any tags are written** — move a
  file up or down the MusicBrainz tracklist on a Needs MBID album, with
  filenames and the on-disk and MusicBrainz numbering shown apart (#136).
- **Confirming a release previews the cover it would write**, and lets you take
  it with the tags or keep the artwork you have (#483).
- **Use this artwork** — take the Cover Art Archive's image whatever its size,
  once you have loaded it and looked (#472).
- **Artwork a change added can be undone** — History's Undo takes an image back
  off a track that had none, and removes a `cover.jpg` Harmonist created (#471).

### Changed

- **The Sync popover is a single Link-only tickbox** that **Sync Bandcamp**
  carries. The per-sync download cap has moved to Settings, where it now also
  accepts **0** to pause downloads (#399).
- **One Apply updates action** on an album's page (was *Re-tag from MB*) applies
  the tag changes and the artwork changes together, each still described in its
  own terms. **Include artwork** beside it starts ticked every time the page is
  drawn; untick it to take the tags alone (#482).
- **A `cover.jpg` larger than your embedded artwork is left alone** — one
  high-resolution file beside modest embedded images is a layout, not something
  to fix. **Use this artwork** still writes it into the tracks deliberately
  (#479).
- **A missing `cover.jpg` is now a row in the Artwork section**, showing the
  image it will be created from, and **Apply artwork** (was *Update artwork*)
  creates it (#467, #469).
- **A folder cover Harmonist creates is the largest image on offer** — your
  album's own artwork beats a smaller Cover Art Archive image (#469).
- **Artwork changes are labelled Addition or Replacement**, and only a
  replacement asks you to confirm (#468).
- **Apply updates and Apply artwork write only the artwork the page showed**; if
  it has changed since, no artwork is written and the album page says so (#469).
- **The tracklist reads the same whether you are viewing it or editing
  assignments** — one compact layout, MusicBrainz values in purple, duration
  differences inline (#525).
- **Reviewing track assignments leads with the mapping** — compact numbering,
  one toggle for filenames (#523).
- **An album page reads your files once instead of twice** — the tag comparison
  and the Artwork section come from the same pass, which tells on a slow mount
  (#485).

### Removed

- **The Cover art size setting** — `[cover_art] size` and
  `HARMONIST_COVER_ART_SIZE` are no longer read, and Harmonist always uses the
  Cover Art Archive's original image. A `harmonist.toml` still naming `size`
  loads as before and now says so at startup. An install that asked for smaller
  images should expect larger downloads, a larger cover-art cache, and larger
  images embedded where Harmonist fills in or replaces artwork (#469, #497).

### Fixed

- **Artwork is never replaced unless a copy of it was kept** — embedded images
  now get the protection folder covers had, and a full artwork store leaves the
  image in place (#470).
- **A track's other pictures survive an artwork replacement** — a back cover or
  booklet page behind the front cover is no longer discarded when Harmonist
  writes the cover (#489).
- **An unreadable image no longer blocks a valid tag update** — the tags are
  written, the failure is reported, and the artwork is left alone (#511).
- **Undo can find files that a tagging renamed**, by the MusicBrainz IDs or
  track positions it recorded, and refuses rather than guess between two
  candidates (#167).
- **An album's last five artwork changes are five changes, not five files** —
  one change across a ten-track album used up the whole allowance by itself
  (#492).
- **Refreshing Cover Art Archive artwork retires the cached image it replaces**,
  including when the replacement is a different format or no front cover remains
  (#510).
- **Artwork controls accept a press made while the section is redrawing** — it
  could previously be discarded with nothing to show for it (#477).
- **History names `cover.jpg` instead of counting it as a track** (#469).

## [1.16.1] - 2026-09-10

### Changed

- **An album page draws its Tags and Tracks comparison from the stored
  MusicBrainz answer straight away**, and refreshes it in the background instead
  of making you wait for the fetch (#387).
- **An album page now says when a re-tag will create a `cover.jpg` the album
  hasn't got**, and where the image would come from (#457).

### Fixed

- **A Cover Art Archive outage no longer abandons a re-tag** — the album is
  tagged anyway, and says the cover was unavailable (#458).
- **A Cover Art Archive outage no longer fills the Activity feed** — and
  pressing **load** for the archive's cover reports a failure once instead of
  twice (#464).
- **A `cover.jpg` Harmonist writes now shows up in that album's own History**,
  like any other file it writes (#456).

## [1.16.0] - 2026-09-09

### Added

- **Harmonist can take better artwork from the Cover Art Archive.** An album
  page carries a **CAA checked** date beside the MusicBrainz one, asks the
  archive by itself when the stored answer is stale, and offers the archive's
  front cover when it is larger than anything the album already has. Images are
  served from Harmonist, so opening an album never tells the Internet Archive
  which records you own. Tune the interval with `cache_ttl_seconds` under
  `[cover_art]` (#276, #419, #436).

- **An Artwork section on the album page** — what artwork your files actually
  carry, one row per image, with its dimensions, format and size, the tracks
  carrying it, and what a re-tag or an artwork update would put there instead.
  It needs no MusicBrainz release, so it works on albums Harmonist hasn't
  identified yet (#155, #400, #406).

### Changed

- **Updating artwork is now its own action, separate from a re-tag.** A re-tag
  fills tracks that have no artwork and never replaces one you already have;
  replacing is **Update artwork**, in the Artwork section beside the pictures it
  changes (#418).

- **An album's findings are one section, each with its own button beside it.**
  What MusicBrainz has and what the album's artwork could be were two stacked
  boxes, and only the first carried an action. **Ignore until MusicBrainz
  changes** moves to a quiet foot (#443).

- **The Cover Art Archive check now falls back to the release group**, where the
  archive very often keeps an album's artwork — so albums that reported "no
  front cover" may have one after all (#434).

- **A cover the archive holds can be loaded and looked at, even when it loses.**
  Bigger is not the same as better, so the empty frame beside a losing candidate
  is now a **load** button. It changes nothing about what a re-tag would write
  (#448).

- **What the Cover Art Archive has is shown as a row like any other image** —
  greyed, with its size and format, in the incoming column under **Also
  considered** (#433, #441).

- **The top of an album's page says when its artwork wants attention**, with a
  link down to the Artwork section, which is usually well below the fold. The
  Re-tag buttons no longer claim "per-track embedded artwork is preserved" —
  since #418 it is simply: your artwork is left alone (#417).

- **The last five artwork changes to any album can always be undone**, whatever
  else Harmonist has been tagging. Configurable as
  `artwork_store.keep_per_album` (#408).

### Fixed

- **An album with no `cover.jpg` can now take the Cover Art Archive's cover.**
  Art embedded in the files with no cover file beside them — the shape an
  adopted library arrives in — was ruled out before its size was even
  considered. No `cover.jpg` is created where none existed (#442).

- **A release you have two copies of now has two tiles that open two albums.**
  Both copies were addressed by the release's MusicBrainz id, so either tile
  opened the same one and a re-tag taken from the second copy acted on the first
  (#424).

- **Undo now puts each disc's tags back on its own disc.** A record from before
  this fix that could mean either disc is refused rather than guessed at (#423).

- **A purchase is no longer skipped because a different artist used the same
  album address.** Bandcamp addresses like `/album/home` are unique to one page,
  not to the world; anything Harmonist cannot confirm against MusicBrainz now
  becomes a potential download for you to decide (#425).

- **A download that fits two MusicBrainz editions equally is no longer tagged as
  whichever one came back first.** Nothing is written: *Look up releases at this
  URL* on the album's card lets you pick the right one (#426).

- **The artwork change you just made is the one that can be undone.** The backup
  taken as an image was replaced could be evicted by the store's size cap in the
  same breath (#427).

- **The Artwork section shows what a re-tag would put there**, beside what is
  there now and under a heading that says which is which — where it previously
  asserted "replaced by…" in a way that read equally as something that had
  already happened (#413).

- **A track missing its artwork no longer costs the other tracks theirs.** The
  gap is filled from the image the rest of the album already carries, and those
  tracks are left alone (#397).

- **A re-tag no longer shrinks an album's artwork.** Where the image your tracks
  already carry is larger than the folder `cover.jpg`, the folder file is
  updated from it instead of being embedded over it — five of sixty albums
  sampled from a real library were losing resolution this way (#410).


## [1.15.0] - 2026-09-07

### Added

- **A background update check that finds something now says so in Activity** —
  one line per pass ("Update check: 3 albums now have an update available"), and
  nothing at all from a pass that found nothing (#274).

### Fixed

- **A suggested release is now lined up against your files the same way the
  album page and the tagger line them up.** Existing suggestions are re-paired
  by Refresh from MB or the next recheck (#395).

- **A re-tag that changes nothing no longer repeats the note about keeping
  per-track artwork** in the album's History (#272).

- **A collaboration missing its album-artists tag now reads as Enrichment
  rather than Identity**, so it no longer outranks genuine retitles in the
  Inbox (#389).

- **A pending change under the tracklist is drawn like every other one on the
  page** — stacked, with what changed marked inside the value, and no longer
  struck through (#386).

- **A stray Compilation tag now reads as a pending `Yes → No`** rather than as
  a matching field, counting the tracks carrying it and noting that "No" is
  written by removing the tag (#383).

- The popover naming which tracks disagree about a tag now reads "1 carries"
  rather than "1 carry" when a single track holds the value (#384).

- **A multi-disc rip whose discs are named no longer lands in the Inbox as
  Inconsistent** — one MusicBrainz release id on every file settles it, whatever
  the titles say (#381).

## [1.14.0] - 2026-09-04

### Added

- **An album whose release MusicBrainz has merged away now says so on its
  page**, beside the MusicBrainz badge, with the surviving release linked and
  the re-tag that follows the merge offered there (#361).

- **An update you don't want can be ignored until MusicBrainz changes the
  release again.** Tick **Ignore until MusicBrainz changes** on the album's page
  and it leaves the **Update available** filter without anything being written;
  the page also links **Edit the release**, which is where a correction belongs
  (#271).

- **The album page names every country a release came out in, each with its own
  release date** — where it could only show the single country code the tag
  holds (#329).

- **Inbox cards link to their album's page, and that page can now take the same
  decisions** — search or assign a release, accept a surrender, mark an album
  purchased elsewhere (#150).

### Changed

- **An album's update now has a section of its own, under the panel**, holding
  the sentence saying what differs, the button that takes it and the answers to
  it — with a chip saying how far the change reaches, *Enrichment* or *Identity*
  (#366).

- **A tag that differs from MusicBrainz on every track is now shown with the
  tracks**, in the band beneath the tracklist, with its current value and
  MusicBrainz's (#360).

- **An album with no MusicBrainz release is no longer offered a re-tag** that
  could only fail — the actions section below the panel is the way forward for
  those albums (#150).

- **An album now says when Harmonist last read it from MusicBrainz.**
  **Checked** joins Downloaded, Added and Tagged in the album panel, and the
  button that forces a fresh read sits beside it (#355).

- **An album with nothing to fix says nothing at all** — no MusicBrainz band,
  just a **Checked** date saying when that was established (#352, #358).

- **Background update checks now spread their work evenly across the day**
  rather than asking about a hundred albums in a burst every hour (#349).

### Fixed

- **A track title that differs only in typography no longer reads as a
  retitle** — a curly apostrophe where your files have a straight one now ranks
  **Cosmetic** instead of putting the whole album into the Inbox under
  **Identity** (#379).

- **Re-tagging an album whose release was merged away now leaves you on the
  surviving release's page** (#375).

- **A purchase a sync couldn't finish with is retried on the next sync instead
  of being lost for good** — a pre-order Bandcamp wasn't serving yet, or an
  album deferred by the per-sync download limit. The sync now says so when it
  finishes: *"1 pre-order not released yet — each sync retries them"* (#351).

- **A release country your `preferred_release_countries` setting chose is no
  longer reported as out of date.** Any country the release actually names now
  counts as correct, so those albums leave the **Update available** filter
  (#346).

- **Clearing a MusicBrainz match, or unlinking a Bandcamp purchase, writes one
  Activity entry instead of two** (#342).

- **A tag MusicBrainz holds on only some tracks is now shown on the tracks that
  have it**, instead of being reported as removed from all of them (#374).

- **An album whose only difference is a tag stated under the tracklist now gets
  an update section**, with the **Re-tag from MB** that answers it. That change
  is also counted in the sentence above the tracklist, which used to read *"All
  24 tracks match"* over the top of it (#373).

## [1.13.0] - 2026-09-01

### Added

- **Harmonist can check your library against MusicBrainz in the background**, so
  the **Update available** filter finds albums nobody has opened (#270). It is
  off by default and never writes to your files: turn it on under **Background
  update checks** in Settings, where **Check now** runs a pass immediately
  rather than waiting up to an hour for the next one (#312).
- An album with a MusicBrainz update waiting carries an **Update** badge on its
  Library tile (#293).
- **Harmonist writes the `compilation` flag on Various Artists releases** —
  without it, players in the iTunes lineage shatter a 20-track compilation into
  twenty one-track albums, one per track artist (#323).
- **Harmonist writes `albumartists`**, the album-level artist list Picard writes
  beside `albumartist`, so a collaboration files under both names rather than
  under one composite one (#322).

### Changed

- **An album's tracklist shows the per-track tags that differ, as columns**, so a
  change lands beside the track it belongs to instead of being summarised as
  "1 of 7 tracks" in the box below. A tag that reads the same on every track is
  laid out in a band under the table instead (#309, #328).
- **Artist credits read as the artists they name** — "Rafael Anton Irisarri feat.
  Julia Kent" is two links, in both the tracklist and the Album artist row. The
  separate **Artists** column goes with it, being the same credit unjoined
  (#309, #319).
- **The tracklist's identifier columns start hidden**, behind **Show identifiers**
  at the top right of the Tracks heading, so the readable tags get the width
  (#319, #328).
- **A multi-disc release carries each disc's subtitle, medium and track count on
  its heading**, rather than repeating one value all the way down a column of its
  own — and those headings are legible now, where a lost cascade had been drawing
  them at the size of the column headings beneath (#320).
- **The album page draws one MusicBrainz note instead of two**, in the album panel
  beside **Re-tag**: both summaries, when the release was last read, and **read
  again** (#328).
- **Forget has moved to the far right of the album's actions row**, away from
  Re-tag (#328).
- **A track MusicBrainz lists that you don't have reads "Not in your files"**,
  with a dashed ring beside its number — so a half-ripped disc is a column of
  marks rather than a stack of notices (#326).

### Fixed

- **Every dated M4A album no longer reports an update available forever.**
  Harmonist wrote the original-date tags in a case Picard doesn't use, so it
  could never see its own; it now writes Picard's spelling and clears the tags
  it wrote before (#333).
- **A re-tag no longer deletes MusicBrainz secondary release types**, so an album
  keeps *live*, *remix* or *soundtrack* — and **Navidrome has no other source for
  its album *Type* filter**. Albums tagged by an earlier version will show one
  corrective update (#331).
- **Every label and catalogue number a release names is written**, not just the
  first — and a release whose first label entry carried no catalogue number no
  longer ends up with none at all (#334).
- **A library that predates a newly added tag is no longer flagged wholesale** —
  a missing `albumartists` put every album into *Update available*, and its
  absence is now reported only on a genuine collaboration (#337).
- **A tag MusicBrainz has no value for is shown as a pending removal**, so an
  album can no longer be flagged for an update and then show no reason for it
  (#340).
- **Identifier columns are shown from the start when they are the only thing that
  differs** — the tracklist could say *"11 of 11 tracks differ"* above a table
  with nothing marked (#339).
- **The album page can put a name on the MusicBrainz artist ids credited to a
  track**, not just the ones credited to the release (#309).
- **History rows for Disc subtitle** no longer read as the raw tag name
  `disc_subtitle` (#309).
- **The tracklist's # and Length headings are right-aligned** over their columns
  again (#261).
- **The log no longer warns that a MusicBrainz fetch was slow on every fetch** —
  the threshold sat below what a normal fetch costs on a NAS, drowning out the
  stalls it exists to report (#314).

## [1.12.0] - 2026-08-28

### Added

- The Library has an **Update available** filter, for albums whose MusicBrainz
  release has moved on since they were tagged (#287).
- An album with an update waiting **says what the update is**, under the Tags
  comparison (#291, #297).
- Harmonist **caches the MusicBrainz releases it fetches**, so browsing no longer
  spends a rate-limited request per page (#127). Tune with `cache_ttl_seconds`
  under `[musicbrainz]`.
- Harmonist **rescans your library once an hour**, as a backstop for when the
  file watcher is blind (#151).
- **An album's page re-reads that album from disk before it renders** (#151).
- Harmonist **says in its log when an operation took too long** (#300).
- The startup pass that fills the Update available filter **reports its progress
  in the log**, and paces itself against the machine it is on (#299).

### Changed

- **Re-tagging leaves alone any file it wouldn't change** (#266), so your files
  keep their timestamps.

### Fixed

- **The Tags comparison covers every album tag Harmonist writes** — seventeen,
  where it compared six (#295).
- **The MusicBrainz IDs in that comparison read as the artist and release group
  they name**, and link to MusicBrainz (#298).
- **Album Type and Album Status are now written in Picard's lowercase** (#290).
  Albums Harmonist tagged itself will show one corrective update.
- **A Picard disambiguation comment in an album title no longer reads as a
  mismatch** (#283).
- **Tagging follows a merged MusicBrainz release**, and says so in the album's
  History (#268).
- **Decisions you record about an album — Keep in Library, accepting an
  incomplete album — are no longer erased** by a sync, a recheck, or rejecting a
  suggestion (#263).
- **A split-folder album no longer forgets that its absent disc was video**
  (#263), so it stays Complete.
- **Keeping your existing per-track artwork now appears in the album's own
  History** (#260).
- **A failed action no longer writes a second, blank entry** to the Activity
  feed (#258).
- **An unreadable album is reported once** rather than on every scan (#151).

## [1.11.0] - 2026-08-24

### Added

- The **Format** row on an album's page now says what the format actually is,
  not just its name (#130) — "ALAC · 44.1 kHz · 16 bit", "MP3 · 44.1 kHz ·
  320 kbps CBR" — so you can see whether a download is the quality you paid for.
- **Re-download an album from Bandcamp** (#132) — for upgrading MP3s to FLAC, or
  picking up tracks the artist has added to a release since you bought it. The
  button is on the album's own page; your current files are zipped to the top of
  your music folder first, as `Artist — Album (archived 2026-08-24).zip`, and the
  replacement is tagged as the same MusicBrainz release the old copy had.

### Changed

- An album's own page now states how much of the release is on disk — "10 of 11
  tracks on disk", under the MusicBrainz and Bandcamp badges — and names the
  shortfall when it's a whole disc: "Disc 2 of 2 is missing" (#227, #245).
- Accepting an incomplete album is now a checkbox beside that badge — **Don't
  warn me about this** — rather than a button in the action row, so it shows
  whether the album is accepted instead of making you read that backwards off a
  button's label (#227, #245).
- Video tracks are now marked with a video-camera icon instead of a play
  triangle, which looked like a button you could press (#249).
- The Library no longer repeats itself above the grid: the `LIBRARY · N done`
  heading and its **Refresh** button are gone, since the tab above already names
  and counts the Library and the grid refreshes itself after every scan, action
  and sync. **Show N per page** has moved down beside the pager, where you reach
  for it after reading a page (#217).

### Fixed

- AAC files now say **AAC** in an album's Format row instead of **MP4** (#254),
  so the row tells you at a glance whether an `.m4a` album is the lossless
  download or the lossy one.
- Re-tagging an album whose MusicBrainz release has since gained tracks no
  longer fails with a stack trace (#252). It offers **Re-tag as incomplete** —
  press it and your files take the release's current tags; nothing is written
  unless you do.

## [1.10.2] - 2026-08-22

### Fixed

- Your files are now paired with MusicBrainz tracks by the per-track id they
  carry, so an album stays on its own tracks after MusicBrainz renumbers or
  reorders the release's discs (#232).
- Re-tagging an album that's missing tracks no longer picks a file's track by
  comparing durations, which could write another track's title and ids (#232).
- An album whose only missing discs are video can be re-tagged again, instead
  of refusing with "16 audio files but MB release has 69 tracks" (#235, #237).
- Re-tagging no longer resets parts of an album's record — a surrendered album
  stays surrendered, and one accepted as incomplete stays accepted (#239).
- An album page now lists the video files on disk, marked as video, instead of
  reporting a part-ripped DVD as a disc you don't have at all (#226).
- The History panel's per-track lines now number tracks from 1, matching the
  files and the tracklist above them (#240).

## [1.10.1] - 2026-08-21

### Fixed

- A re-tag done in Picard is now noticed for real — 1.10.0 announced this, but
  outside the tests it never fired once (#230).
- An album whose MusicBrainz release has been deleted now shows your files' own
  tags and tracklist, which is what you'd search on to find the replacement
  release (#228).
- A MusicBrainz fetch that fails now says so in both the Tags and Tracks
  sections, instead of leaving Tracks looking like it's still working (#228).

## [1.10.0] - 2026-08-21

### Added

- A release you keep in several folders — `Album/CD1` + `Album/CD2`, a box set
  filed disc by disc — is now recognised as one album, wherever those folders
  are. Nothing on disk moves (#16, #197, #198).
- A multi-disc album's tracks are grouped by disc, named where MusicBrainz names
  them. A disc you don't have at all is reported once instead of track by track
  (#216).
- An album that's incomplete *on purpose* can be accepted as finished:
  **No more tracks to get** takes it out of the Library's Incomplete list
  without pretending the tracks are there (#196).

### Fixed

- Albums adopted from an existing library can now be found with the Library's
  **Incomplete** filter — the expected track count now comes from your files'
  own tags, so it works without contacting MusicBrainz (#187, #195).
- A MusicBrainz release that's been deleted now says so plainly instead of
  reporting a raw "HTTP Error 404", and offers to send the album back to Needs
  MBID (#194, #210).
- An album whose files describe a different release from the one it's matched to
  now says so on its page (#204).
- A re-tag done in Picard that keeps the release but corrects everything under
  it — disc numbers, titles — is now noticed and recorded (#220).
- Re-tagging no longer strips the disc subtitle Picard wrote; Harmonist now
  writes it too (#218).
- A CD+DVD release with everything ripped no longer reports its video tracks as
  missing (#193).
- An album missing only video discs — the bonus DVD you never ripped — is no
  longer reported as incomplete. The absent discs are still listed on its page
  (#206).

## [1.9.0] - 2026-08-19

### Added

- The Library can be searched by artist or album title, matching loosely enough
  to forgive case, accents and punctuation. The search rides in the URL and
  narrows the filters alongside it, so "the albums with no artwork by Aphex Twin"
  is a link you can share (#180).

### Changed

- The README is now the pitch alone; running and using Harmonist are documented
  in `docs/` — a new `usage.md` guide, plus `installation.md` and
  `deployment.md` (#178).

### Fixed

- Artist sort and Album artist sort no longer run a collaboration's artists
  together — "zakè & rhubiqs" was tagged as "zakèrhubiqs". Re-tag an affected
  album to correct it (#183).
- An album's history no longer shows one track's value as though the whole album
  got it. A field that changed differently on each track — Recording and Release
  track always do — now reads "38 different values", with the values themselves
  under "Show which tracks" (#185).

## [1.8.0] - 2026-08-18

### Added

- Any tagging in an album's History can now be undone: "Undo tag changes" puts
  back the values the files carried before it, leaving alone — and naming — any
  field you've changed since (#157).
  - Undoing the tagging that linked an album to MusicBrainz now unlinks it too,
    so it moves to Needs MBID with its release kept as a one-click suggestion
    (#158).
- The Library can be filtered to the albums that are finished but not right —
  Incomplete, Partially tagged, or No artwork — each with a count, and the
  filter rides in the URL so a filtered view is a link you can share (#174).

### Changed

- The album page's tag comparison is now its own Tags section, a peer of Tracks
  and History, so the actions no longer sit below a long field list (#160).
- When your own tracks disagree about a tag, the album page now says what is
  wrong — "missing on 1 track" rather than "6 of 7" — and clicking it lists the
  tracks (#164).
- An album's History no longer prefixes a newly added tag with "— →", and the
  longest field labels no longer wrap onto a second line (#159).

### Fixed

- An album whose files don't all carry the MusicBrainz id now says so on its own
  page, beside the Re-tag from MB button that fixes it (#175).
- "All N fields match MusicBrainz" no longer counts Genre and Comment, which have
  no MusicBrainz counterpart — an album with 7 comparable fields said 9 (#164).
- Marking a MusicBrainz match as wrong now clears the track count that came with
  it, instead of describing a release the album is no longer linked to (#166).
- Demo mode's album awaiting confirmation now starts untagged, like a real one,
  so the tagging and undo flows can be tried end to end (#168).
- Resetting demo mode now clears the per-field tagging detail along with
  everything else (#165).

## [1.7.0] - 2026-08-16

### Added

- An album's History now shows what each tagging changed, field by field, with
  how far each change reached and a per-track breakdown behind a disclosure — and
  a re-tag that changed nothing says nothing (#86).
- Artwork that a re-tag overwrites is now kept, and can be put back from the
  Artwork row in an album's History, within a 500 MB store (#131).

### Fixed

- Re-tagging an MP3 or M4A now removes Harmonist's tags that the new release
  doesn't carry, instead of leaving the wrong release's values behind (#149).
- The Media field (CD, Vinyl, …) now reads back correctly from MP3 files, which
  had made every MP3 album show Media as missing on the album page (#149).

## [1.6.0] - 2026-08-10

### Added

- The Library is now paged: Previous/Next replace Load more, and the page rides
  in the URL, so Back, a bookmark and returning from an album all land you where
  you left off (#139).
- A "Show N per page" control offering 20, 40 or 60 albums, remembered between
  visits; the default is now 20, down from 30 (#144).
- The album page's tracklist compares every track against MusicBrainz — title,
  artist, number and length — and flags tracks that are missing, unreadable, or
  absent from MusicBrainz (#135).

### Fixed

- A track numbered by vinyl side (`A1`, `B2`) no longer breaks the album page on
  FLAC, Ogg and Opus files (#137).
- MusicBrainz error messages are escaped before being shown, so angle brackets
  in an upstream error render as text rather than as markup (#142).

## [1.5.0] - 2026-08-09

### Added

- The album page compares your tags against MusicBrainz field by field, showing
  only what differs — with small changes marked inside the value, and a count
  when your own tracks disagree (#106).

- Albums Harmonist has never touched are recorded the first time it sees them,
  so an album you already owned has a start to its history rather than beginning
  at whatever first wrote a sidecar (#107).

### Changed

- "Technical detail" is now a "Show details" checkbox, and the records it
  reveals sit under the entry that caused them instead of being interleaved —
  one big action no longer fills the page (#123).
- The album page's history has the same "Show details" toggle, on by default
  (#123).
- Clicking an album in the Library opens its own page instead of a dialog, so
  every album has an address you can share, bookmark and go back from — the
  dialog is gone (#129).

### Fixed

- An audio file Harmonist can't read now counts as a missing track rather than
  an untagged one, so a corrupted file shows up as damage to find instead of
  quietly making a tagged album look untagged (#112).
- Re-tagging an album you'd confirmed as incomplete no longer fails (#133).
- Inbox cards show the album's path relative to your music library, like the
  rest of the UI, instead of in full (#121).
- The Activity feed no longer greys itself out every couple of seconds, and an
  unchanged feed is no longer re-sent — on a large library that was 154 KB every
  2 seconds (#118).
- An entry's "what changed" shows the first 20 records rather than all of them;
  the count still reports the true total (#118).
- An album with no sidecar keeps the same id across restarts, so what Harmonist
  records about it stays attached to it (#114).
- Demo downloads are recorded in the audit log like real ones, so a demo album's
  history no longer begins mid-story (#107).

## [1.4.0] - 2026-08-04

### Added

- Albums now have their own page at `/album/<id>`, with the full tracklist and
  everything Harmonist has recorded about them — including from before the album
  was last re-identified (#103).
- Clicking a library tile still opens a summary; it answers "is this the right
  release?" and links through to the page for the tracklist and actions (#103).

### Fixed

- A history store Harmonist can't read now says so, instead of showing an empty
  Activity feed and "Nothing recorded for this album yet" (#104).
- A broken history store no longer reports that an album doesn't exist (#104).
- A sidecar that can't be read is no longer skipped in silence during a sync,
  where it could offer an album you already own as a new download (#104).
- A sidecar that can't be read is no longer overwritten during a sync (#104).
- "Erased N sidecar(s)" no longer counts sidecars it failed to delete (#104).
- Failures that used to be invisible — a dropped activity or audit record, an
  unreadable ignores file, a Restore that did nothing — are now logged (#104).
- The sync options popover no longer opens over a disabled Sync button, where
  its "Sync with these options" started a sync anyway (#110).
- Syncing is refused while the first library scan is still running (#110).
- Sync Bandcamp is disabled on the Settings page, where it would have read
  settings you're partway through changing (#108).

## [1.3.0] - 2026-08-03

### Fixed

- Starting a sync writes one Activity entry instead of two, and says whether it's
  link-only or full; a reconcile with nothing to do stays quiet (#101).
- Demo mode no longer says an album has no matching Bandcamp purchase before
  you've synced (#87).
- The header status message no longer flickers (#93).
- The Activity tab no longer flickers while it's open (#91).

### Added

- Activity entries expand to show exactly what Harmonist changed on disk (#84).
- Tagging, erasing sidecars, surrendering an album and saving cover art are now
  recorded in the audit log (#88).
- The Activity feed pages back through older history, with a "Technical detail"
  toggle for the raw audit records (#14).
- Downloads, purchase links and possible mis-tags now name and link their album,
  like the rest of the feed (#97).
- Audit records show paths relative to your music library rather than in full
  (#98).

## [1.2.0] - 2026-08-02

### Upgrading

- **Nothing to do** about `ignores.txt` — existing entries keep working. Choices
  made before this release sit below the file's separator line, so they won't
  appear in the new "Won't download" list; move a line above the separator if you
  want it listed. **Don't delete the file:** albums you've downloaded are
  recognised from their sidecars, but a "Don't download" choice exists nowhere
  else, and removing it lets the purchase download again.

### Added

- Settings lists the purchases you told Harmonist not to download, with a Restore
  button — an ignore is no longer a one-way door (#19).
- Activity entries written by a sync or auto-reconcile now name and link their
  album too (#75).

### Fixed

- "Don't download" is recorded in the user section of `ignores.txt`, so the
  choice can't be mistaken for an already-downloaded album or lost mid-sync (#77).
- Deciding the same purchase twice no longer duplicates a line in `ignores.txt`
  (#79).
- Demo mode no longer writes to your real `ignores.txt` (#77).

## [1.1.0] - 2026-07-31

### Added

- Activity entries name their album and link to it, at a URL you can bookmark or
  share (#65).
- The activity feed and audit records persist across restarts, in a SQLite store
  in the config dir (#33).

### Fixed

- Links to an album keep working after Harmonist re-identifies it — tagging it,
  or correcting its MusicBrainz match (#33).
- The "that album isn't in your library any more" notice can be dismissed, and no
  longer reappears on refresh (#71).
- Demo mode no longer writes into your real activity history, or logs a start-up
  error opening the activity database (#69).
- A store URL is recognised only when its *host* is the store's domain, so a
  lookalike like `notbandcamp.com` is no longer accepted (#63).
- Shutting down mid-reconcile no longer logs a spurious "Event loop is closed"
  error (#52).
- Linking a potential download from the "Verify album" dialog now actually links
  it; modals use the native `<dialog>` element (#53).
- "Move to Library" no longer flickers the inbox (#11).

## [1.0.1] - 2026-07-28

### Added

- The library "verify tagging" view now flags tracks whose on-disk title differs
  from MusicBrainz: the header reports the count instead of claiming "exact match",
  and the differing rows are highlighted.
- You can now correct a wrong MusicBrainz match on a Library album — a pencil beside
  the MusicBrainz badge (in the album detail) sends it back to Needs MBID so you can
  pick the right release and re-tag. Your files keep their tags until you do.

### Changed

- The disk-vs-MusicBrainz length Δ column now shows whole seconds, and a
  within-tolerance difference is muted (the lengths are effectively the same) while
  an over-tolerance difference stays highlighted.
- The ambiguous "Wrong match" button in the album detail is gone. Correcting a wrong
  MusicBrainz release is now a pencil beside the MusicBrainz badge (see Added). The
  Bandcamp link-removal controls (the old "Wrong match" and "Unlink") are temporarily
  removed until a Library album can be re-linked to a purchase.

### Fixed

- Album-detail actions that close the modal now actually perform their action.
  Previously the modal closed before the request could fire, so the control did
  nothing.
- Manual "Re-tag from MB" now shows a progress spinner while it runs and refreshes
  the album details view when it finishes, so the disk-vs-MusicBrainz comparison
  reflects the just-written tags without reopening the album.
- Re-tagging from MusicBrainz now writes the per-release track title, not the
  underlying recording title. Track titles edited on a release (e.g. cleaning up a
  featured-artist credit) are picked up on re-tag instead of silently keeping the
  old name.

## [1.0.0] - 2026-07-10

- Initial release.
