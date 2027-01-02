"""Configuration loading: env vars > TOML file > defaults."""

from __future__ import annotations

import logging
import os
import re
import tempfile
import tomllib
from pathlib import Path
from typing import Any, Literal, Self

from pydantic import BaseModel, Field, field_validator, model_validator

from . import config_file
from .artwork import FolderCoverPolicy, Operation
from .formats.owned import Significance
from .lyric_coverage import Significance as LyricsSignificance
from .navidrome import Lookup
from .transforms import ArtistNames, TaggingChoices, TagTransform

log = logging.getLogger(__name__)

TestMode = Literal["fixture", "cassette", "live"]
GardenerLevel = Literal["off", "review"]
FindabilityFix = Literal["artist-folder", "album-move"]
#: The lowest significance the Inbox takes an update at (#273), or "none" for an
#: Inbox that takes no updates at all.
ReviewFrom = Significance | Literal["none"]
#: The least an artwork update must do for the Inbox to take it (#852): every
#: addition and replacement, replacements only, or "none".
ArtworkReviewFrom = Operation | Literal["none"]
LyricsReviewFrom = LyricsSignificance | Literal["none"]

#: Bandcamp's download formats that arrive as files Harmonist can read and tag
#: (#627). Bandcamp also offers WAV and AIFF, and an album downloaded as either
#: is recorded as downloaded and then never appears in the Inbox or the Library,
#: because the scanner doesn't read them (`formats`). A Literal rather than a
#: free string so a config file or environment naming one stops startup with
#: these listed, as an unknown gardener level does. The Settings page offers
#: exactly this list, in this order.
DownloadFormat = Literal["flac", "alac", "mp3-320", "mp3-v0", "aac-hi", "vorbis"]


class PathsConfig(BaseModel):
    config_dir: Path
    music_dir: Path


class BandcampConfig(BaseModel):
    # FLAC by default: lossless, broadly compatible, and the safest choice
    # for an archive. Users can override (e.g. to alac) via config/env.
    download_format: DownloadFormat = "flac"
    max_downloads_per_sync: int = 5
    ignores_file: Path | None = None
    cookies_file: Path | None = None


_USER_AGENT_RE = re.compile(r"^\s*([^/]+)/(\S+)\s*\(\s*([^)]*?)\s*\)\s*$")


def parse_user_agent(user_agent: str) -> tuple[str, str, str]:
    """Split "Name/Version ( contact )" into its three parts, stripped."""
    m = _USER_AGENT_RE.match(user_agent)
    if not m:
        raise ValueError(
            f"user_agent must look like 'Name/Version ( contact )', got: {user_agent!r}"
        )
    name, version, contact = m.group(1), m.group(2), m.group(3)
    return name.strip(), version.strip(), contact.strip()


class MusicBrainzConfig(BaseModel):
    #: Checked here rather than only where it is applied to the MusicBrainz
    #: client, so a Settings save refuses it before writing it and a bad
    #: `harmonist.toml` stops startup as a config error (#856).
    #:
    #: The default names only the major version: a Settings save writes it to
    #: `harmonist.toml`, where no upgrade revisits it, so an exact version
    #: would go stale. Bump it for a 2.0.
    user_agent: str = "Harmonist/1.x ( harmonist@girtby.net )"
    # How long a fetched release may be re-served before Harmonist asks again
    # (#127). MusicBrainz allows one request per second, so an uncached album
    # page spends a rate-limited slot on every view.
    #
    # An hour, because that is roughly how long "I edited this on MusicBrainz
    # and came back to look" takes to stop being a live concern — and the album
    # page shows when it last read, with a control to read again, so a user who
    # cannot wait never has to. 0 disables serving from the cache; payloads are
    # still recorded, so change detection keeps working with it off.
    cache_ttl_seconds: int = Field(default=3600, ge=0)

    @field_validator("user_agent")
    @classmethod
    def _user_agent_form(cls, value: str) -> str:
        parse_user_agent(value)
        return value


class ServerConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = config_file.DEFAULT_PORT
    # DNS-rebinding protection (Starlette's TrustedHostMiddleware). Default
    # ["*"] is permissive — set this to your real hostname(s) when exposing
    # Harmonist beyond loopback. Loopback aliases are always implicitly
    # allowed regardless, so a tightened list still works for local curl /
    # healthcheck. See docs/security.md.
    allowed_hosts: list[str] = Field(default_factory=lambda: ["*"])


def valid_pam_subject(subject: str) -> bool:
    """A signed subject must also be usable verbatim as the configured owner."""
    return re.fullmatch(r"[\x21-\x7e]{1,256}", subject) is not None and "," not in subject


