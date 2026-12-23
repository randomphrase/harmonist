# Harmonist

**A self-hosted music librarian that keeps your collection's metadata current
with [MusicBrainz](https://musicbrainz.org/), letting you automate small updates
and review substantial changes.**

- [Keep your tags current](docs/how-it-works.md#keeping-tags-up-to-date)
  with background checks for MusicBrainz updates.
- [Automate cosmetic fixes and review substantial changes](docs/how-it-works.md#keeping-tags-up-to-date):
  you choose which significance levels to apply automatically. Tracklist changes
  always need review.
- [Tag all your music](docs/how-it-works.md#musicbrainz-is-the-source-of-truth),
  from CD rips to store downloads, with Picard-compatible metadata.
- [Distinguish editions in your library](docs/configuration.md#tagging) by adding
  MusicBrainz disambiguation to album titles only when you own multiple releases
  from the same release group.
- [Keep your own folders and formats](docs/how-it-works.md#what-harmonist-changes-and-what-it-never-touches):
  FLAC, MP3, AAC, ALAC, Ogg Vorbis or Opus.
- [Check audio integrity](docs/how-it-works.md#audio-integrity) to see which
  tracks may be damaged and where to listen for skips or clicks.
- [Link your albums to MusicBrainz](docs/getting-started.md#matching-whats-in-the-inbox)
  by store link, barcode or CD disc ID.
- [Fill missing covers and upgrade your artwork](docs/how-it-works.md#artwork)
  from your files and the Cover Art Archive.
- [Fill in artist biographies, pictures and related data](docs/how-it-works.md#artists-and-local-metadata) from MusicBrainz, Wikipedia and fanart.tv.
- [Satisfy your inner perfectionist](docs/how-it-works.md#the-library)
  with focused library filters that find the gaps in your collection.
- [Embed lyrics](docs/how-it-works.md#lyrics) from LRCLIB with line or word
  timing when available.
- [Undo tag, artwork, lyrics and artist changes](docs/how-it-works.md#undo-and-history),
  seeing exactly what changed.
- [Give back to MusicBrainz](docs/how-it-works.md#giving-back-to-musicbrainz)
  where your collection can improve the metadata everyone shares.
- [Download and tag your Bandcamp purchases](docs/how-it-works.md#bandcamp-sync),
  re-downloading to upgrade audio quality or pick up new tracks.

Manage everything from your browser, with an **Inbox** for albums and artists
that need attention, a **Library** and an **Artists** page to browse your
collection, and an **Activity** feed to see what's changed.

## Demo

**Keep your library current.** Preview a MusicBrainz tag update, apply it,
and undo it from the album’s history.

https://github.com/user-attachments/assets/f1365e7e-829a-490f-b769-4a8f7cbaa67b

**Choose your artwork.** Compare the embedded cover with the archive image
side by side, then choose which version to keep.

https://github.com/user-attachments/assets/e742beac-a18e-4f0e-a22a-0db3f95a75b6

**Sync your Bandcamp purchases.** Link an album you already own and download
a new purchase.

https://github.com/user-attachments/assets/c16415ef-d0a6-4ffc-9926-c94cb6f30d1c

## Quickstart

Try Harmonist with a sample library using Docker. No Bandcamp account or music
folders needed; the demo uses simulated services and leaves your music untouched.

```bash
docker run --rm \
  -p 127.0.0.1:8000:8000 \
  -e HARMONIST_DEMO_MODE=1 \
  ghcr.io/randomphrase/harmonist:latest
```

Open [localhost:8000](http://localhost:8000) and explore. Press Ctrl+C to stop
and remove the demo container.

To use your own collection, see [getting started](docs/getting-started.md).

## Documentation

- **[Getting started](docs/getting-started.md)**: install, adopt your library,
  set up Bandcamp sync.
- **[How it works](docs/how-it-works.md)**: the ideas behind what Harmonist does.
- **[Troubleshooting](docs/troubleshooting.md)**: problems and their fixes.
- **[Configuration](docs/configuration.md)**: every setting.
- **[Security](docs/security.md)**: read this before exposing Harmonist beyond
  your own machine.

Want to help, with or without code? See [contributing](CONTRIBUTING.md). Changing
the code? See the [design](docs/design/README.md) too.

## How Harmonist compares

Harmonist focuses on ongoing care of your music collection, with MusicBrainz as
the source of metadata and you in control of changes.

- **[MusicBrainz Picard](https://picard.musicbrainz.org)** handles desktop
  matching and tagging. Harmonist keeps that metadata current over time, using
  compatible tags so you can work with both.
- **[Lidarr](https://lidarr.audio)** monitors artists and downloads new releases.
  Harmonist maintains music you own and syncs your Bandcamp purchases.
- **[beets](https://beets.io)** offers a flexible command-line workflow for
  organising and tagging music. Harmonist puts library maintenance and review
  in a web interface.
- **[bandcampsync](https://github.com/meeb/bandcampsync)** downloads your Bandcamp
  purchases. Harmonist builds on it, adding MusicBrainz matching, tagging,
  artwork, and a review inbox.

The following tools are similar to Harmonist in that they are
self-hosted web-UIs. I haven't evaluated these tools hands-on, so the
descriptions below are copied verbatim from the project's website.
Some are quite new and evolving rapidly. If Harmonist doesn't suit
your needs, maybe one of these projects will?

- **[Codetta](https://github.com/gavndev/codetta)** "Self-hosted music
  library manager: fix tags, match albums on MusicBrainz, organize
  files and bring in new music, from any browser".
- **[Metadata
  Remote](https://github.com/wow-signal-dev/metadata-remote)**. "Edit
  metadata on headless servers (or anywhere else) via a clean web
  interface without complicated music library ecosystems, command line
  surgery, or file transfers — just Docker, a browser, and zero
  setup."
- **[Modern Music Metadata Manager
  (M⁴)](https://github.com/TopherJohnson/Modern-Music-Metadata-Manager)**.
  "Modern Music Metadata Manager (M⁴) — a Dockerized metadata
  companion for Navidrome."

## Where Harmonist is going

The aim is rich metadata kept in the library itself: in your files' tags, and in
file-based standards like Kodi's `artist.nfo`. Metadata that lives with the music
leaves you free to choose any music server or player. Tagging should be
satisfying, and ideally fun.

What Harmonist won't become is a general-purpose tagger. Its metadata and
artwork come from shared databases, MusicBrainz and the Cover Art Archive first.
When those are wrong or missing something, the fix belongs there, where it helps
every library and not just yours. Harmonist points you to those fixes rather
than patching around them locally. Hand edits are what
[Picard](https://picard.musicbrainz.org) is for, and Harmonist keeps whatever it
doesn't manage.

Some ideas for where it could go next:

- Artist biographies and related data kept current, with pictures
- Genres from MusicBrainz, without churning the genres already in your files
- Lyrics, including synchronized lyrics, from a source other than MusicBrainz
  (which doesn't carry them), reviewed before they're written
- Picard-compatible file renaming
- Purchase sync from more stores
- More metadata sources, such as Discogs and AllMusic
- More file-based metadata standards

## Human-Designed, Built With AI Assistance

Humans set Harmonist's direction, make design decisions, and test it in real use.
AI coding assistants help with implementation, backed by human review and
automated checks:

- **Every change is reviewed and approved by a human** before it lands.
- Type-checked with **mypy `--strict`** and linted/formatted with **Ruff**, both
  enforced in CI on every push.
- Automated tests run in CI across **Python 3.14 and 3.15**, complemented
  by browser tests and manual checks of user workflows.

**Using Harmonist needs no AI.** It calls no language model and requires no AI
API key. Matching uses MusicBrainz data and explicit rules, with uncertain
matches left for you to review.

If something falls short of that bar, please open an issue.

**Tech:** Python, FastAPI, HTMX + Jinja2, Tailwind CSS, and mutagen.

## License

[GPL-3.0-or-later](LICENSE). Harmonist depends on `mutagen` (GPL), so the
combined work is GPL.

## Acknowledgements

[MusicBrainz](https://musicbrainz.org) & the [Cover Art Archive](https://coverartarchive.org),
[Harmony](https://harmony.pulsewidth.org.uk), [bandcampsync](https://github.com/meeb/bandcampsync),
and [MusicBrainz Picard](https://picard.musicbrainz.org) for the tag mappings.
