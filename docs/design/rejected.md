# Rejected directions

Things Harmonist deliberately doesn't do, and why. Each is a decision, not an
oversight, and reversing one is a design change.

**A general-purpose tagger.** Editing arbitrary tags, fixing one file by hand,
scripting what gets written: that's Picard's job, and Harmonist is built to
coexist with it rather than replace it. The tags Harmonist writes are limited to
what MusicBrainz states (see [tagging](tagging.md)), apart from lyrics, which
MusicBrainz doesn't carry and which come from [LRCLIB](external-services.md#lrclib).

**Per-album exceptions to MusicBrainz.** There's no way to say "keep my title for
this album". The correction belongs on MusicBrainz, and an exception can't be
keyed stably anyway (see [principles](principles.md#musicbrainz-is-canonical)).

**Reorganising the library.** Folder layout is the user's. Two albums in one
folder or two names differing only in case need a filing decision from the
owner. Harmonist [tolerates reorganised folders](model.md#an-album-is-its-release-not-its-folder).
Two narrow corrections have a known destination. The owner can confirm an
artist folder's spelling within the same parent (#1420), or move whole album
folders to the artist artwork (#1430). The artwork and album credits must
identify a single destination for the group.

**Converting formats.** Files stay in the format they arrived in. Re-download
fetches a new copy in a new format; it never transcodes the old one.

**A database of the library.** The library's state is its files and their
sidecars. `activity.db` holds Harmonist's own history and caches, never the
authoritative state of an album (see [storage](storage.md)).

**Adding releases to MusicBrainz from inside Harmonist.** Harmony already does
this well, from a store URL or a barcode. Harmonist links to it, then searches
again.

**Identifying albums by their audio.** The same recording can appear on
many releases. [AcoustID](external-services.md#acoustid) can help an owner
inspect a file but cannot establish which release they own.

**Scraping store pages for matches.** No fetching a Bandcamp artist page to find
an album on it, and no constructing URLs from titles. The evidence is what the
files, the purchase and MusicBrainz say.

**First-class support for other stores.** Any store Harmony understands can be an
album's store URL. Only [Bandcamp](external-services.md#bandcamp) has a purchase
sync integration, through bandcampsync. Beatport, for example, has an API that
isn't open to new applications; working around that means scraping credentials
from its documentation pages, which is fragile and against the spirit of its
terms.

**Writing genres**, for now (#12). See [tagging](tagging.md#what-isnt-written-and-why).

**Tagging video.** Video files are counted as tracks, so a CD+DVD release isn't
reported as incomplete, but their tags are never written or compared.