class AuthConfig(BaseModel, extra="forbid"):
    # An absent mode retains the original enabled switch for existing installs.
    mode: Literal["none", "basic", "tailscale_pam", "tailscale_pam_setup"] | None = None
    pam_owner_subject: str | None = None
    # Optional HTTP Basic auth — off by default. Defense in depth for users
    # who don't run a reverse proxy with auth in front. The canonical
    # deployment is "reverse proxy handles auth"; this knob exists for
    # everyone else. Generate the hash with `python -m harmonist.web.security`.
    enabled: bool = False
    username: str = ""
    password_hash: str = ""  # pbkdf2_sha256$<iter>$<salt_b64>$<hash_b64>

    @model_validator(mode="after")
    def _check_mode(self) -> Self:
        if self.enabled and self.mode not in (None, "basic"):
            raise ValueError("auth.enabled turns on Basic auth and conflicts with auth.mode")
        if self.mode in ("tailscale_pam", "tailscale_pam_setup") and (
            self.username or self.password_hash
        ):
            raise ValueError("Remove Basic auth credentials before enabling Tailscale PAM")
        if self.mode == "tailscale_pam":
            if not self.pam_owner_subject or not valid_pam_subject(self.pam_owner_subject):
                raise ValueError("auth.pam_owner_subject must be one non-empty PAM subject")
        elif self.pam_owner_subject is not None:
            raise ValueError("auth.pam_owner_subject requires auth.mode = 'tailscale_pam'")
        return self


class CoverArtConfig(BaseModel):
    # No `size`: the archive's ORIGINAL is always what Harmonist fetches, since
    # the largest image available is the one it prefers and the one the album
    # page measures (#469). An older harmonist.toml still naming `size` loads
    # fine — the key is ignored, and `load` says so at startup rather than
    # discarding somebody's resource constraint in silence (#497).
    #
    # How long a stored Cover Art Archive answer may be re-served before an album
    # page asks again (#436). The same knob `musicbrainz.cache_ttl_seconds` is,
    # for the other service Harmonist asks about a release.
    #
    # A WEEK, where MusicBrainz gets an hour. An album's cover art changes far
    # less often than its tags, and the archive is the slowest thing Harmonist
    # talks to — a check is up to three requests through a redirect to the
    # Internet Archive, and one measured sixteen seconds over a remote link. 0
    # disables serving from the store, so every album page open asks; the check
    # lands out of band either way, so the page still paints.
    cache_ttl_seconds: int = Field(default=7 * 24 * 3600, ge=0)
    # How much disk the archive's own images may take once fetched (#439) — the
    # candidates the album page shows and Update artwork writes, kept beside the
    # artwork store. The page's check fills it just by browsing (#436), so it
    # is capped; least recently used goes first. Nothing here is irreplaceable:
    # an evicted image is fetched again the next time its album is opened. 0
    # keeps none, so the album page cannot show the archive's picture or offer
    # to write it.
    image_cache_max_bytes: int = Field(default=1024 * 1024 * 1024, ge=0)


class ArtworkStoreConfig(BaseModel):
    """Kept copies of artwork a tagging overwrote, so it can be put back (#131).

    A size cap rather than an age cap: "how much disk is this costing me" is the
    question a user actually asks, and an age cap places no upper bound at all —
    a month of heavy re-tagging could still be tens of gigabytes on a NAS nobody
    is watching. Oldest is evicted first, which makes a restore best-effort by
    design; the UI offers no undo for a change whose image has gone rather than
    a button that would fail.

    Zero disables the store: no copies are kept, and so no artwork is REPLACED —
    Harmonist does not overwrite an image it cannot give back (#470). Filling a
    track that has no image, or creating a missing folder cover, still works:
    those destroy nothing.
    """

    max_bytes: int = Field(default=1024 * 1024 * 1024, ge=0)
    # How many artwork changes each album keeps a copy of (#408). The promise
    # the store actually makes; `max_bytes` is only the backstop under it.
    # Zero keeps nothing per album, leaving the byte cap as the sole policy —
    # the pre-#408 behaviour, where a busy library could evict the copy behind
    # an Undo another album was still offering.
    keep_per_album: int = Field(default=5, ge=0)


class LibraryConfig(BaseModel):
    # Seconds the music dir must stay quiet after a change before the file
    # watcher triggers a rescan — long enough that a manual copy of many files
    # settles into a single scan instead of one mid-copy. Only relevant on local
    # mounts where inotify fires (see web/dir_watcher.py).
    watch_settle_seconds: float = 5.0


#: A Wikipedia's language code, as its address spells it: `en`, `pt`, `zh-yue`.
_WIKIPEDIA_LANGUAGE_RE = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")


