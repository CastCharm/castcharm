from datetime import datetime
from typing import Optional
from pydantic import BaseModel, Field, field_validator, model_validator

from app.limits import MAX_CONCURRENT_DOWNLOADS, MAX_PAGE_SIZE


# ---------------------------------------------------------------------------
# Global settings
# ---------------------------------------------------------------------------

class GlobalSettingsBase(BaseModel):
    download_path: str = "/downloads"
    check_interval: int = 60
    filename_date_prefix: bool = True
    filename_episode_number: bool = True
    organize_by_year: bool = True
    save_xml: bool = True
    max_concurrent_downloads: int = 2
    auto_download_new: bool = True
    default_id3_mapping: dict[str, str] = {}
    log_max_entries: int = 1000
    episode_page_size: Optional[int] = 10000
    keep_latest: Optional[int] = None
    keep_unplayed: bool = True
    auto_played_threshold: int = 98
    theme: str = "midnight"
    show_suggested_listening: bool = True
    default_play_order: str = "oldest"      # 'oldest' (chronological, default) | 'newest'
    # Notifications: the URL and token are write-only (see GlobalSettingsOut).
    notify_enabled: bool = False
    notify_kind: Optional[str] = None
    public_url: Optional[str] = None
    timezone: str = "UTC"
    scheduled_xml_enabled: bool = True
    scheduled_xml_time: str = "00:00"
    scheduled_opml_enabled: bool = True
    scheduled_opml_time: str = "00:00"
    scheduled_sync_enabled: bool = False
    scheduled_sync_time: str = "03:00"
    download_window_enabled: bool = False
    download_window_start: str = "21:00"
    download_window_end: str = "06:00"
    autoclean_enabled: bool = False
    autoclean_mode: str = "unplayed"
    autoclean_time: str = "02:00"
    sync_lookback_limit: int = 50
    api_enabled: bool = True


class GlobalSettingsUpdate(BaseModel):
    """Settings patch.

    The bounds below are not cosmetic. Several of these numbers are turned
    directly into resources — threads, in-memory buffers, scheduler wakeups — so
    without them a single settings write is enough to make the process
    unrecoverable on any hardware, and trivially so on the small boxes this is
    built for. They are deliberately generous; the point is that a ceiling exists.
    """

    download_path: Optional[str] = Field(default=None, max_length=4096)
    # Minutes between feed checks. Zero or negative would turn the scheduler into
    # a busy loop.
    check_interval: Optional[int] = Field(default=None, ge=1, le=60 * 24 * 366)
    filename_date_prefix: Optional[bool] = None
    filename_episode_number: Optional[bool] = None
    organize_by_year: Optional[bool] = None
    save_xml: Optional[bool] = None
    max_concurrent_downloads: Optional[int] = Field(
        default=None, ge=1, le=MAX_CONCURRENT_DOWNLOADS
    )
    auto_download_new: Optional[bool] = None
    default_id3_mapping: Optional[dict[str, str]] = None
    # Backs an in-memory ring buffer that is held for the life of the process.
    log_max_entries: Optional[int] = Field(default=None, ge=10, le=50_000)
    # How many episodes the web feed-detail page pulls per request. Clamped to the
    # same ceiling the episode endpoints enforce, so this setting can never be
    # configured to ask for a page the API would reject.
    episode_page_size: Optional[int] = Field(default=None, ge=1, le=MAX_PAGE_SIZE)
    keep_latest: Optional[int] = Field(default=None, ge=0, le=100_000)
    keep_unplayed: Optional[bool] = None
    # A percentage of an episode's duration.
    auto_played_threshold: Optional[int] = Field(default=None, ge=0, le=100)
    theme: Optional[str] = Field(default=None, max_length=64)
    show_suggested_listening: Optional[bool] = None
    default_play_order: Optional[str] = None
    timezone: Optional[str] = Field(default=None, max_length=64)

    @field_validator("default_play_order")
    @classmethod
    def _default_play_order_known(cls, v):
        if v is not None and v not in ("newest", "oldest"):
            raise ValueError("default_play_order must be 'newest' or 'oldest'")
        return v
    # The time fields are "HH:MM" from an <input type="time">. The cap is loose on
    # purpose — it is here to stop a megabyte being stored, not to validate the
    # format, which the scheduler does. A max_length of exactly 5 would sit right
    # on the boundary of what a browser may legitimately submit.
    scheduled_xml_enabled: Optional[bool] = None
    scheduled_xml_time: Optional[str] = Field(default=None, max_length=16)
    scheduled_opml_enabled: Optional[bool] = None
    scheduled_opml_time: Optional[str] = Field(default=None, max_length=16)
    scheduled_sync_enabled: Optional[bool] = None
    scheduled_sync_time: Optional[str] = Field(default=None, max_length=16)
    download_window_enabled: Optional[bool] = None
    download_window_start: Optional[str] = Field(default=None, max_length=16)
    download_window_end: Optional[str] = Field(default=None, max_length=16)
    autoclean_enabled: Optional[bool] = None
    autoclean_mode: Optional[str] = Field(default=None, max_length=32)
    autoclean_time: Optional[str] = Field(default=None, max_length=16)
    # How many entries back into a feed each sync re-reads. No real feed has this
    # many entries, so the bound is a backstop rather than a restriction.
    sync_lookback_limit: Optional[int] = Field(default=None, ge=0, le=100_000)
    api_enabled: Optional[bool] = None
    # Notifications. notify_url / notify_token: a value replaces, "" clears,
    # absent leaves unchanged. They are credentials and never read back.
    notify_enabled: Optional[bool] = None
    notify_kind: Optional[str] = Field(default=None, max_length=16)
    notify_url: Optional[str] = Field(default=None, max_length=2048)
    notify_token: Optional[str] = Field(default=None, max_length=512)
    public_url: Optional[str] = Field(default=None, max_length=2048)

    @field_validator("notify_kind")
    @classmethod
    def _notify_kind_known(cls, v):
        from app.notifications import KINDS
        if v is not None and v not in KINDS:
            raise ValueError("notify_kind must be one of " + ", ".join(KINDS))
        return v

    @field_validator("notify_url", "public_url")
    @classmethod
    def _http_url_or_empty(cls, v):
        if v is None:
            return v
        v = v.strip()
        if v == "":
            return v
        from app.utils import validate_http_url
        validate_http_url(v)   # raises ValueError → 422
        return v


