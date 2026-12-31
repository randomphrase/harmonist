# Troubleshooting

Problems, grouped by where you'd notice them. Each one says what's going on and
what to do. For the ideas behind the answers, see
[how Harmonist works](how-it-works.md).

- **Running Harmonist:** [not writable](#startup-fails-with-not-writable-by-this-process) ·
  [Synology permissions](#synology-the-user-is-right-but-it-still-cant-write) ·
  [artwork cache migration](#startup-fails-with-artwork-cache-migration) ·
  [download format](#startup-fails-with-bandcampdownload_format) ·
  [Docker address or port](#docker-cannot-listen-or-the-published-port-doesnt-work) ·
  [invalid host header](#the-browser-shows-invalid-host-header) ·
  [page controls failed to load](#page-controls-failed-to-load) ·
  [502 Bad Gateway](#502-bad-gateway-during-startup) ·
  [Tailscale PAM](#tailscale-pam-refuses-access) ·
  [changes not showing](#changes-to-my-files-dont-show-up) ·
  [memory use](#memory-use-looks-high) ·
  [going back a version](#i-want-to-go-back-to-an-older-version)
- **Matching:** [stuck in the Inbox](#an-album-is-stuck-in-new-or-needs-mbid) ·
  [suggested but not tagged](#harmonist-suggested-a-release-but-didnt-tag-it) ·
  [Inconsistent](#an-album-is-marked-inconsistent) ·
  [wrong release](#an-album-is-matched-to-the-wrong-release) ·
  [release deleted](#the-release-was-deleted-from-musicbrainz) ·
  [tracks paired wrongly](#files-are-paired-with-the-wrong-tracks)
- **Bandcamp:** [sync fails](#sync-failed) ·
  [sync says items failed](#a-sync-says-items-failed) ·
  [first sync downloaded nothing](#my-first-sync-didnt-download-anything) ·
  [purchase never arrived](#a-purchase-never-downloaded) ·
  [download blocked](#a-download-is-blocked-by-a-destination-conflict) ·
  [not bought on Bandcamp](#an-album-in-needs-linking-wasnt-bought-on-bandcamp) ·
  [no purchase found](#no-purchase-found) ·
  [better format or missing tracks](#i-want-a-better-format-or-tracks-the-artist-added-later)
- **Library:** [Incomplete](#an-album-says-incomplete-but-i-have-every-track) ·
  [wrong origin](#an-albums-origin-is-wrong) ·
  [release has more tracks](#applying-an-update-says-the-release-has-more-tracks-than-my-files) ·
  [unwanted update](#i-dont-want-an-update-harmonist-is-offering) ·
  [ignored updates unavailable](#activity-says-ignored-updates-could-not-be-read) ·
  [update-check status unavailable](#settings-says-update-check-status-unavailable) ·
  [everything has an update](#almost-every-album-shows-update-available) ·
  [composer disappeared](#a-composer-disappeared-after-an-update) ·
  [artwork in Plex/Navidrome](#plex-or-navidrome-shows-no-cover-or-the-wrong-one) ·
  [audio checks](#acoustid-cant-check-an-album) ·
  [audio decoding errors](#the-inbox-reports-audio-decoding-errors) ·
  [track lengths](#track-lengths-dont-match-musicbrainz) ·
  [Mixed formats](#an-album-is-listed-under-mixed-formats-only) ·
  [artist listed twice](#an-artist-is-listed-twice-once-as-not-identified) ·
  [NFO can't be filled in](#an-artist-nfo-cant-be-filled-in)
- **Undoing things:** [undo a change](#undo-a-change) ·
  [undo refused](#undo-is-refused-or-missing) ·
  [remove Harmonist](#remove-harmonist-completely)

## Running Harmonist

### Startup fails with "not writable by this process"

Harmonist checks at startup that it can write to both your music folder and its
config folder, and stops if it can't. The message names the folder and the user
the container runs as.

Set `user:` in your compose file to the folder's owner (`id -u` and `id -g`
print yours), or give that user write access to the folder:

```bash
sudo chown -R 1000:1000 /path/to/music /path/to/config
```

Then restart the container.

### Synology: the user is right but it still can't write

Docker's `user:` sets the user and its main group only, not any other groups
it belongs to. If your shared folder grants write access through another group
(such as `administrators`) or a DSM permission, the container is refused even
with the right user ID.

In DSM, give **Authenticated Users** (or the `users` group) **Read/Write** on
both shared folders, applied to all subfolders.

### Startup fails with "Artwork cache migration"

An upgrade moves downloaded images from `artwork/caa` to `caa-cache` in the
config folder. It stops if both paths exist, the old cache is a symlink or file,
or the directory cannot be renamed; neither store is deleted or merged.

Stop Harmonist and inspect the two paths named in the error. If the destination
already exists, move it aside before restarting so the old cache can move intact.
For a symlink or separate mount, move its cached images to `caa-cache` and
remove the old cache link or mount point while Harmonist is stopped. Correct any
permission error, then restart. Leave the backup files directly inside `artwork`
in place: those are what makes artwork Undo possible.

### Startup fails with "bandcamp.download_format"

The configured download format isn't one Harmonist can tag. Bandcamp's `wav` and
`aiff` downloads can't be read, so albums downloaded that way never appear in the
Inbox or Library. Older versions offered both on the Settings page, so the
value may have been saved there.

Set `download_format` in the `[bandcamp]` section of `harmonist.toml` in the
config folder, or `HARMONIST_DOWNLOAD_FORMAT`, to one of the formats the error
lists, such as `flac`, and restart.

### Docker cannot listen or the published port doesn't work

Check [server settings](configuration.md#server) and the `HARMONIST_HOST` and
`HARMONIST_PORT` environment overrides. An address must belong to the
container. The browser hostname belongs in `allowed_hosts`.

On a Docker bridge, leave `host` at `0.0.0.0` so published ports can reach
Harmonist. A container listening on `127.0.0.1` can pass its own health
check while unreachable from the host. Match the last number in the
Compose port mapping to the container port. For example, `"9000:8000"`
publishes port 9000 on the host while Harmonist listens on 8000.

### The browser shows "Invalid host header"

You've restricted `allowed_hosts` and are visiting Harmonist under a name
that isn't in the list. Add the hostname you use (without the port) to
`allowed_hosts`, or `HARMONIST_ALLOWED_HOSTS`, and restart. See
[security](security.md#limiting-the-hostnames-it-answers-to).

### Page controls failed to load

Harmonist normally retries once when you open a page and HTMX fails to start.
If the error persists, check the browser’s Network panel for
`/static/vendor/htmx.min.js` and the Console for script errors.

Look for `Browser reported HTMX failure` in the server log. `reason=script`
means HTMX was unavailable and `reason=startup` means it was present but
didn’t start. `action=reload` marks an automatic retry and `action=error`
means the page showed the error. If the browser reports an exception in
HTMX, the warning includes its message and any available JavaScript stack
trace. A failed download may have neither, and a dropped connection can
prevent the report from reaching the server.

### 502 Bad Gateway during startup

Check the **latest** startup in the container log. An earlier error may
still be visible after a successful restart.

- **Stopped.** Start Harmonist. The connector can be online while the
  application is stopped.
- **Starting or restarting.** Wait for `Application startup complete.`
  Then reload the page. The Docker image queues connections while Harmonist
  loads, but a request before the container begins listening or between
  restarts can still get a 502.
- **Repeated configuration errors.** Stop the container. For
  `Unclosed array`, check the reported file, line and column. Compare
  the quotes and brackets with the [complete example](security.md#verifying-the-owner).
  For `Tailscale PAM requires one exact service hostname`, check that
  `[server]` contains exactly one hostname and no wildcard, port or scheme.
  Check `HARMONIST_ALLOWED_HOSTS` too. Save the corrected file and start again.
- **Running.** Open `/healthz` on the same HTTPS hostname in your browser.
  A healthy container only proves the internal health check worked.
  If the browser still gets a 502, check the
  connector log and the [upstream address, port and scheme](security.md#setting-up-the-service).
  In a separate container on a bridge, `127.0.0.1` points back to the
  connector itself. Check [Harmonist's address and port](#docker-cannot-listen-or-the-published-port-doesnt-work)
  on the bridge too.

### Tailscale PAM refuses access

If the library opens without a setup page, check **Settings → Server →
Authentication mode**. If it says `tailscale_pam`, setup is complete.
If it says `none`, check the config folder mounted at `/config`, the exact
lowercase names `[server]` and `[auth]`, and any container environment
overrides. A section named `[Auth]` is ignored.

After **Library owner saved**, one shutdown is expected. Look for
`Tailscale PAM owner verification enabled` on the next start. If a downloaded
file still says `tailscale_pam_setup`, check the newest copy. Browsers often
keep earlier downloads. Avoid uploading an old copy over the saved owner.

If setup cannot save the owner, check that Harmonist can create files
in the config folder and replace `harmonist.toml`. In Docker, mount the
whole folder at `/config`. After a save attempt Harmonist stops. Start it
if your NAS hasn't already, then open the service's home page again.
If setup keeps returning after a successful save, check that the same
config folder persists across restarts.

Open the service's HTTPS URL again to renew an expired login. If the page
loads but saving fails with an Origin or Referer mismatch, set the PAM
service's Host header to the browser hostname. Check that the same name is
in `server.allowed_hosts`.

For a 401 from Harmonist, check the server clock and whether another proxy
rewrites the signed host, path, query or headers. After a key rotation, retry
after 30 seconds. For “Library owner required”, check the signed subject and
service name against the [verified owner setup](security.md#verifying-the-owner).
Matching email addresses alone don't grant access.

For “PAM verification unavailable.” or “Identity verification unavailable”,
check the Harmonist log and outbound HTTPS access to `signing.border0.io`.
Verification resumes automatically when keys are available again.

### Changes to my files don't show up

Harmonist notices file changes straight away only when the music folder is on a
**local disk**. Over a network share (NFS or SMB), it can't see them, and picks
them up in its hourly rescan instead.

To see a change now, open the album's page: it always re-reads the album's
folder. Reloading the Inbox also rescans.

### Memory use looks high

Compare `/debug/memory` before a bulk update, during it and once the library is
idle. `rss_mb` is the RAM the server process occupies now. `peak_rss_mb` is
the most it has occupied since startup. `swap_mb` shows swapped-out memory.
A `null` reading means the operating system didn't provide that figure.

On Linux, `container` reports the memory group that includes Harmonist. It may
also include other processes. Compare readings taken at the same time, in
decimal MB. If the group can't be read, `container` is `null`.

- **Start with `container.current_mb`** for the whole group, including cached
  files. `peak_mb` is its high-water mark and `limit_mb` is the group's own
  limit, or `null` if unlimited or unavailable. Swap is reported separately.
- **Compare `file_cache_mb` with `anon_mb` and `kernel_mb`.** Reading a library
  can grow the filesystem cache while the application's own allocations
  stay steady. The cache includes shared memory and temporary files in RAM
  (`shmem_mb`). Process RSS can overlap these figures, so don't add it to them.
- **Compare `working_set_mb` with [`docker stats`](https://docs.docker.com/reference/cli/docker/container/stats/).**
  Both subtract inactive file pages (`inactive_file_mb`) from total usage.
  Active file pages (`active_file_mb`) still count. A large working set alone
  doesn't show how much RAM Harmonist holds.

`artists_in_snapshot` counts artist pages and `nfo_profiles` counts readable
artist files. `nfos_with_biography` counts files containing text at the last
scan. Harmonist keeps a digest for comparison and reads the text when needed.
`nfo_cache_entries` can be higher than the file count because the cache can
include earlier versions of a file.

### I want to go back to an older version

**Back to 1.35.0:** name that version in your compose file, as
`ghcr.io/randomphrase/harmonist:1.35.0`, and start it. The history stays,
including what the newer version recorded. If you're on 1.36.0, start a later
version once first: 1.36.0 leaves its database in a form 1.35.0 can't open.

**Back to 1.36.0** isn't possible with your history, as it can't open a database
a later version has used. Use 1.35.0, or the latest version, instead.

**Back to anything older** needs a copy of the database. A version that can't
open the current one logs `newer than this build supports` and starts with an
empty history, which it forgets when it stops. Before an upgrade that would
cause this, Harmonist (from 1.36.1) keeps a copy in the config folder, named
like `activity.db.schema-13`. To use it:

1. Stop Harmonist.
2. In the config folder, move `activity.db` somewhere else, along with
   `activity.db-wal` and `activity.db-shm` if they're there.
3. Rename the copy to `activity.db`, and start the older version.

The copy has nothing recorded since the upgrade, so those changes can't be
undone from History. Delete it once you're sure you won't be going back.

## Matching

### An album is stuck in New or Needs MBID

Harmonist couldn't find the release on its own. On the album's card:

1. **Search** by **Name**, **Barcode** or **Store URL**. Barcode and Store URL
   can only be used when your files carry one.
2. If you know the release, find it on [MusicBrainz](https://musicbrainz.org),
   choose **By MBID** and paste its URL or MBID.
3. If a search finds nothing, **Open in Harmony** appears. It helps you add the
   release to MusicBrainz from its store page. Once it's saved there, press
   **Search** again.

![An album card with "Find release:" options By name, By barcode (greyed out),
Store URL (selected) and By MBID, showing the album's Bandcamp URL and a Search
button. Below, the release the store URL is linked from, marked "Store URL
matches", with a Review button.](images/release-search.png)

### Harmonist suggested a release but didn't tag it

Harmonist only tags on its own when a match is exact. A suggestion means it's
likely but not certain: often track lengths differ by a few seconds, or the
track count doesn't match.

**Review** it: check the side-by-side tracklist and **Tag changes**, then
**Confirm suggestion**, or **Dismiss suggestion** if it's wrong. Closing the
review decides nothing. Another release can be searched for right beside the
suggestion, and reviewed the same way; nothing is written until a review is
confirmed.

### An album's discs show up as separate albums

Folders that carry no MusicBrainz tags can't be told apart from two copies of the
same disc, so each is adopted on its own until a release joins them.

Find the release for one disc. In its review, the other disc's rows read
**Missing on disk**: choose the other folder from **Fill disc N from another
folder**, check the tracklist, then **Confirm suggestion**. If exactly one
unmatched folder fits the missing disc, it's filled in already, and the Inbox
shows it only there. Once both folders are tagged they're one album.

### An album is marked Inconsistent

The files in one folder disagree about which album they belong to, usually
because two albums share a folder. Harmonist won't guess which files are which.

Move each album into its own folder
([Picard](https://picard.musicbrainz.org) can help), then reload the Inbox.

### An album is matched to the wrong release

On the album's page, click the **pencil** beside the MB release link. The album
goes back to **Needs MBID**, with the release picker on the same page. Choose a
release from its group, search, or paste a release URL or MBID, then review and
confirm it. Your files keep their current tags until confirmation. **Cancel**
returns to the choices; **Revert to Previous** puts back the match without
rewriting the files.

If the album is in the Library's **Possible release mismatch** filter, its page
explains why and lists the likely alternatives. See
[when the match might be wrong](how-it-works.md#when-the-match-might-be-wrong).

### The release was deleted from MusicBrainz

MusicBrainz editors sometimes delete a release, usually because it duplicated
another. The album's page says so:

![The album page banner: "This release is gone from MusicBrainz — it was
deleted there, usually because it was a duplicate. Your files are untouched and
still carry its tags, but Harmonist can't compare them against anything or
re-tag them until the album points at a release that exists." A Find a new
release button sits to its right.](images/release-gone.png)

Press **Find a new release** to send the album back to **Needs MBID**. A
**Store URL** search usually finds the replacement straight away. Until then,
your files keep their tags.

### Files are paired with the wrong tracks

When track numbers are missing, or the release's tracklist has changed, Harmonist
may not know which file is which track. The album shows **Tracks unassigned**,
or its update says **Track assignments need review**.

Click the pencil beside **Tracks** on the album's page (**Edit track
assignments**) and use the arrows to move files into place, then **Apply
assignments**. Files left opposite a gap keep their own title and numbering,
and take the album's tags from the release.

![The Track assignments editor: files on disk on the left, MusicBrainz tracks
on the right, each row with up and down arrows. Below are Apply assignments,
Reset and Cancel buttons.](images/track-assignments.png)

## Bandcamp

### Sync failed

A sync that can't log in to Bandcamp usually means your cookies have expired.
Export a fresh `cookies.txt` from a browser signed in to Bandcamp, then in
**Settings → Bandcamp**, click **Reconfigure** and paste it.

The exact error is in the **Activity** tab and the container's log.

### A sync says items failed

The rest of the sync still ran. The entry in the **Activity** tab gives the
first reason, and the container's log lists every item. A full disk or a folder
Harmonist can't write to is fixed on your side; a Bandcamp error often clears by
itself. The next sync tries those items again, so there's nothing to re-queue.

### My first sync didn't download anything

That's deliberate. While any album is in **Needs Linking**, a sync only links
your purchases to albums you already have. Once none are left, the next sync
downloads new purchases. See [Bandcamp sync](how-it-works.md#bandcamp-sync).

### A purchase never downloaded

Check, in order:

1. **The Inbox.** A purchase Harmonist couldn't confidently match is waiting
   as a **potential download**. Choose **Download**.
2. **The download limit.** Each sync downloads up to **Max downloads per sync**
   (Settings, default 5). The rest come in later syncs. If it's `0`, downloads
   are paused.
3. **Settings → Bandcamp → Won't download.** If you set it aside, **Restore** it and sync.
4. **`ignores.txt`** in your config folder. It lists every purchase Harmonist
   considers downloaded, one per line: an ID, then `#` and the album's name.
   Delete **that one line** and sync again. Don't empty the file, or Harmonist
   will download your whole collection again.

### A download is blocked by a destination conflict

The folder named in Activity already contains files, and Harmonist cannot
confirm that they belong to the purchase it was about to download. Two Bandcamp
purchases can produce the same folder name, even when their page URLs differ.
An unreadable sidecar or Bandcamp marker also blocks the download.

Inspect the named folder. If it is a different album or edition, move the whole
folder to a distinct name, keeping its sidecar and any Bandcamp marker inside.
Then choose **Download** for the waiting purchase in the Inbox. If the existing
files are the purchase you wanted, use **Match to an existing album** instead.
For a read error, correct the reported filesystem problem before retrying.

Do not remove the ownership marker to force a download: an unmarked folder
containing files is also protected. Harmonist leaves the files untouched and
keeps the purchase available for a later sync.

### An album in Needs Linking wasn't bought on Bandcamp

Click the **×** beside the album's Bandcamp link to mark it purchased
elsewhere. The album and files stay; only the Bandcamp link is removed.

### "No purchase found"

A full sync looked through your whole Bandcamp collection and couldn't find this
album, so it moved it back to **Needs MBID** with a note. If you bought it
somewhere else, press **Move to Library**.

### I want a better format, or tracks the artist added later

On the album's page, click **Re-download**. Harmonist zips your current copy into
the top of your music folder (`Artist — Album (archived <date>).zip`), then
downloads the album again in the format set in Settings. The new copy keeps the
same MusicBrainz match. The zip is yours to keep or delete once you're happy.

Re-download only appears for albums linked to a single Bandcamp purchase, and
not while a sync is running.

## Library

### AcoustID can't check an album

Checks are available on matched albums with a [personal key](configuration.md#acoustid).
If AcoustID rejects a lookup, check your personal key in Settings. If the
server overrides Harmonist's application key, check that override too.
If the service is busy, wait before trying again.

A timeout or an invalid response means the lookup failed. Neither says
anything about the condition of the audio. Background checks retry failed
files after a day unless Harmonist has confirmed a playback gap. In that
case, automatic checks resume when a scan detects a changed or replaced
file. You can retry manually from the album at any time.

A fingerprinting failure happens on the server, before the lookup. Tags
can be readable even when the audio decoder fails. An empty fingerprint
can mean there was too little audio to analyse. A decoding error alone
doesn't establish that the file is damaged.

If Harmonist **couldn’t check for playback gaps**, the follow-up inspection
failed. Retry the audio check on the album. If it keeps failing, check the
server log for `Could not locate audio gaps` and compare playback with
another copy.

If a saved failure has no detail, check the audio again. For the decoder's
own diagnostic, run `fpcalc -json "/path/to/track.m4a" >/dev/null` in the
Harmonist container, using the file's path inside the container. This leaves
the errors visible and discards the fingerprint. For a permissions error,
check the server's access to the file. For invalid audio data, compare
playback with a known good copy or try decoding the file with another tool.

A [missing match](how-it-works.md#checking-audio-with-acoustid) means the
lookup succeeded.

### The Inbox reports audio decoding errors

Start playback a few seconds before each listed time. If the track skips
or clicks, compare it with another copy. A fresh download or rip can replace
damaged audio. Rewriting tags cannot repair it. The times come from the
[audio integrity check](how-it-works.md#audio-integrity) and can differ
slightly from your player’s clock.

To find an album again after muting a warning, choose **Audio → Decoding
errors only** in the Library. You can restore the warning on the album page.

### A song has no lyrics results

If **Find lyrics** skips a file, check that its MusicBrainz
album ID matches the release and its release track ID belongs to just one
file on the album. A recording ID alone can refer to several tracks.
Unmatched files still show their local lyrics.

Check the title and track artist in the file’s tags. Both are needed for an
[LRCLIB search](design/external-services.md#lrclib). A successful search
can return no results, or only a plain-text version. A song marked
instrumental has no words to preview in that record.

Harmonist skips invalid entries in a results list and keeps searching the
rest of the album. **Activity** and the album’s history show
search, preview and verification failures. The server log can identify a
malformed field without printing the lyrics.

If a manual search finds a timed version missing from the Inbox, check
whether background LRCLIB checks and **Timing** review are enabled.
A background check needs the same words, including punctuation and case,
in exactly one embedded copy. A neighbouring lyrics file also prevents
a suggestion. Large libraries can take several passes. A failed check
keeps its previous answer and becomes eligible to retry after a day.

If LRCLIB is busy or unavailable, wait before searching the album again.
Earlier results stay visible. A failed preview pauses automatic loading
until you retry it or start a new search.

If applying lyrics reports that it couldn’t save sources or preferences
after writing the files, the embedded lyrics are already in place. Check
that Harmonist can write the album’s sidecar. To record a missing source
link, undo the change in album History and apply the lyrics again.
Reapplying identical lyrics skips the write.

### A player doesn’t show newly embedded lyrics

Check the track’s embedded source and timing on the album page. A player may
prefer a neighbouring `.lrc` or `.elrc` file, or display timing cues as text.
Harmonist only writes embedded text. It leaves any neighbouring file alone.
A server that indexes tags may need to rescan the track.

If a version has changed on LRCLIB since preview, search again to review the new
words or timing. If the file has multiple embedded versions or a native ID3
synced frame, Harmonist can’t tell which one to replace. Those files can be
edited separately in a tag editor.

### An album's Origin is wrong

Tags can outlive the audio they described. A CD rip may carry an Amazon purchase
comment inherited when it replaced an MP3 in iTunes, for example.

Use **Change origin** beside Origin on the album page, select the source of the
current audio, and save. The original tags stay intact, and mismatch and
contribution checks use your choice. Choose **Automatic detection** to remove
the override. If folders grouped into one album have conflicting choices, a new
choice applies to all of them.

### An album says Incomplete but I have every track

**Incomplete** compares your files with the track count written into their own
tags. The album's page names what's missing: *10 of 11 tracks on disk*, or
*Disc 2 of 2 is missing*, and marks each missing track *Not in your files*.

- **You have a different edition**, such as the standard album matched to the
  deluxe release. Use the pencil beside the MB release link to pick the right
  one. See [wrong release](#an-album-is-matched-to-the-wrong-release).
- **You deliberately didn't rip everything**, such as a hidden track. Tick
  **Don't warn me about this** beside the badge. The album leaves the Incomplete
  filter but still shows *N of M*, in grey.

A video disc you never ripped doesn't count against an album.

A hidden pregap appears as **track 0** and counts toward the total, as in
Picard. Its row says *Not in your files* when there is no separate file for it.
Some rips join that audio to track 1. When the combined lengths fit, **Edit track
assignments** offers **Track 1 includes the pregap** beside the timing evidence.
**Apply assignments** saves that choice for this album; **Cancel** leaves it alone.
The pregap then counts toward completeness without changing the /total tags.
Untick it in the same editor to reverse the decision. A changed rip needs a new
decision. Re-tagging cannot split the audio; **Don't warn me about this** remains
available for other intentional incomplete layouts.

### Applying an update says the release has more tracks than my files

Someone has added tracks to the release on MusicBrainz since you tagged it, and
Harmonist won't quietly tag a short album as the full one. It shows both
numbers.

- If the artist really added tracks, **Re-download** from Bandcamp gets them.
- Otherwise, press **Re-tag as incomplete**. Your files get the new tags and the
  album is listed as incomplete.

### I don't want an update Harmonist is offering

Harmonist applies what MusicBrainz says, so if the update is wrong, the fix is
to [edit the release](how-it-works.md#musicbrainz-is-the-source-of-truth).
The album's page links to it.

Meanwhile, tick **Ignore until MusicBrainz changes** to take the album off the
**Tag updates** list. It returns when the release next changes, usually
when your edit is accepted. Nothing is written either way.

An update labelled **Settings** didn't come from MusicBrainz: it brings the album
into line with a setting under **Settings → Tagging**. For example, with
**Album title** set to **Title only**, an album titled
*Obreel (expanded edition)* is offered *Obreel*; and with **Standardize artist
names** at its default, a single credited to *Florence and the Machine* is
offered *Florence + the Machine*. To keep the other spelling, change the setting; the update disappears
from every album it affects.

### Activity says ignored updates could not be read

Automatic and bulk album Apply stop before writing if they cannot read the
Ignore bookmarks in `activity.db`. Treating an unreadable bookmark as absent
could apply an update you chose to leave alone.

Check the server log for the database error and whether the configured config
directory is accessible. Once the database is readable, automatic Apply can
proceed on its next pass, or you can retry the Inbox selection. Library listings
remain available and may include ignored updates while that read is failing.

### Settings says update-check status unavailable

The check's stored timestamps could not be read from `activity.db`, so the
number of recently checked albums is unknown. Settings remains usable, and
the status line retries automatically every minute.

Check the server log for the database error and whether the configured config
directory is accessible. This message describes the local history read; it
does not establish whether MusicBrainz is reachable.

### Almost every album shows Update available

This follows an upgrade that adds tags Harmonist writes, such as the composer
and work credits. Every album whose release has them is offered them, as an
**Enrichment** update. To take them:

- one album at a time, with **Apply updates** on its page;
- several at once, by including **Enrichment** in the **Inbox** column of
  **When a tag update is found** under Settings, then selecting them in the
  Inbox;
- or in the background, by setting the **Apply** column to **Enrichment**.

The upgrade also fetches every release again, so the list grows over the
following days rather than appearing at once.

### A composer disappeared after an update

The composer came from somewhere other than MusicBrainz, such as a store
download or a CD-rip database. MusicBrainz credits composers on *works*, and
the recording isn't linked to one, so there's no composer to write. Linking the
recording to its work on MusicBrainz brings the composer back, for every
library. Meanwhile, [Undo](#undo-a-change) restores the old one, and
**Ignore until MusicBrainz changes** keeps the update off the list.

### An artist's former name is replaced although the setting keeps former names

Harmonist recognizes a former name by the end date on the artist's alias in
MusicBrainz. An alias marked as ended without a date looks current, so the
credit is standardized; Picard, which reads the flag directly, keeps it. Adding
the end date to the alias on MusicBrainz corrects both.

### Almost every album shows an artwork Addition

The **Create cover.jpg in album folders** setting is probably on. It makes every album
without a `cover.jpg` and with artwork available count as having an artwork update. Set it back to **Never** in
**Settings → Tagging**. Without the file, Plex and Navidrome use the artwork
embedded in your files, so most albums don't need it.

### The log says a background artwork check failed

The warning names the release, explains what went wrong and gives the
minimum wait before the next background check. An HTTP 500 means the Cover
Art Archive returned a server error. A connection failure can happen before
the archive answers at all. Either can delay discovery of new artwork.
These checks leave your music files alone, so the failures stay out of
Activity.

Harmonist retries automatically, increasing the delay between failed attempts
up to an hour. It logs the first successful check afterwards, which may be for
a different release. An album's Artwork section keeps the previous answer
and its date if the archive doesn't respond. For a persistent problem, include
the warning lines, their times and any accompanying traceback in your report.

### Plex or Navidrome shows no cover, or the wrong one

Open the album's **Artwork** section. It shows every image the album carries,
embedded in each track and as `cover.jpg` (see [artwork](how-it-works.md#artwork)).
The usual causes:

- **No image anywhere.** The Library's **Artwork → No artwork** filter lists these. The
  album's page offers the Cover Art Archive's image, if there is one.
- **Embedded and `cover.jpg` disagree.** Your player is reading the one you
  don't want. Select the row, choose the image you want for it, then
  **Apply artwork**.
- **Some tracks have no image.** Applying updates fills them from the album's
  artwork.
- **An image is over the [image size limit](how-it-works.md#artwork).**
  Navidrome won't read it, and keeps showing whatever it had before, so the
  cover can come and go. The Library's **Artwork → Oversize artwork** filter
  lists albums carrying one, and the album's Artwork section marks it "over
  image size limit". Its After Apply says "will be reduced to fit": **Apply
  artwork** writes it again at a size Navidrome reads, and Undo puts the
  original back.

Your player may cache artwork; refresh the album's metadata there afterwards.

### Track lengths don't match MusicBrainz

Nothing to fix in Harmonist; tags don't store lengths. Either your files are a
different master from the one on MusicBrainz, or MusicBrainz's lengths are wrong
and can be corrected there.

### An album is listed under Mixed formats only

The album mixes codecs, such as one MP3 among FLAC files. On the album's page,
the track list has a **Format** column showing which tracks differ. Replace
those files yourself, or Re-download the album from Bandcamp.

### An artist is listed twice, once as Not identified

An `artist.nfo` without a MusicBrainz artist ID, or an empty one, describes no
artist yet, so it's listed on its own beside the artist its folder's albums
credit. Harmonist reads the ID only from `<musicbrainzartistid>`, so a file
from Kodi or MediaElch, which write it as `<musicBrainzArtistID>`, counts as
having none.

Its Inbox card, and its **Not identified** entry, list any artists its folder's
albums credit under **From contained albums**; press **Identify** beside the
right one. Otherwise, find the artist by name, or by MBID with the artist's
MusicBrainz address, then press **Identify** beside it.
Harmonist writes the ID and the other fields MusicBrainz has into the file,
beside any element Kodi wrote. The file then belongs to that artist, and the
second entry goes.

### An artist NFO can't be filled in

**Identify** says why above the list of artists, and nothing is written:

- **"The file has more than one `<name>`"**, or another field: Harmonist won't
  guess which one to keep. Remove the extra one and press **Identify** again.
- **"`<name>` holds other elements"**: a field Harmonist fills in has elements
  or a comment inside it, which writing a value would lose. Move them out and
  press **Identify** again.
- **"The file has just changed"**: something else wrote to it at that moment.
  Press **Identify** again.
- **"Nothing was written: Could not write …"**: Harmonist can't write to that
  folder. See [not writable by this process](#startup-fails-with-not-writable-by-this-process).

### An identified artist has no biography

A biography is only filled in where the file has none, and only from the
Wikipedia article MusicBrainz leads to. The artist's Biography row, in Artist
info, says which of these happened when MusicBrainz was last read (**MB
checked**):

- **"MusicBrainz links no Wikidata item"**: the artist's MusicBrainz page has
  no Wikidata relationship, or more than one. **Add link on MB** opens the
  artist's edit page there. Once it has exactly one,
  the ↻ beside **MB checked** fills the biography in, and the artist's next
  read offers it as an update.
- **"No Wikipedia article in en"**: the Wikidata item has no article in any of
  the [biography languages](configuration.md#artists). After adding a language,
  the ↻ tries that Wikipedia too.
- **"Wikipedia couldn't be reached"**: Wikidata or Wikipedia didn't answer. The
  ↻ tries again.
- **"None"**, with **MB checked** saying *not yet*: the artist was identified
  before Harmonist kept what MusicBrainz said. The ↻ reads it.

A file that already has a `<biography>`, even one written by Kodi or Jellyfin,
keeps it. To have Wikipedia's instead, empty that element and press the ↻.

### An artist update offers to replace the biography

MusicBrainz now links the artist to a different Wikidata item from the one
Harmonist's biography was taken from, so the text in the file may describe
someone else. The update shows the file's text above the new item's article.
**Apply updates** writes the new one, and its History entry has an **Undo**.
If the new link is the mistake, the correction belongs on MusicBrainz; once
it's put back, the update goes away when the artist is next read.

Only a biography Harmonist wrote, and that's still exactly as written, is
offered for replacement. One written before Harmonist recorded which item it
came from stays as it is; to have the new item's instead, empty the
`<biography>` element and press the ↻ beside **MB checked**.

### An identified artist has no image

An image is only filled in where the NFO's folder has none, from fanart.tv or
else the image Wikidata gives the artist. The Image row, beside the artist's
MusicBrainz link, says which of these happened:

- **"Queued for retrieval, usually within a day"**, and **Image queued** on
  the Artists page: images are retrieved in the background, two artists every
  ten minutes, so a few hundred NFOs created together take longer than a day.
  **Image queued** in that page's Artwork filter says how many are waiting. To
  have one now, press the ↻ beside **MB checked**.
- **"None fetched, since cover.jpg is here"** (or another name): the folder
  already has a picture some player reads as the artist's, though Harmonist's
  page doesn't show it. To have an `artist.jpg` beside it, choose one in the
  page's **Image** section. To have one fetched instead, rename or remove that
  file and press the ↻ beside **MB checked**.
- **"None fetched, since the NFO names thumb.jpg"**: the NFO's `<thumb>` names
  a local file, and that is the artist's picture as far as the NFO is concerned.
  Empty the `<thumb>` element and press the ↻.
- **"None on fanart.tv or Wikimedia Commons"**: fanart.tv has no thumbnail for
  the artist's MBID, and their Wikidata item has no image, or more than one of
  equal rank. The page's **Image** section offers all of those to choose from, and
  links to the artist on fanart.tv, where one can be added. With MusicBrainz
  background updates on, both are checked again
  each week, and the row says when. The ↻ checks now. A new fanart.tv
  image is visible to Harmonist a week after it's approved, or two days with a
  [personal key](configuration.md#artists).
- **"None on fanart.tv, and MusicBrainz links no Wikidata item"**: as above,
  and Commons can't be looked in without the link. **Add link on MB**, on the
  Biography row, opens the artist's edit page.
- **"fanart.tv couldn't be reached"** or **"Wikimedia Commons couldn't be
  reached"**: the service didn't answer, or answered something unusable. The ↻
  tries again now. Where the row says **Queued to try again**, the background
  does too. A failure
  at fanart.tv doesn't fall back on Commons, since the image fanart.tv has would
  then never be filled in.
- **"None"**: no lookup is planned. Either Harmonist's image was undone or
  deleted, or another program made the NFO and MusicBrainz background updates
  are off. The ↻ looks one up.

### Navidrome misses an artist's biography even though the NFO is there

Check the NFO plugin's library root or subpath. The next folder down must
match the [album artist's credited name](how-it-works.md#artist-folder-names-in-navidrome).
Compare the characters in **Folder name mismatch**. A dash or an accent can
look identical in two different spellings.

Harmonist needs a complete scan, one credited spelling and one artist folder
whose albums all credit that artist, including albums in the Inbox. Check
for conflicting or unidentified NFOs and for anything already at the new
name, even an empty folder. Some spellings can't be used safely on shared
disks, including `R.E.M.` with its final dot and `Hunter/Game` with a slash.
After a rename, let Navidrome scan the move before retagging.

### Navidrome misses artist artwork Harmonist shows

Compare the [artist artwork search](how-it-works.md#artist-artwork-in-navidrome)
with Navidrome’s `ArtistArtPriority` and `ArtistImageFolder`. If they differ,
set the [lookup order and image folder](configuration.md#navidrome) in Harmonist
and restart it. Check the album-artist credits and the paths in the finding.
For local artist artwork, the folder name needn’t match the artist’s spelling.
Check for a file such as `artist.jpg` or `artist.png` in the search path.
Even one album left outside the artist folder can keep the search above
the file. Check all albums marked **Disrupts artist artwork** together.
A joint album never supplies an artist folder.

If a move is unavailable, check that each album occupies one folder, the
destination belongs to the same artist and all folders are on the same
filesystem. An existing destination blocks the move even when empty.
If the folders have changed since the page loaded, refresh it to see the current paths.

For **Ambiguous artwork**, check the MusicBrainz IDs in the NFOs and which
files the paths point to. If Navidrome can reach the file but shows
something else, check for uploaded or cached artist artwork.

### Kodi or Jellyfin doesn't show the artist picture

Harmonist writes `artist.jpg`, which Navidrome and Plex read. Kodi reads
`folder.jpg` or `thumb.jpg` in the artist's folder, and Jellyfin `folder.jpg` or
`poster.jpg`. Copy `artist.jpg` to one of those names; Harmonist treats it as the
folder's picture from then on.

### Navidrome shows an artist's biography as one block of text

Navidrome reads a biography as HTML and turns its line breaks into spaces, so
paragraphs written as plain text run together. A biography Harmonist fills in is
written as HTML and keeps its paragraphs. One the file already had, from Kodi,
Jellyfin or a person, is plain text, and Harmonist leaves it as it is. To have
Wikipedia's instead, empty the `<biography>` element and press the ↻ beside
**MB checked**. Navidrome reads the file again when it next refreshes the
artist's information.

## Undoing things

### Undo a change

Open the album's page and expand **History**.

- **Undo tag changes** on a tagging entry puts the previous tag values back.
- Artwork changes have their own **Undo**, separate from tags. It restores an
  image Harmonist replaced, or removes one it added.

![A History entry, "Updated tags from MusicBrainz", with an Undo tag changes
button. Beneath it: "Date 2024 → 2024-01-01".](images/history-undo.png)

Undoing the tagging that first matched an album also unmatches it. The album
returns to **Needs MBID** with that release as a suggestion.

### Undo is refused or missing

- **A field you've changed since** (in Picard, or by a later Harmonist update) is
  left alone, and the result names it.
- **A file has been renamed or removed** and can't be identified. Undo refuses
  before writing anything.
- **No artwork Undo** means Harmonist no longer has the old image. It prioritises
  each album's last five changes when its 1 GB store fills up. See
  [configuration](configuration.md#artwork_store).
- **No Undo NFO changes** on an artist's History entry means the file has gone,
  every field that write changed has changed again or is back already, or the
  file [can't be written](#an-artist-nfo-cant-be-filled-in) as it stands. After
  its folder is renamed, Harmonist finds the file by the artist's MusicBrainz ID,
  so it can also mean that several NFOs have that ID, or that part of the library
  couldn't be read.
- **No Undo NFO creation** means the file has gone or can't be told apart in the
  same way, or anything in it has changed since Harmonist created it. Delete the
  file by hand if it isn't wanted.
- **No Undo folder rename** means Harmonist can no longer safely reverse that
  move. Check that the same folder is still there, its albums still credit
  the artist and the old name is free. Only the latest rename can be undone.

### Remove Harmonist completely

Your files stay tagged and Picard-compatible. Only the sidecars are
Harmonist's.

1. In **Settings → Maintenance**, click **Erase sidecars**. This deletes every
   `.harmonist.json` and nothing else.
2. **Stop Harmonist straight away** (`docker compose down`). Don't reload the
   Inbox first: that rescans and recreates the sidecars from your tags.
3. Delete the config folder if you don't want its history or your Bandcamp
   cookies.