class AcoustIDConfig(BaseModel):
    # Optional override for forks. The client ships Harmonist’s application key.
    app_key: str = Field(default="", repr=False)
    user_key: str = Field(default="", repr=False)
    background: bool = False

    @field_validator("app_key", "user_key")
    @classmethod
    def _key(cls, value: str) -> str:
        key = value.strip()
        if key and (not key.isascii() or not key.isprintable() or " " in key):
            raise ValueError("Invalid AcoustID key")
        return key

    @property
    def enabled(self) -> bool:
        return bool(self.user_key)

    @property
    def background_enabled(self) -> bool:
        return self.enabled and self.background


class ArtistsConfig(BaseModel):
    #: The Wikipedias an artist NFO's biography is taken from, most wanted first
    #: (#1018): the first with an article for the artist wins. Each code becomes
    #: part of an address Harmonist asks, so anything that isn't one stops
    #: startup rather than being sent.
    biography_languages: list[str] = Field(default_factory=lambda: ["en"], min_length=1)
    #: The user's own fanart.tv API key (#1020), optional: fanart.tv then
    #: gives them pictures two days after they're approved rather than seven,
    #: and at once for a VIP member. It is theirs, so it is sent only to
    #: fanart.tv, in a header, and never shown or logged.
    fanart_tv_personal_key: str = Field(default="", repr=False)
    #: Whether artists without an NFO, who have a folder named for them, wait
    #: in the Inbox to have one created (#1186). Off by default: an NFO is
    #: optional, and turning this on for everyone would put a card for every
    #: such artist into the Inbox on upgrade, as artwork updates would (#852).
    inbox_without_nfo: bool = False
    #: Whether Harmonist creates those NFOs without asking (#1381). Wins over
    #: `inbox_without_nfo`, which keeps its own value: an artist this can't
    #: create one for waits in the Inbox either way.
    create_nfos: bool = False
    #: Whether an artist newly found without an NFO is added to Activity Log
    #: (#1381). Creating one is always logged, by the write.
    log_without_nfo: bool = False

    @field_validator("fanart_tv_personal_key")
    @classmethod
    def _key(cls, value: str) -> str:
        key = value.strip()
        # It goes in a header, where a line break would end it and start
        # another.
        if key and not key.isalnum():
            raise ValueError("a fanart.tv personal key is letters and digits only")
        return key

    @field_validator("biography_languages")
    @classmethod
    def _wikipedia_languages(cls, value: list[str]) -> list[str]:
        codes = [code.strip().lower() for code in value]
        bad = [code for code in codes if not _WIKIPEDIA_LANGUAGE_RE.fullmatch(code)]
        if bad:
            raise ValueError(f"not Wikipedia language codes, such as 'en' or 'pt': {bad}")
        if len(set(codes)) != len(codes):
            raise ValueError(f"each language once: {codes}")
        return codes