class UserSettingsOut(BaseModel):
    """What a non-admin account sees of settings: only what is theirs, plus
    the instance timezone read-only (every date on every page is rendered in it)."""
    timezone: str = "UTC"
    theme: str = "midnight"
    default_play_order: str = "oldest"
    auto_played_threshold: int = 95
    show_suggested_listening: bool = True
    episode_page_size: Optional[int] = 10000
    auto_download_new: bool = True
    autoclean_enabled: bool = False
    autoclean_mode: str = "unplayed"
    keep_latest: Optional[int] = None
    keep_unplayed: bool = True
    filename_date_prefix: bool = True
    filename_episode_number: bool = True
    organize_by_year: bool = True
    save_xml: bool = True
    default_id3_mapping: dict[str, str] = {}


class GlobalSettingsOut(GlobalSettingsBase):
    id: int
    # Computed in the settings router: whether a destination/token is saved,
    # and the destination's host so the form can say where messages go.
    notify_url_set: bool = False
    notify_url_host: Optional[str] = None
    notify_token_set: bool = False

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# API keys
# ---------------------------------------------------------------------------

class ApiKeyCreate(BaseModel):
    name: str = Field(max_length=200)

    @field_validator("name")
    @classmethod
    def name_not_empty(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Name must not be empty")
        return v


class ApiKeyRename(BaseModel):
    name: str = Field(max_length=200)

    @field_validator("name")
    @classmethod
    def name_not_empty(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Name must not be empty")
        return v


class ApiKeyOut(BaseModel):
    id: int
    name: str
    key_prefix: str
    created_at: datetime
    last_used_at: Optional[datetime] = None

    # The account it acts as, who issued it, and where it was last
    # seen. created_by_admin is true for a key an admin minted on the user's
    # behalf (the Users page), false for one the user made.
    user_id: Optional[int] = None
    created_by: Optional[int] = None
    last_used_ip: Optional[str] = None
    last_used_user_agent: Optional[str] = None
    created_by_admin: bool = False

    model_config = {"from_attributes": True}

    @model_validator(mode="after")
    def _issued_by(self):
        self.created_by_admin = (self.created_by is not None and self.user_id is not None
                                 and self.created_by != self.user_id)
        return self


class ApiKeyCreated(ApiKeyOut):
    # Only the create endpoint returns this. The plaintext is never stored, so
    # this is the one and only time it can be read.
    key: str


class ApiKeyPurgeResult(BaseModel):
    revoked: int


# ---------------------------------------------------------------------------
# Feeds
# ---------------------------------------------------------------------------

class FeedCreate(BaseModel):
    # Bounded like every other stored string: the cost of an oversized value
    # here outlives the request that carried it.
    url: str = Field(max_length=2048)
    download_all: bool = False
    title_override: Optional[str] = Field(default=None, max_length=500)
    # Set only after the user has been shown the folder-already-exists prompt and
    # has chosen to go ahead. Without it the add is refused with a 409 so the
    # decision is never made on their behalf.
    allow_existing_folder: bool = False

    @field_validator("url")
    @classmethod
    def url_not_empty(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("URL must not be empty")
        return v


class ManualFeedCreate(BaseModel):
    title: str = Field(max_length=500)
    # See FeedCreate.allow_existing_folder.
    allow_existing_folder: bool = False

    @field_validator("title")
    @classmethod
    def title_not_empty(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Title must not be empty")
        return v


class FeedUpdate(BaseModel):
    title: Optional[str] = Field(default=None, max_length=500)
    url: Optional[str] = Field(default=None, max_length=2048)
    active: Optional[bool] = None
    download_path: Optional[str] = Field(default=None, max_length=4096)
    # Minutes. Zero or negative would be a busy scheduler loop; the read path in
    # app/scheduler.py already floors it, and this stops it being stored at all.
    check_interval: Optional[int] = Field(default=None, ge=1, le=60 * 24 * 366)
    filename_date_prefix: Optional[bool] = None
    filename_episode_number: Optional[bool] = None
    organize_by_year: Optional[bool] = None
    save_xml: Optional[bool] = None
    id3_enabled: Optional[bool] = None
    id3_field_mapping: Optional[dict[str, str]] = None
    podcast_group: Optional[str] = Field(default=None, max_length=500)
    auto_download_new: Optional[bool] = None
    episode_number_start: Optional[int] = Field(default=None, ge=0, le=1_000_000)
    custom_image_url: Optional[str] = Field(default=None, max_length=2048)
    keep_latest: Optional[int] = Field(default=None, ge=0, le=100_000)
    keep_unplayed: Optional[bool] = None
    autoclean_enabled: Optional[bool] = None
    autoclean_mode: Optional[str] = Field(default=None, max_length=32)
    autoclean_exclude: Optional[bool] = None
    # 'newest' (default) or 'oldest' = listen in order (story / serial).
    play_order: Optional[str] = None
    # Not a Feed column. Set only after the user has been shown the
    # folder-already-exists prompt for a podcast_group rename and chosen to proceed;
    # update_feed() pops it before applying the rest of the fields.
    allow_existing_folder: bool = False

    @field_validator("play_order")
    @classmethod
    def _play_order_known(cls, v):
        if v is None:
            return v
        if v not in ("newest", "oldest"):
            raise ValueError("play_order must be 'newest' or 'oldest'")
        return v


class NextUpOut(BaseModel):
    """What "Continue" would play for a listen-in-order feed."""
    episode_id: int
    seq_number: Optional[int] = None
    title: Optional[str] = None
    position_seconds: int = 0
    resume: bool = False          # True when picking up mid-episode


class FeedOut(BaseModel):
    id: int
    title: Optional[str]
    url: str
    description: Optional[str]
    image_url: Optional[str]
    website_url: Optional[str]
    author: Optional[str]
    language: Optional[str]
    category: Optional[str]
    download_path: Optional[str]
    check_interval: Optional[int]
    filename_date_prefix: Optional[bool]
    filename_episode_number: Optional[bool]
    organize_by_year: Optional[bool]
    save_xml: Optional[bool]
    id3_enabled: bool
    id3_field_mapping: dict[str, str]
    active: bool
    last_checked: Optional[datetime]
    last_error: Optional[str]
    created_at: datetime
    updated_at: datetime
    podcast_group: Optional[str]
    primary_feed_id: Optional[int]
    auto_download_new: Optional[bool]
    episode_number_start: int = 1
    custom_image_url: Optional[str] = None
    # Computed
    episode_count: int = 0
    downloaded_count: int = 0
    available_count: int = 0           # pending + failed (not yet downloaded)
    unplayed_available_count: int = 0  # pending + failed + not played + not partially played
    skipped_count: int = 0             # duplicates suppressed at sync time
    hidden_count: int = 0              # user-hidden episodes
    unplayed_count: int = 0            # downloaded + not played
    needs_rename: bool = False  # downloaded episodes with outdated filenames
    initial_sync_complete: bool = False
    has_custom_cover: bool = False  # True when a local cover.jpg or custom_image_url is set
    last_download_at: Optional[datetime] = None  # most recent episode download_date across this feed
    keep_latest: Optional[int] = None
    podcast_folder: Optional[str] = None  # effective on-disk folder for this podcast
    keep_unplayed: bool = True
    autoclean_enabled: bool = False
    autoclean_mode: Optional[str] = None
    autoclean_exclude: bool = False
    play_order: str = "oldest"
    # Only filled by GET /api/feeds/{id} for play_order == 'oldest'.
    next_up: Optional[NextUpOut] = None
    # Who owns it and what the caller may do with it. For a
    # podcast shared with the caller, url is reduced to its origin and
    # download_path / podcast_folder are withheld.
    owner_id: Optional[int] = None
    owner_username: Optional[str] = None
    is_owner: bool = True
    permissions: dict[str, bool] = {}
    # Owner only: who it is shared with and what they may do. Null for a
    # sharee, who does not learn who else listens.
    shared_with: Optional[list[dict]] = None

    model_config = {"from_attributes": True}

    @field_validator("play_order", mode="before")
    @classmethod
    def _play_order_default(cls, v):
        return v or "oldest"


# ---------------------------------------------------------------------------
# Episodes
# ---------------------------------------------------------------------------

class EpisodeOut(BaseModel):
    id: int
    feed_id: int
    title: Optional[str]
    guid: str
    enclosure_url: Optional[str]
    # Whether there is something to download. Sharees never get the URL
    # itself (see redact_for_sharee), so clients ask this instead.
    has_enclosure: bool = False
    enclosure_type: Optional[str]
    enclosure_length: Optional[int]
    published_at: Optional[datetime]
    description: Optional[str]
    duration: Optional[str]
    episode_number: Optional[int]
    season_number: Optional[int]
    episode_image_url: Optional[str]
    author: Optional[str]
    link: Optional[str]
    status: str
    file_size: Optional[int]
    download_progress: int
    download_date: Optional[datetime]
    error_message: Optional[str]
    hidden: bool = False
    seq_number: Optional[int] = None
    seq_number_locked: bool = False
    filename_outdated: bool = False
    custom_id3_tags: Optional[dict] = None
    id3_tags_outdated: bool = False
    imported: bool = False
    custom_image_url: Optional[str] = None
    file_missing: bool = False
    played: bool = False
    play_position_seconds: int = 0
    last_played_at: Optional[datetime] = None
    date_is_approximate: bool = False
    created_at: datetime
    # Feed info for list views
    feed_title: Optional[str] = None
    feed_play_order: Optional[str] = None   # 'newest' | 'oldest' (listen in order)
    feed_image_url: Optional[str] = None
    # What the caller may do with this episode's podcast (see FeedOut.permissions).
    permissions: dict[str, bool] = {}

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# Playlists
# ---------------------------------------------------------------------------

# --- Smart playlist rules -------------------------------------------------
# A saved query.  Every present condition must hold (AND); absent ones are
# "any".  Kept deliberately small so the phone can evaluate the same rules
# offline over its local episode table.  Unknown keys are rejected so a typo
# never silently widens a list.

    @model_validator(mode="after")
    def _note_enclosure(self):
        self.has_enclosure = self.has_enclosure or bool(self.enclosure_url)
        return self


class SmartFeedsRule(BaseModel):
    model_config = {"extra": "forbid"}
    mode: str = "include"                       # 'include' | 'exclude'
    ids: list[int] = Field(default_factory=list, max_length=500)

    @field_validator("mode")
    @classmethod
    def _mode_known(cls, v):
        if v not in ("include", "exclude"):
            raise ValueError("feeds.mode must be 'include' or 'exclude'")
        return v


class SmartPublishedRule(BaseModel):
    model_config = {"extra": "forbid"}
    within_days: Optional[int] = Field(default=None, ge=1, le=3650)
    after: Optional[str] = Field(default=None, max_length=10)    # YYYY-MM-DD
    before: Optional[str] = Field(default=None, max_length=10)   # YYYY-MM-DD

    @field_validator("after", "before")
    @classmethod
    def _iso_date(cls, v):
        if v is None:
            return v
        try:
            datetime.strptime(v, "%Y-%m-%d")
        except ValueError:
            raise ValueError("dates must be YYYY-MM-DD")
        return v


class SmartDurationRule(BaseModel):
    model_config = {"extra": "forbid"}
    min_minutes: Optional[int] = Field(default=None, ge=0, le=100_000)
    max_minutes: Optional[int] = Field(default=None, ge=1, le=100_000)


SMART_PLAYED = ("unplayed", "in_progress", "played", "any")
SMART_SORTS = ("oldest", "newest", "shortest", "longest")


class SmartRules(BaseModel):
    model_config = {"extra": "forbid"}
    feeds: Optional[SmartFeedsRule] = None
    played: str = "unplayed"
    published: Optional[SmartPublishedRule] = None
    duration: Optional[SmartDurationRule] = None
    title_contains: Optional[str] = Field(default=None, max_length=200)
    sort: str = "oldest"
    limit: Optional[int] = Field(default=None, ge=1, le=1000)

    @field_validator("played")
    @classmethod
    def _played_known(cls, v):
        if v not in SMART_PLAYED:
            raise ValueError("played must be one of " + ", ".join(SMART_PLAYED))
        return v

    @field_validator("sort")
    @classmethod
    def _sort_known(cls, v):
        if v not in SMART_SORTS:
            raise ValueError("sort must be one of " + ", ".join(SMART_SORTS))
        return v


PLAYLIST_TYPES = ("custom", "smart")     # 'custom' is shown to people as "Manual"


class PlaylistCreate(BaseModel):
    # Bounded because these are stored: without a limit a client can write an
    # arbitrarily large string into the database, where the cost outlives the
    # request. Same reasoning as SetImageBody in app/routers/episodes.py.
    name: str = Field(max_length=500)
    description: Optional[str] = Field(default=None, max_length=5000)
    type: str = Field(default="custom", max_length=32)   # 'custom' (manual) | 'smart' — fixed for life
    rules: Optional[SmartRules] = None                   # required for smart, forbidden for manual

    @field_validator("type")
    @classmethod
    def _type_known(cls, v):
        if v not in PLAYLIST_TYPES:
            raise ValueError("type must be 'custom' (manual) or 'smart'")
        return v

    @model_validator(mode="after")
    def _rules_match_type(self):
        if self.type == "smart" and self.rules is None:
            raise ValueError("a smart playlist needs rules")
        if self.type == "custom" and self.rules is not None:
            raise ValueError("a manual playlist cannot have rules")
        return self


class PlaylistUpdate(BaseModel):
    name: Optional[str] = Field(default=None, max_length=500)
    description: Optional[str] = Field(default=None, max_length=5000)
    rules: Optional[SmartRules] = None                   # smart playlists only


class PlaylistEpisodeOut(BaseModel):
    episode_id: int
    position: int
    added_at: datetime
    episode: "EpisodeOut"

    model_config = {"from_attributes": True}


class PlaylistOut(BaseModel):
    id: int
    name: str
    description: Optional[str] = None
    type: str                                  # 'custom' (manual) | 'smart'
    feed_id: Optional[int] = None              # legacy, unused
    filter: str = "unplayed"                   # legacy, unused
    rules: Optional[dict] = None               # smart playlists only
    is_system: bool = False                    # built-in ("Get Caught Up")
    created_at: datetime
    episode_count: int = 0
    total_seconds: int = 0

    model_config = {"from_attributes": True}

    # The column holds JSON text; the API speaks objects.
    @field_validator("rules", mode="before")
    @classmethod
    def _rules_from_json(cls, v):
        if isinstance(v, str):
            import json
            try:
                return json.loads(v) if v else None
            except ValueError:
                return None
        return v


class SmartPreviewOut(BaseModel):
    count: int
    total_seconds: int
    sample: list[dict]


class PlaylistEpisodeAdd(BaseModel):
    episode_id: int


class PlaylistReorder(BaseModel):
    # The playlist's full ordering, so the ceiling has to clear the largest real
    # playlist — MAX_BULK_IDS would be wrong here, since this is not a batch of
    # work but a complete list, and truncating it would silently reorder into the
    # wrong shape. MAX_PAGE_SIZE is the same "episode records in one request"
    # budget the list endpoints use.
    #
    # Ids not already in the playlist are ignored by the handler, so an oversized
    # body was never dangerous — just unbounded work to no effect.
    episode_ids: list[int] = Field(max_length=MAX_PAGE_SIZE)


# ---------------------------------------------------------------------------
# Player state
# ---------------------------------------------------------------------------

class PlayerStateOut(BaseModel):
    current_episode_id: Optional[int] = None
    context_type: Optional[str] = None
    context_id: Optional[int] = None
    context_filter: Optional[str] = None
    current_episode: Optional["EpisodeOut"] = None
    queue: list["EpisodeOut"] = []
    queue_position: Optional[int] = None   # index of current episode in queue

    model_config = {"from_attributes": True}


class PlayerPlayRequest(BaseModel):
    context_type: str              # 'feed' | 'playlist'
    context_id: int                # feed id or playlist id
    episode_id: Optional[int] = None   # if omitted, smart-start logic applies
    context_filter: str = "unplayed"   # only used when context_type='feed'

    @field_validator("context_type")
    @classmethod
    def _context_type_known(cls, v):
        if v not in ("feed", "playlist"):
            raise ValueError("context_type must be 'feed' or 'playlist'")
        return v


# ---------------------------------------------------------------------------
# System status
# ---------------------------------------------------------------------------

class LimitsOut(BaseModel):
    """The ceilings this server enforces, so clients need not assume them.

    Every value mirrors a constant in app/limits.py. A client that reads these
    sizes its requests to whatever the server it is actually talking to will
    accept, rather than to a number compiled into the client months earlier —
    which is how the two drift apart and requests start coming back 422.

    Fields are additive only. A client written against an older shape must keep
    working, so nothing here is ever removed or narrowed in meaning.
    """

    max_page_size: int
    max_ids_in_url: int
    max_bulk_ids: int
    max_index_ids: int
    max_search_len: int
    max_request_bytes: int


class StatusOut(BaseModel):
    scheduler_running: bool
    download_queue_size: int
    active_downloads: int
    podcasts_total: int
    feeds_total: int
    episodes_total: int
    episodes_downloaded: int
    episodes_failed: int = 0
    storage_bytes: int
    version: str = "1.0.0"
    syncing_count: int = 0
    next_sync_at: Optional[datetime] = None
    importing_count: int = 0   # active file-import jobs
    scanning: bool = False     # startup folder scan in progress
    downloading_feed_ids: list[int] = []  # primary feed IDs with queued/active downloads
    syncing_feed_ids: list[int] = []      # feed IDs currently syncing (active + pending)
    xml_regenerating: bool = False        # complete-feed.xml rebuild in progress
    opml_generating: bool = False         # OPML export in progress
    autoclean_running: bool = False       # auto-cleanup job in progress
    download_window_paused: bool = False  # downloads paused (outside window)
    download_window_next_open: Optional[datetime] = None  # next time window opens


# ---------------------------------------------------------------------------
# ID3 field mapping helpers (returned by the API for UI dropdowns)
# ---------------------------------------------------------------------------

class ID3TagInfo(BaseModel):
    tag: str
    label: str


class RSSSourceInfo(BaseModel):
    field: str
    label: str


# ---------------------------------------------------------------------------
# File import
# ---------------------------------------------------------------------------

class ImportFilesRequest(BaseModel):
    directory: str
    rename_files: bool = True
    organize_by_year: Optional[bool] = None
    date_prefix: Optional[bool] = None
    ep_num_prefix: Optional[bool] = None
    save_as_defaults: bool = False


# ---------------------------------------------------------------------------
# Staged import (preview + commit)
# ---------------------------------------------------------------------------

class ImportPreviewRequest(BaseModel):
    directory: str
    filename_format: Optional[str] = None


class ImportStageItem(BaseModel):
    path: str
    episode_id: Optional[int] = None  # None → create new episode
    skip: bool = False
    # Only the fields the user actually edited in the review table:
    # {title, date (YYYY-MM-DD), date_is_approximate, episode_number, season_number}.
    # These are the only values that ever replace RSS metadata on an existing
    # episode; a user-entered episode_number also pins the sequence number.
    overrides: Optional[dict] = None
    # Legacy hint fields (older clients).  Ignored for existing episodes and
    # only used when creating a new one and they differ from what was parsed.
    title: Optional[str] = None
    date: Optional[str] = None
    episode_number: Optional[int] = None
    season_number: Optional[int] = None


class ImportStageRequest(BaseModel):
    items: list[ImportStageItem]
    filename_format: Optional[str] = None
