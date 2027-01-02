# Configuration

Most settings can be changed on the **Settings** page, which saves them and
applies them straight away. This page is the full list, for anyone managing
Harmonist from a config file or environment variables.

Harmonist reads `harmonist.toml` from its config folder (`/config` in Docker,
otherwise `~/.config/harmonist/`) when it starts. Environment variables override
the file with one exception for [PAM setup mode](#auth). Section names and
keys are case-sensitive. For example, `[Auth]` is ignored. A syntax error
in the file stops startup before environment overrides apply.

## `[paths]`

| Key | Env | Default | |
|---|---|---|---|
| `music_dir` | `HARMONIST_MUSIC_DIR` | `/music` in Docker | Your music library, as an absolute path. |
| | `HARMONIST_CONFIG_DIR` | `/config` in Docker | Where `harmonist.toml`, the Bandcamp cookies, `ignores.txt`, the activity history and kept artwork live. |

Needs a restart.

## `[bandcamp]`

| Key | Env | Default | |
|---|---|---|---|
| `download_format` | `HARMONIST_DOWNLOAD_FORMAT` | `"flac"` | Format to download: `flac`, `alac`, `mp3-320`, `mp3-v0`, `aac-hi` or `vorbis`. |
| `max_downloads_per_sync` | `HARMONIST_MAX_DOWNLOADS_PER_SYNC` | `5` | New purchases downloaded per sync; the rest wait for the next one. `0` pauses downloads. |
| `cookies_file` | | `cookies.txt` in the config folder | Your Bandcamp login cookies, in Netscape `cookies.txt` format. |
| `ignores_file` | | `ignores.txt` in the config folder | Bandcamp purchases Harmonist won't download. |

The first two are on the Settings page. Bandcamp's `wav` and `aiff` downloads can't be
tagged, so Harmonist doesn't offer them and won't start with either configured
([troubleshooting](troubleshooting.md#startup-fails-with-bandcampdownload_format)).

## `[musicbrainz]`

| Key | Env | Default | |
|---|---|---|---|
| `user_agent` | | `"Harmonist/1.x ( … )"` | Identifies you to MusicBrainz, in the form `Name/Version ( your-email )`. On the Settings page. |
| `cache_ttl_seconds` | | `3600` | How long a release or artist fetched from MusicBrainz is reused before asking again. Album and artist pages each have a refresh button to ask now. |

## `[cover_art]`

| Key | Env | Default | |
|---|---|---|---|
| `cache_ttl_seconds` | | `604800` (a week) | How long a Cover Art Archive answer is reused. Each album's page has a refresh button. |
| `image_cache_max_bytes` | | `1073741824` (1 GB) | Disk space for the archive's images, kept under `caa-cache` in the config folder so album pages can show them. The least recently viewed go first, and any that are dropped are downloaded again when needed, so the folder is safe to delete. `0` keeps none, and album pages then can't show or offer the archive's images. |

An older `artwork/caa` cache moves to `caa-cache` automatically at startup,
preserving its images; artwork backups stay in `artwork`.

## `[artwork_store]`

Copies of album artwork and artist images Harmonist has replaced, kept in
`artwork` in the config folder so you can undo the change.

| Key | Env | Default | |
|---|---|---|---|
| `keep_per_album` | | `5` | Recent changes per album, and per artist, prioritised when the store is full. |
| `max_bytes` | | `1073741824` (1 GB) | Total size limit; backups outside those recent changes go first, then the oldest remaining copies if necessary. `0` keeps nothing, and Harmonist then won't replace any artwork or artist image, since it couldn't undo it. |

## `[tagging]`

| Key | Env | Default | |
|---|---|---|---|
| `folder_cover` | `HARMONIST_TAGGING_FOLDER_COVER` | `"never"` | `"if_missing"` creates a `cover.jpg` for albums without one. An existing cover is still offered a better image either way, and you can always choose an image for a missing one on the album's page. |
| `transforms` | `HARMONIST_TAGGING_TRANSFORMS` | `[]` | `"album_disambiguation"` adds MusicBrainz's release disambiguation to the album title, as Picard can: *Selected Ambient Works Volume II (expanded edition)*. Alternatively, `"album_disambiguation_if_needed"` adds it only when the library contains another distinct release in the same release group. These two rules cannot be combined. |
| `standardize_artist_names` | `HARMONIST_TAGGING_STANDARDIZE_ARTIST_NAMES` | `"variations"` | Picard's option of the same name. `"none"` writes each artist as credited on the release (*Florence and the Machine* on *Dog Days Are Over*); `"variations"` writes the artist's own name (*Florence + the Machine*) unless the credit is a name they used to go by (*Mos Def* stays *Mos Def*); `"all"` writes the artist's own name always (*Yasiin Bey*). |
| `always_standardize_multivalue_artist` | `HARMONIST_TAGGING_ALWAYS_STANDARDIZE_MULTIVALUE_ARTIST` | `false` | Picard's option of the same name: the `artists` and `albumartists` lists, which players group by, carry each artist's own name whatever `standardize_artist_names` does to the displayed credit. |

All four are on the Settings page under **Tagging**. Each spelling setting applies to
albums already in the library as well as new ones: an album whose tags don't
follow it, whichever way it's set, shows as having an update available, and
nothing is written until it's applied.

Conditional disambiguation follows library membership: adding, removing or
rematching an album can offer Settings updates for other albums in its group.
Multiple copies of the same release do not trigger it. The rule uses each
release's own comment; missing or identical comments can leave titles identical.

## `[gardener]`

| Key | Env | Default | |
|---|---|---|---|
| `level` | `HARMONIST_GARDENER_LEVEL` | `"off"` | `"review"` checks tags and identified artist NFOs against MusicBrainz, and artwork against the Cover Art Archive, in the background and reports updates. It never writes to music files. This is **On** for MusicBrainz under **Settings → Services → Background updates**. |
| `review_from` | `HARMONIST_GARDENER_REVIEW_FROM` | `"structure"` | The lowest significance whose updates wait in the Inbox: `settings`, `cosmetic`, `enrichment`, `identity`, `structure`, or `none`. Each level includes those after it in that list. On the Settings page as the **Inbox** column of **When a tag update is found**. |
| `apply_up_to` | `HARMONIST_GARDENER_APPLY_UP_TO` | `"none"` | The highest significance whose updates are written without review: `settings`, `cosmetic`, `enrichment`, `identity`, or `none`. Each level includes those before it in that list; `structure` is refused. Wins over `review_from` where the two overlap. On the Settings page as the **Apply** column of **When a tag update is found**. |
| `activity_from` | `HARMONIST_GARDENER_ACTIVITY_FROM` | `"cosmetic"` | The lowest significance whose newly found updates are added to Activity Log: `settings`, `cosmetic`, `enrichment`, `identity`, `structure`, or `none`. Each level includes those after it in that list. Independent of `review_from`. An applied update is always logged, as its write. On the Settings page as the **Log** column of **When a tag update is found**. |
| `artwork_review_from` | `HARMONIST_GARDENER_ARTWORK_REVIEW_FROM` | `"none"` | The least an artwork update must do to wait in the Inbox: `addition` (additions and replacements), `replacement`, or `none`. An update that both adds and replaces counts as a replacement. Albums with **Better artwork wanted** wait in the Inbox regardless. On the Settings page as the **Inbox** column of **When an artwork update is found**. |
| `artwork_apply_up_to` | `HARMONIST_GARDENER_ARTWORK_APPLY_UP_TO` | `"none"` | `addition` writes artwork additions without review: an image for a track or folder that has none. `replacement` is refused, and an update that would also replace anything is never applied. Wins over `artwork_review_from` where the two overlap. On the Settings page as the **Apply** column of **When an artwork update is found**. |
| `artwork_activity_from` | `HARMONIST_GARDENER_ARTWORK_ACTIVITY_FROM` | `"addition"` | The least a newly found artwork update must do to be added to Activity Log: `addition` (additions and replacements), `replacement`, or `none`. Independent of `artwork_review_from`. Albums with **Better artwork wanted** are logged regardless, and an applied addition always is, as its write. On the Settings page as the **Log** column of **When an artwork update is found**. |
| `lyrics_background` | `HARMONIST_GARDENER_LYRICS_BACKGROUND` | `false` | Background checks send eligible track titles and artists to [LRCLIB](design/external-services.md#lrclib) to find better timing for existing lyrics. Independent of MusicBrainz checks and local duplicate cleanup. |
| `lyrics_review_from` | `HARMONIST_GARDENER_LYRICS_REVIEW_FROM` | `"cleanup"` | `cleanup` sends both duplicate removals and available timing upgrades to the Inbox. `timing` sends only timing upgrades. With `none` both remain available in the Library. |
| `lyrics_apply_up_to` | `HARMONIST_GARDENER_LYRICS_APPLY_UP_TO` | `"none"` | `cleanup` automatically removes an embedded `XXX` copy identical to exactly one language-specific copy on the same MP3. Takes precedence over `lyrics_review_from` for cleanup. Timing upgrades always require approval. |
| `lyrics_activity_from` | `HARMONIST_GARDENER_LYRICS_ACTIVITY_FROM` | `"cleanup"` | `cleanup` logs new [duplicate lyrics](how-it-works.md#lyrics) findings after the initial scan and new timing upgrades. `timing` logs only new timing upgrades. With `none` only the outcomes of actions are logged. |
| `artist_review_from` | `HARMONIST_GARDENER_ARTIST_REVIEW_FROM` | as `review_from` | The lowest significance whose updates to identified artist NFOs wait in the Inbox: `cosmetic`, `enrichment`, `identity`, or `none`. Each level includes those after it in that list. Follows `review_from` until set. On the Settings page as the **Inbox** column of **When an artist update is found**. |
| `artist_apply_up_to` | `HARMONIST_GARDENER_ARTIST_APPLY_UP_TO` | `"none"` | The highest significance whose updates to artist NFOs are written without review: `cosmetic`, `enrichment`, `identity`, or `none`. Each level includes those before it in that list. Wins over `artist_review_from` where the two overlap. Whatever it's set to, an artist merged into another on MusicBrainz has their ID updated, and a biography that would replace one Harmonist wrote waits in the Inbox. On the Settings page as the **Apply** column of **When an artist update is found**. |
| `artist_activity_from` | `HARMONIST_GARDENER_ARTIST_ACTIVITY_FROM` | as `activity_from` | The lowest significance whose newly found updates to artist NFOs are added to Activity Log: `cosmetic`, `enrichment`, `identity`, or `none`. Each level includes those after it in that list. Follows `activity_from` until set. An applied update is always logged, as its write. On the Settings page as the **Log** column of **When an artist update is found**. |
| `findability_review` | `HARMONIST_GARDENER_FINDABILITY_REVIEW` | `[]` | Local [Navidrome folder fixes](how-it-works.md#the-inbox) to review in the Inbox. `"artist-folder"` offers artist folder renames for NFOs. `"album-move"` offers album moves for artist artwork. Either or both can be enabled, even with background checks off. The environment variable takes a comma-separated list. Folder changes always need approval. |

## `[library]`

| Key | Env | Default | |
|---|---|---|---|
| `watch_settle_seconds` | `HARMONIST_WATCH_SETTLE_SECONDS` | `5` | After files change, how long to wait for quiet before rescanning. Only applies on a local disk; network shares are rescanned hourly. |

## `[artists]`

| Key | Env | Default | |
|---|---|---|---|
| `biography_languages` | `HARMONIST_ARTISTS_BIOGRAPHY_LANGUAGES` | `["en"]` | The Wikipedias an artist NFO's biography comes from, by language code, most wanted first: `["pt", "en"]` takes the Portuguese article, or the English one where there's no Portuguese. The env var is comma-separated. |
| `fanart_tv_personal_key` | `HARMONIST_ARTISTS_FANART_TV_PERSONAL_KEY` | `""` | Your own [fanart.tv API key](https://fanart.tv/get-an-api-key/), optional. Without it, a picture reaches Harmonist a week after fanart.tv approves it; with it, after two days, and at once for a fanart.tv VIP member. It's sent only to fanart.tv. On the Settings page under **Services**. |
| `inbox_without_nfo` | `HARMONIST_ARTISTS_INBOX_WITHOUT_NFO` | `false` | Lists in the Inbox each artist who has no NFO and a folder of their own name, so their NFOs can be created several at once. An artist left out with **Don't offer in the Inbox**, or **Don't create automatically**, on their page stays out until it's unticked there. On the Settings page as the **Inbox** column of **When an artist has no NFO**. |
| `create_nfos` | `HARMONIST_ARTISTS_CREATE_NFOS` | `false` | Creates those artists' NFOs without asking, whether or not background checks are on. Artists left out are skipped. One whose NFO Harmonist created before and has since been undone or deleted waits in the Inbox instead, as does one whose NFO can't be written. Wins over `inbox_without_nfo`. On the Settings page as the **Apply** column of **When an artist has no NFO**. |
| `log_without_nfo` | `HARMONIST_ARTISTS_LOG_WITHOUT_NFO` | `false` | Adds an artist newly found without an NFO, after the initial scan, to Activity Log. Independent of `inbox_without_nfo`. A created NFO is always logged. On the Settings page as the **Log** column of **When an artist has no NFO**. |

## `[navidrome]`

These settings describe [how Navidrome looks for artist artwork](how-it-works.md#artist-artwork-in-navidrome).
Harmonist uses them for the local check only. Changes take effect after a restart.

| Key | Env | Default | |
|---|---|---|---|
| `artist_art_priority` | `HARMONIST_NAVIDROME_ARTIST_ART_PRIORITY` | `["artist.*", "album/artist.*", "external"]` | The order in Navidrome’s `ArtistArtPriority`. Accepts these three entries and `"image-folder"`. The environment variable is comma-separated. External lookups are skipped. |
| `artist_image_folder` | `HARMONIST_NAVIDROME_ARTIST_IMAGE_FOLDER` | Unset | Navidrome’s `ArtistImageFolder`, relative to `music_dir`. Required when the priority includes `"image-folder"` and unused otherwise. |

For example, these settings give artist artwork in `ArtistImages` priority
over files beside the albums.

```toml
[navidrome]
artist_image_folder = "ArtistImages"
artist_art_priority = ["image-folder", "artist.*", "album/artist.*", "external"]
```

## `[acoustid]`

[Audio inspection](how-it-works.md#checking-audio-with-acoustid) is optional.
Harmonist includes its application key. The owner's personal key enables
manual checks. It can be set under **Services** in Settings, in the configuration
file or through the environment. Checking matched albums automatically
is a separate choice under **Background updates** in **Services**.
Anyone with access to Settings can read the personal key, including one
supplied through the environment. Clearing the field and saving disables
checks and switches off background checking. Values supplied by the
environment take effect again on restart.

| Key | Env | Default | |
|---|---|---|---|
| `user_key` | `HARMONIST_ACOUSTID_USER_KEY` | `""` | The owner's [personal key](https://acoustid.org/api-key). |
| `background` | `HARMONIST_ACOUSTID_BACKGROUND` | `false` | Check matched files in small batches while idle. Requires a personal key. |
| `app_key` | `HARMONIST_ACOUSTID_APP_KEY` | `""` | Optional [application key](https://acoustid.org/new-application) for forks. An empty value uses Harmonist's built-in key. |

The Docker image includes Chromaprint's `fpcalc`. A standalone installation
needs `fpcalc` on the server's PATH for this feature. The colour strips also
use the shared library `libchromaprint`, included in the image. Audio checks
still work without the shared library if the standalone `fpcalc` runs.

## `[server]`

| Key | Env | Default | |
|---|---|---|---|
| `host` | `HARMONIST_HOST` | `127.0.0.1` (`0.0.0.0` in Docker) | Address to listen on. The Docker image accepts an IPv4 address or `localhost` (`127.0.0.1`). |
| `port` | `HARMONIST_PORT` | `8000` | Port to listen on, from 1 to 65535. |
| `allowed_hosts` | `HARMONIST_ALLOWED_HOSTS` | `["*"]` | Hostnames Harmonist answers to. The env var is comma-separated. See [security](security.md#limiting-the-hostnames-it-answers-to). |

In Docker, `host` and `port` control where Harmonist listens **inside the
container**. Changes take effect on restart. The health check uses the
running address and port, so the container needs a writable `/tmp`.

With bridge networking, setting `host` to `127.0.0.1` limits access to the
container itself. To publish only on the Docker host's loopback interface,
the default `0.0.0.0` inside the container works with a Compose port mapping
of `"127.0.0.1:8000:8000"`. The last number is the container port.

When running Uvicorn directly, its `--host` and `--port` options control the listener.

## `[auth]`

| Key | Env | Default | |
|---|---|---|---|
| `mode` | `HARMONIST_AUTH_MODE` | unset | `"none"`, `"basic"`, `"tailscale_pam"` or `"tailscale_pam_setup"`. When unset, `enabled` selects Basic auth or no authentication. |
| `pam_owner_subject` | `HARMONIST_AUTH_PAM_OWNER_SUBJECT` | unset | The owner's signed subject for the single exact hostname in `server.allowed_hosts`. Setup fills this in automatically. Required in `tailscale_pam` mode. |
| `enabled` | `HARMONIST_AUTH_ENABLED` | `false` | Turns on the built-in password. Conflicts with an explicit mode other than `"basic"` when true. |
| `username` | `HARMONIST_AUTH_USERNAME` | | |
| `password_hash` | `HARMONIST_AUTH_PASSWORD_HASH` | | See [security](security.md#built-in-password) to generate it. |

Both PAM modes require one exact hostname in `[server]`, for example
`allowed_hosts = ["music-example.border0.io"]`. Both refuse Basic
credentials. Only `tailscale_pam` accepts an owner subject. Unknown keys
in `[auth]` stop startup.

With an owner-only grant, [one-time setup](security.md#verifying-the-owner)
starts with `mode = "tailscale_pam_setup"` and no subject. The same setup
can be requested through the environment.

```dotenv
HARMONIST_ALLOWED_HOSTS=music-example.border0.io
HARMONIST_AUTH_MODE=tailscale_pam_setup
```

Both methods need a writable config folder. On first verified sign-in,
Harmonist writes `pam_owner_subject` and changes `mode` to `"tailscale_pam"`
in `harmonist.toml` before stopping. The saved owner takes precedence over
`HARMONIST_AUTH_MODE=tailscale_pam_setup`. Losing the config file with that
variable still set puts Harmonist back into setup mode.

If the owner's verified `X-Auth-Subject` for this service is already known,
`mode = "tailscale_pam"` and `pam_owner_subject` can be set directly.

Needs a restart.

## Other

| Key | Env | Default | |
|---|---|---|---|
| `log_level` | `HARMONIST_LOG_LEVEL` | `"info"` | `debug`, `info`, `warning` or `error`. On the Settings page. |
| `demo_mode` | `HARMONIST_DEMO_MODE` | `false` | Runs the sample library with simulated services. Your music folder is never touched. |
| | `TZ` | UTC in Docker; the system's zone elsewhere | The timezone Activity, History and other times are shown in, as a name such as `Europe/London`. Stored times are UTC whatever it says. An unknown name is reported at startup and leaves times in UTC. |

## Example

```toml
[bandcamp]
download_format = "flac"
max_downloads_per_sync = 10

[musicbrainz]
user_agent = "Harmonist/1.x ( you@example.com )"

[gardener]
level = "review"

[server]
allowed_hosts = ["harmonist.example.com"]
```