class GardenerConfig(BaseModel):
    """How much of the metadata gardener (#32) is allowed to run by itself.

    Levels are ordered by how much Harmonist is trusted to do while nobody is
    watching, which is the only ordering a setting like this needs to be
    intelligible: `off` does nothing at all, `review` looks and reports but
    **never writes to a file**, and #273 adds `enrich` above them for applying
    the safe half of a change on its own.

    A named level rather than a boolean, even though only two exist today. The
    third is already designed, and an `enabled = true` that later has to become
    `level = "review"` breaks a config file on somebody's NAS during an upgrade
    for no reason but our convenience.

    **`off` by default.** `review` writes nothing either, so the default is not
    protecting the user's files — it is protecting the MusicBrainz budget. The
    pass spends a rate-limited request per album per cycle against a volunteer
    service, and starting to do that to somebody's install because they
    upgraded is not a decision this project gets to make for them.

    `review_from` is where an update starts needing a person (#273): an album
    whose update reaches that level or further waits in the Inbox, and one that
    reaches less far is found through the Library's update filter only. A
    threshold on `owned.ORDER` rather than a choice per level, so no level can
    be handled less cautiously than one below it. Independent of `level`: an
    update the album page found is routed the same whether the check runs or
    not. Structure by default, because a changed tracklist can call the match
    itself into question and the rest can wait to be looked for.

    `apply_up_to` is the other end of the same scale: an update reaching that
    level or less far is written without asking, which wins over reviewing it.
    Nothing by default, since applying writes to somebody's files. Never
    Structure: a changed tracklist needs a person by definition, and the track
    assignment it can call for has no unattended answer.

    `artwork_review_from` is the same threshold for artwork updates (#852), on
    the scale addition, then replacement: an album whose artwork plan does at
    least that much waits in the Inbox. An album is judged by its plan as a
    whole, so one replacing anything is a replacement, whatever it also adds.
    Nothing by default, which is where artwork updates were before there was a
    choice: in the Library's Artwork updates filter. An album with a "Better
    artwork wanted" watch waits in the Inbox whatever this says, since the
    watch was a request to be told.

    `artwork_apply_up_to` is the other end of the artwork scale (#853): an
    album whose plan only adds artwork is written without asking. Never a
    replacement, so nothing written with nobody watching overwrites an image,
    and never a watched album, whose watch asked to be shown what turned up.
    Nothing by default, since applying writes to somebody's files.

    `activity_from` is where a newly found tag update starts being recorded in
    the Activity feed (#1024), and `artwork_activity_from` the same for
    artwork. Independent of the Inbox: the Inbox is what needs the user, and
    Activity is a record they read when they choose to. Every level from
    MusicBrainz by default, since only a transition is recorded and those are
    rare. Settings is the user's to add: an update at that level brings an
    album into line with a setting they chose.

    `artist_review_from`, `artist_apply_up_to` and `artist_activity_from` are
    the tag thresholds for an identified artist's NFO (#1382), on the same scale
    less the two levels no artist update reaches. Unset, the Inbox and Activity
    follow the tag thresholds, as they did before artists had their own
    (`review_artists_from`, `record_artists_from`). Applying follows nothing:
    trusting Harmonist with a level of tags is no leave to write another kind of
    file.
    """

    level: GardenerLevel = "off"
    review_from: ReviewFrom = Significance.STRUCTURE
    apply_up_to: ReviewFrom = "none"
    activity_from: ReviewFrom = Significance.COSMETIC
    artwork_review_from: ArtworkReviewFrom = "none"
    artwork_apply_up_to: ArtworkReviewFrom = "none"
    artwork_activity_from: ArtworkReviewFrom = Operation.ADDITION
    # LRCLIB lookups and local duplicate removal each require their own opt-in.
    lyrics_background: bool = False
    lyrics_review_from: LyricsReviewFrom = LyricsSignificance.CLEANUP
    lyrics_apply_up_to: LyricsReviewFrom = "none"
    lyrics_activity_from: LyricsReviewFrom = LyricsSignificance.CLEANUP
    artist_review_from: ReviewFrom | None = None
    artist_apply_up_to: ReviewFrom = "none"
    artist_activity_from: ReviewFrom | None = None
    # Independent local proposals. No level permits unattended folder changes.
    findability_review: list[FindabilityFix] = Field(default_factory=list)

    @property
    def review_artists_from(self) -> ReviewFrom:
        """Where an artist's update starts waiting in the Inbox."""
        return self.review_from if self.artist_review_from is None else self.artist_review_from

    @property
    def record_artists_from(self) -> ReviewFrom:
        """Where a newly found artist update starts being recorded."""
        chosen = self.artist_activity_from
        return self.activity_from if chosen is None else chosen

    @field_validator("artist_review_from", "artist_apply_up_to", "artist_activity_from")
    @classmethod
    def _an_artist_s_level(cls, value: ReviewFrom | None) -> ReviewFrom | None:
        if value in (Significance.SETTINGS, Significance.STRUCTURE):
            raise ValueError(
                f"no artist update is a {value} one; choose cosmetic, enrichment, identity or none"
            )
        return value

    @field_validator("apply_up_to")
    @classmethod
    def _never_structure(cls, value: ReviewFrom) -> ReviewFrom:
        if value == Significance.STRUCTURE:
            raise ValueError(
                "structure updates are never applied automatically; choose settings, "
                "cosmetic, enrichment, identity or none"
            )
        return value

    @field_validator("lyrics_apply_up_to")
    @classmethod
    def _never_apply_timing(cls, value: LyricsReviewFrom) -> LyricsReviewFrom:
        if value == LyricsSignificance.TIMING:
            raise ValueError("Timing upgrades always need review.")
        return value

    @field_validator("artwork_apply_up_to")
    @classmethod
    def _never_replace(cls, value: ArtworkReviewFrom) -> ArtworkReviewFrom:
        if value == Operation.REPLACEMENT:
            raise ValueError(
                "artwork replacements are never applied automatically; choose addition or none"
            )
        return value


class TaggingConfig(BaseModel):
    """What a tagging writes beyond the fields MusicBrainz dictates.

    The home for the choices that are about HARMONIST'S HOUSE STYLE rather than
    about the release: what it does with a `cover.*` the album has not got
    today, and what it is willing to call a known-equivalent spelling of a title
    tomorrow (#284). They sit together because they answer the same kind of
    question — how opinionated the tagger is allowed to be about files the user
    already has — and because a setting alone in a general "Preferences" list
    gives a reader nothing to read it against.
    """

    #: Whether a tagging creates a `cover.jpg` / `cover.png` for an album that
    #: has none (#516).
    #:
    #: **`never` by default**, which is a CHANGE from what Harmonist did before
    #: this setting existed, and the change is the point. Dogfooding #468 on a
    #: real library found three hundred albums presenting an outstanding update
    #: whose entire content was a folder cover — every one of them already
    #: carrying embedded artwork, every one of them the same non-finding. A
    #: filter that lists most of the library lists nothing.
    #:
    #: Off rather than on because the cost of each direction is not symmetric.
    #: Wrongly off is a file the user does not get and can have by changing one
    #: setting, in a library that still plays correctly everywhere — embedded
    #: art is what Plex and Navidrome read first. Wrongly on writes megabytes
    #: into thousands of folders on somebody's NAS, and #457 exists because
    #: Harmonist did that once without saying so.
    folder_cover: FolderCoverPolicy = FolderCoverPolicy.NEVER

    #: Which named transforms a tagging applies to the values it writes (#544).
    #:
    #: A list of enabled spelling rules. The two disambiguation rules are
    #: alternatives: always append it, or append it when another release of the
    #: same group is in the library (#722). Existing configurations keep their
    #: meaning without a migration.
    #:
    #: **Empty by default**, so an install that says nothing writes exactly what
    #: MusicBrainz says, as every version before this one did.
    #:
    #: Duplicates and order are immaterial; mutually exclusive rules are rejected.
    transforms: list[TagTransform] = Field(default_factory=list)

    @field_validator("transforms")
    @classmethod
    def disambiguation_choice(cls, values: list[TagTransform]) -> list[TagTransform]:
        if {
            TagTransform.ALBUM_DISAMBIGUATION,
            TagTransform.ALBUM_DISAMBIGUATION_IF_NEEDED,
        } <= set(values):
            raise ValueError("Choose either always or conditional album disambiguation, not both")
        return values

    #: Picard 3.0's "Standardize artist names" (#678), under Picard's own key and
    #: values so a user can match the two tools by name.
    #:
    #: **`variations` by default**, which is Picard 3.0's fresh-install default
    #: and a CHANGE from what Harmonist wrote before this setting existed (as
    #: credited, which is `none`). Deliberately the forward-looking choice: an
    #: album Harmonist tagged with a credited variation gets a Settings update
    #: after upgrading, and the changelog says so.
    standardize_artist_names: ArtistNames = ArtistNames.VARIATIONS

    #: Picard's "Always standardize multi-valued artist tags": the `artists` /
    #: `albumartists` lists carry each artist's own name whatever the setting
    #: above does to the display credit. Off by default, as in Picard.
    always_standardize_multivalue_artist: bool = False

    def choices(self) -> TaggingChoices:
        """These settings as the one value the tagger and the update check take."""
        return TaggingChoices(
            transforms=frozenset(self.transforms),
            standardize_artist_names=self.standardize_artist_names,
            always_standardize_multivalue_artist=self.always_standardize_multivalue_artist,
        )


class TestConfig(BaseModel):
    mode: TestMode = "fixture"
    unignore_item_ids: list[int] = Field(default_factory=list)


class Config(BaseModel):
    paths: PathsConfig
    bandcamp: BandcampConfig = Field(default_factory=BandcampConfig)
    musicbrainz: MusicBrainzConfig = Field(default_factory=MusicBrainzConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)
    auth: AuthConfig = Field(default_factory=AuthConfig)
    cover_art: CoverArtConfig = Field(default_factory=CoverArtConfig)
    artwork_store: ArtworkStoreConfig = Field(default_factory=ArtworkStoreConfig)
    library: LibraryConfig = Field(default_factory=LibraryConfig)
    artists: ArtistsConfig = Field(default_factory=ArtistsConfig)
    navidrome: Lookup = Field(default_factory=Lookup)
    acoustid: AcoustIDConfig = Field(default_factory=AcoustIDConfig)
    gardener: GardenerConfig = Field(default_factory=GardenerConfig)
    tagging: TaggingConfig = Field(default_factory=TaggingConfig)
    test: TestConfig = Field(default_factory=TestConfig)
    log_level: str = "info"
    demo_mode: bool = False

    @property
    def artwork_dir(self) -> Path:
        """Where overwritten artwork is kept (#131). Beside `activity.db` in the
        config dir, which under Docker is the bind-mounted `/config` — so the
        undo history survives a container rebuild, like the rest of the state.

        Demo mode gets its own directory under the temp sandbox: it shares the
        REAL config dir (only the music dir is sandboxed), so writing there
        would deposit demo images among the user's genuine ones. Sandboxed
        rather than disabled, because a demo that can't exercise the flow is
        exactly the demo that stops catching bugs in it. Inside the marked
        sandbox so Reset Demo also clears kept artwork and archive candidates.
        """
        if self.demo_mode:
            return self.paths.music_dir / ".demo-artwork"
        return self.paths.config_dir / "artwork"

    @property
    def artwork_cache_dir(self) -> Path:
        """Disposable archive images live beside, never inside, undo backups."""
        if self.demo_mode:
            return self.paths.music_dir / ".demo-caa-cache"
        return self.paths.config_dir / "caa-cache"

    @property
    def ignores_file(self) -> Path:
        return self.bandcamp.ignores_file or (self.paths.config_dir / "ignores.txt")

    @property
    def cookies_file(self) -> Path:
        return self.bandcamp.cookies_file or (self.paths.config_dir / "cookies.txt")

    @field_validator("log_level")
    @classmethod
    def _normalise_log_level(cls, v: str) -> str:
        return v.lower()


def _default_music_dir() -> Path:
    if Path("/music").exists() and Path("/music").is_dir():
        return Path("/music")
    return Path("./music").resolve()


def _apply_env_overrides(data: dict[str, Any]) -> dict[str, Any]:
    env = os.environ
    paths = data.setdefault("paths", {})
    bandcamp = data.setdefault("bandcamp", {})
    server = data.setdefault("server", {})
    auth = data.setdefault("auth", {})
    library = data.setdefault("library", {})
    artists = data.setdefault("artists", {})
    gardener = data.setdefault("gardener", {})
    tagging = data.setdefault("tagging", {})
    test = data.setdefault("test", {})

    if v := env.get("HARMONIST_MUSIC_DIR"):
        paths["music_dir"] = v
    if v := env.get("HARMONIST_DOWNLOAD_FORMAT"):
        # Unvalidated, for the reason the gardener level is (below): pydantic
        # rejects a format Harmonist can't tag with the permitted ones listed.
        bandcamp["download_format"] = v.strip()
    if v := env.get("HARMONIST_MAX_DOWNLOADS_PER_SYNC"):
        bandcamp["max_downloads_per_sync"] = int(v)
    if v := env.get("HARMONIST_ALLOWED_HOSTS"):
        # Comma-separated list, e.g. "harmonist.example.com,localhost".
        server["allowed_hosts"] = [h.strip() for h in v.split(",") if h.strip()]
    if v := env.get("HARMONIST_AUTH_ENABLED"):
        auth["enabled"] = v.strip() not in ("", "0", "false", "False", "no")
    if "HARMONIST_AUTH_MODE" in env:
        mode = env["HARMONIST_AUTH_MODE"].strip()
        # A NAS may restart the same container immediately after enrollment.
        # A completed setup in the mounted file wins over a lingering setup request.
        if not (
            mode == "tailscale_pam_setup"
            and auth.get("mode") == "tailscale_pam"
            and "pam_owner_subject" in auth
        ):
            auth["mode"] = mode
    if "HARMONIST_AUTH_PAM_OWNER_SUBJECT" in env:
        auth["pam_owner_subject"] = env["HARMONIST_AUTH_PAM_OWNER_SUBJECT"]
    if v := env.get("HARMONIST_AUTH_USERNAME"):
        auth["username"] = v
    if v := env.get("HARMONIST_AUTH_PASSWORD_HASH"):
        auth["password_hash"] = v
    if v := env.get("HARMONIST_TEST_MODE"):
        test["mode"] = v
    if v := env.get("HARMONIST_LOG_LEVEL"):
        data["log_level"] = v
    if v := env.get("HARMONIST_WATCH_SETTLE_SECONDS"):
        library["watch_settle_seconds"] = float(v)
    if v := env.get("HARMONIST_GARDENER_LEVEL"):
        # Passed through unvalidated so pydantic rejects a typo at startup with
        # the level names in the message. Coercing an unknown value to "off"
        # here would give someone who meant to turn the pass on a container
        # that starts cleanly and does nothing, with no way to tell from the
        # outside which of the two they got.
        gardener["level"] = v.strip()
    if v := env.get("HARMONIST_GARDENER_REVIEW_FROM"):
        # Unvalidated, for the reason the level is (above).
        gardener["review_from"] = v.strip()
    if v := env.get("HARMONIST_GARDENER_APPLY_UP_TO"):
        # Unvalidated, for the reason the level is (above).
        gardener["apply_up_to"] = v.strip()
    if v := env.get("HARMONIST_GARDENER_ACTIVITY_FROM"):
        # Unvalidated, for the reason the level is (above).
        gardener["activity_from"] = v.strip()
    if v := env.get("HARMONIST_GARDENER_ARTWORK_ACTIVITY_FROM"):
        # Unvalidated, for the reason the level is (above).
        gardener["artwork_activity_from"] = v.strip()
    if v := env.get("HARMONIST_GARDENER_ARTWORK_REVIEW_FROM"):
        # Unvalidated, for the reason the level is (above).
        gardener["artwork_review_from"] = v.strip()
    if v := env.get("HARMONIST_GARDENER_ARTWORK_APPLY_UP_TO"):
        # Unvalidated, for the reason the level is (above).
        gardener["artwork_apply_up_to"] = v.strip()
    if v := env.get("HARMONIST_GARDENER_LYRICS_BACKGROUND"):
        gardener["lyrics_background"] = v.strip()
    if v := env.get("HARMONIST_GARDENER_LYRICS_REVIEW_FROM"):
        gardener["lyrics_review_from"] = v.strip()
    if v := env.get("HARMONIST_GARDENER_LYRICS_APPLY_UP_TO"):
        gardener["lyrics_apply_up_to"] = v.strip()
    if v := env.get("HARMONIST_GARDENER_LYRICS_ACTIVITY_FROM"):
        gardener["lyrics_activity_from"] = v.strip()
    if v := env.get("HARMONIST_GARDENER_ARTIST_REVIEW_FROM"):
        gardener["artist_review_from"] = v.strip()
    if v := env.get("HARMONIST_GARDENER_ARTIST_APPLY_UP_TO"):
        gardener["artist_apply_up_to"] = v.strip()
    if v := env.get("HARMONIST_GARDENER_ARTIST_ACTIVITY_FROM"):
        gardener["artist_activity_from"] = v.strip()
    if v := env.get("HARMONIST_GARDENER_FINDABILITY_REVIEW"):
        gardener["findability_review"] = [fix.strip() for fix in v.split(",")]
    if v := env.get("HARMONIST_TAGGING_FOLDER_COVER"):
        # Unvalidated, for the reason the gardener level is (above): a typo
        # should stop the container with the permitted values in the message,
        # not silently pick one of them.
        tagging["folder_cover"] = v.strip()
    if v := env.get("HARMONIST_TAGGING_TRANSFORMS"):
        # Comma-separated, like HARMONIST_ALLOWED_HOSTS, and unvalidated for the
        # reason above. An empty value is indistinguishable from an unset one
        # here, so turning every transform back OFF from the environment means
        # removing the variable rather than setting it empty — which is what a
        # `if v :=` guard means for every setting in this function.
        tagging["transforms"] = [t.strip() for t in v.split(",") if t.strip()]
    if v := env.get("HARMONIST_TAGGING_STANDARDIZE_ARTIST_NAMES"):
        # Unvalidated, for the reason the folder-cover policy is (above).
        tagging["standardize_artist_names"] = v.strip()
    if v := env.get("HARMONIST_TAGGING_ALWAYS_STANDARDIZE_MULTIVALUE_ARTIST"):
        # Pydantic's own bool parsing, so "true"/"false"/"1"/"0" all work and
        # anything else stops startup rather than reading as off.
        tagging["always_standardize_multivalue_artist"] = v.strip()
    for field in ("app_key", "user_key", "background"):
        if v := env.get(f"HARMONIST_ACOUSTID_{field.upper()}"):
            data.setdefault("acoustid", {})[field] = v
    if v := env.get("HARMONIST_ARTISTS_BIOGRAPHY_LANGUAGES"):
        # Comma-separated, like HARMONIST_ALLOWED_HOSTS; validated with the rest.
        artists["biography_languages"] = [c.strip() for c in v.split(",") if c.strip()]
    if v := env.get("HARMONIST_NAVIDROME_ARTIST_IMAGE_FOLDER"):
        data.setdefault("navidrome", {})["artist_image_folder"] = v
    if v := env.get("HARMONIST_NAVIDROME_ARTIST_ART_PRIORITY"):
        data.setdefault("navidrome", {})["artist_art_priority"] = [
            source.strip().lower() for source in v.split(",")
        ]
    if v := env.get("HARMONIST_ARTISTS_FANART_TV_PERSONAL_KEY"):
        # A secret, so an environment variable is often where it's kept.
        artists["fanart_tv_personal_key"] = v
    for field in ("inbox_without_nfo", "create_nfos", "log_without_nfo"):
        if v := env.get(f"HARMONIST_ARTISTS_{field.upper()}"):
            # Pydantic's own bool parsing, for the reason given above.
            artists[field] = v.strip()
    if v := env.get("HARMONIST_DEMO_MODE"):
        data["demo_mode"] = v.strip() not in ("", "0", "false", "False", "no")
    return data


def _warn_retired(data: dict[str, Any]) -> None:
    """Say which retired settings this config still names (#497).

    An unknown key is ignored, which is what keeps an older `harmonist.toml`
    loadable — and is also how a deliberate resource constraint came to be
    discarded without a word. `[cover_art] size` asked for 250, 500 or 1200px
    artwork; since #469 Harmonist always fetches the archive's original, so an
    install that set it quietly started downloading bigger images and embedding
    them in its files.

    A warning rather than an error: the setting is gone, not wrong, and refusing
    to start over a stale key would be a worse answer than saying so. Once per
    start, where an upgrade will be read.

    No migration path, because there is nothing to carry forward — the policy
    the key configured does not exist any more, so rewriting it as another
    setting would invent one.
    """
    section = data.get("cover_art")
    if isinstance(section, dict) and "size" in section:
        log.warning(
            "[cover_art] size is no longer read: Harmonist always fetches the Cover Art "
            "Archive's original image. Remove the key to silence this — and expect larger "
            "downloads, a larger cover-art cache, and larger embedded artwork than it asked for."
        )
    if os.environ.get("HARMONIST_COVER_ART_SIZE"):
        log.warning(
            "HARMONIST_COVER_ART_SIZE is no longer read: Harmonist always fetches the Cover "
            "Art Archive's original image."
        )


def load(*, data: dict[str, Any] | None = None) -> Config:
    """Apply the environment and validate the startup file, optionally read before binding."""
    if data is None:
        data = config_file.read()
    music_dir_env = os.environ.get("HARMONIST_MUSIC_DIR")
    music_dir = Path(music_dir_env) if music_dir_env else _default_music_dir()

    # Before the model is built, because that is where a retired key disappears:
    # an unknown key is ignored, so this is the last point at which the file can
    # be seen as the user wrote it (#497).
    _warn_retired(data)
    data["paths"].setdefault("music_dir", str(music_dir))

    data = _apply_env_overrides(data)
    cfg = Config(**data)

    if cfg.demo_mode:
        # Demo mode is a sandbox: NEVER operate on the configured/real library.
        # Force the music dir to a stable temp location, ignoring music_dir from
        # toml/env. (Tests build Config directly and don't go through load(), so
        # they keep their own isolated dirs.)
        sandbox = Path(tempfile.gettempdir()) / "harmonist-demo"
        # The ignores file too (#77): it lives in the CONFIG dir, which demo
        # shares with the real install, so "Don't download" on a demo purchase
        # was appending fixture item_ids to the user's genuine ignores.txt and
        # suppressing them from real syncs. Same trap as the activity store
        # (#69) — sandboxing the music dir alone is not enough for config-dir
        # state that demo actions write to.
        cfg = cfg.model_copy(
            update={
                "paths": cfg.paths.model_copy(update={"music_dir": sandbox}),
                "bandcamp": cfg.bandcamp.model_copy(
                    update={"ignores_file": sandbox / "ignores.txt"}
                ),
            }
        )

    return cfg


def write_settings(config_dir: Path, updates: dict[str, object]) -> None:
    """Persist a handful of editable settings to harmonist.toml in place.

    `updates` keys are dotted (e.g. "bandcamp.download_format", "log_level").
    Uses tomlkit so existing comments / formatting / unmanaged keys (incl.
    demo_mode and [paths]) survive the round-trip.
    """
    path = config_dir / "harmonist.toml"
    contents = path.read_text(encoding="utf-8") if path.exists() else ""
    updated = _updated_settings(contents, updates)
    config_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(updated, encoding="utf-8")


def _updated_settings(contents: str, updates: dict[str, object]) -> str:
    import tomlkit

    doc = tomlkit.parse(contents)
    for dotted, value in updates.items():
        if "." in dotted:
            table_name, key = dotted.split(".", 1)
            table = doc.get(table_name)
            if table is None:
                table = tomlkit.table()
                doc[table_name] = table
            table[key] = value
        else:
            doc[dotted] = value
    return tomlkit.dumps(doc)


def save_pam_owner(config_dir: Path, subject: str) -> None:
    """Publish both auth settings together, never a partial config or a new owner
    over one supplied while the setup page was open."""
    path = config_dir / "harmonist.toml"
    config_dir.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError("PAM setup needs a regular configuration file")
    contents = path.read_text(encoding="utf-8") if path.exists() else ""
    auth = tomllib.loads(contents).get("auth", {})
    if (
        not isinstance(auth, dict)
        or "pam_owner_subject" in auth
        or auth.get("mode") in ("basic", "tailscale_pam")
    ):
        raise FileExistsError("Authentication already configured")
    updated = _updated_settings(
        contents, {"auth.mode": "tailscale_pam", "auth.pam_owner_subject": subject}
    )
    AuthConfig.model_validate(tomllib.loads(updated)["auth"])
    # A failed write must not truncate the existing settings. The temporary
    # file is private and on the same volume as the final configuration.
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=config_dir, suffix=".tmp", delete_on_close=False
    ) as tmp:
        tmp.write(updated)
        tmp.flush()
        os.fsync(tmp.fileno())
        tmp.close()
        os.replace(tmp.name, path)
