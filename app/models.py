from datetime import datetime
from sqlalchemy import (
    Column, Integer, String, Boolean, DateTime,
    ForeignKey, JSON, Text, BigInteger, Index, UniqueConstraint,
)
from sqlalchemy.orm import relationship
from app.database import Base

# Which RSS field fills each ID3 frame, for settings that don't choose.
DEFAULT_ID3_MAPPING: dict[str, str] = {
    "TIT2": "episode.title",
    "TPE1": "episode.author",
    "TALB": "feed.title",
    "TDRC": "episode.published",
    "TRCK": "episode.episode_number",
    "TPOS": "episode.season_number",
    "TCON": "feed.category",
    "COMM": "episode.description",
    "APIC": "episode.image",
    "TPUB": "feed.author",
}


class User(Base):
    """An account. Exactly one row has storage_root == '' — the root admin,
    whose library lives at the download root (so an upgraded library stays
    where it is). Everyone else is sandboxed under users/<username>/."""
    __tablename__ = "users"

    id = Column(Integer, primary_key=True)
    # Unique case-insensitively (index ux_users_username_nocase, app/database.py).
    username = Column(String(64), nullable=False)
    # NULL = cannot log in (the root admin on an instance that never set a password).
    password_hash = Column(String, nullable=True)
    role = Column(String, nullable=False, default="user")            # 'admin' | 'user'
    is_active = Column(Boolean, nullable=False, default=True)
    # Relative to the download root; '' for the root admin, 'users/<username>'
    # for everyone else. Fixed at creation: a rename never moves files.
    storage_root = Column(String, nullable=False, default="")
    # Admin-granted permissions. Admins always have both.
    can_create_api_keys = Column(Boolean, nullable=False, default=False)
    can_import = Column(Boolean, nullable=False, default=False)
    # Set when an admin hands over a temporary password.
    must_change_password = Column(Boolean, nullable=False, default=False)
    failed_login_count = Column(Integer, nullable=False, default=0)
    locked_until = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    last_login_at = Column(DateTime, nullable=True)
    last_login_ip = Column(String(64), nullable=True)
    last_login_user_agent = Column(String(256), nullable=True)

    settings = relationship("UserSettings", uselist=False, cascade="all, delete-orphan",
                            passive_deletes=True)

    @property
    def is_root_admin(self) -> bool:
        return self.storage_root == ""


# The per-user settings. Same names, types and defaults as the matching
# GlobalSettings columns, so either row can be read through one interface
# (app.users.effective_settings).
class UserSettings(Base):
    __tablename__ = "user_settings"

    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    theme = Column(String, default="midnight")
    default_play_order = Column(String, default="oldest")
    auto_played_threshold = Column(Integer, default=95)
    show_suggested_listening = Column(Boolean, default=True)
    episode_page_size = Column(Integer, default=10000)
    auto_download_new = Column(Boolean, default=True)
    autoclean_enabled = Column(Boolean, default=False)
    autoclean_mode = Column(String, default="unplayed")
    keep_latest = Column(Integer, nullable=True)
    keep_unplayed = Column(Boolean, default=True)
    filename_date_prefix = Column(Boolean, default=True)
    filename_episode_number = Column(Boolean, default=True)
    organize_by_year = Column(Boolean, default=True)
    save_xml = Column(Boolean, default=True)
    default_id3_mapping = Column(JSON, default=dict)


# Names of the settings that live per user (see UserSettings). Everything else
# on GlobalSettings is instance-wide and admin-only.
USER_SETTING_FIELDS = tuple(c.name for c in UserSettings.__table__.columns if c.name != "user_id")


class GlobalSettings(Base):
    __tablename__ = "global_settings"

    id = Column(Integer, primary_key=True, index=True)
    download_path = Column(String, default="/downloads")
    check_interval = Column(Integer, default=60)       # minutes
    filename_date_prefix = Column(Boolean, default=True)
    filename_episode_number = Column(Boolean, default=True)
    organize_by_year = Column(Boolean, default=True)
    save_xml = Column(Boolean, default=True)
    max_concurrent_downloads = Column(Integer, default=2)
    auto_download_new = Column(Boolean, default=True)
    # Default ID3 mapping used when a feed enables ID3 but has no custom mapping
    default_id3_mapping = Column(JSON, default=dict)
    # How many log entries to keep in the in-memory ring buffer
    log_max_entries = Column(Integer, default=1000)
    # Max episodes shown per feed page before "Load more"
    episode_page_size = Column(Integer, default=10000)
    # Auto-cleanup: keep only the N most recent downloaded episodes globally (None = disabled)
    keep_latest = Column(Integer, nullable=True)
    # When True, unplayed episodes are exempt from keep_latest cleanup
    keep_unplayed = Column(Boolean, default=True, nullable=True)
    # Mark episode as played when this % of duration has been listened to (0 = disabled, default 90)
    auto_played_threshold = Column(Integer, default=95)
    # UI color theme
    theme = Column(String, default="midnight")
    # Dashboard panels
    show_suggested_listening = Column(Boolean, default=True)
    # Listening order new podcasts start with: 'newest' (latest episode first)
    # or 'oldest' (chronological, like a story). A feed with play_order NULL
    # inherits this; a feed the user set explicitly keeps its own value.
    default_play_order = Column(String, default="oldest")
    # First-run setup wizard
    setup_complete = Column(Boolean, default=False)
    # Authentication
    auth_enabled = Column(Boolean, default=False)
    auth_username = Column(String, nullable=True)
    auth_password_hash = Column(String, nullable=True)
    # IANA timezone name used for filename date formatting and year folders
    timezone = Column(String, default="UTC")
    # Scheduled daily XML regeneration (rebuild complete-feed.xml for all feeds)
    scheduled_xml_enabled = Column(Boolean, default=True)
    scheduled_xml_time = Column(String, default="00:00")
    # Scheduled daily OPML export to download folder root
    scheduled_opml_enabled = Column(Boolean, default=True)
    scheduled_opml_time = Column(String, default="00:00")
    # Daily sync mode (replaces interval-based sync when enabled)
    scheduled_sync_enabled = Column(Boolean, default=False)
    scheduled_sync_time = Column(String, default="03:00")
    # Download window (restrict downloads to a time range; HH:MM in user's timezone)
    download_window_enabled = Column(Boolean, default=False)
    download_window_start = Column(String, default="21:00")
    download_window_end = Column(String, default="06:00")
    # Auto-cleanup: whether scheduled cleanup is enabled
    autoclean_enabled = Column(Boolean, default=False)
    # Auto-cleanup mode: "recent" = keep N most recent downloads; "unplayed" = delete all played
    autoclean_mode = Column(String, default="unplayed")
    # Scheduled time to run auto-cleanup (HH:MM in user's timezone)
    autoclean_time = Column(String, default="02:00")
    # Max RSS entries to inspect on non-initial syncs (0 = unlimited); prevents crawling
    # deep backlogs on every scheduled sync.  Does not apply to initial syncs or XML imports.
    sync_lookback_limit = Column(Integer, default=50)
    # External API master switch. When False every API key is rejected, including
    # the ones native clients hold. On by default: with no keys issued it grants
    # nobody anything, and it keeps native clients able to enrol themselves.
    api_enabled = Column(Boolean, default=True)

    # Outbound notifications (see app/notifications.py). notify_url and
    # notify_token are credentials (a webhook URL or ntfy topic *is* the
    # secret) and are never returned by the API — only "is set" and the host.
    notify_enabled = Column(Boolean, default=False)
    notify_kind = Column(String, nullable=True)      # ntfy | apprise | webhook | discord | slack
    notify_url = Column(String, nullable=True)
    notify_token = Column(String, nullable=True)
    # Where users reach this server (https://podcasts.example.com); lets
    # notifications link back to the podcast page. Optional.
    public_url = Column(String, nullable=True)


class AuthSession(Base):
    __tablename__ = "auth_sessions"

    id = Column(Integer, primary_key=True, index=True)
    token = Column(String, nullable=False, unique=True, index=True)
    # Nullable at the DDL level for the sake of the upgrade path; code treats a
    # session without a user as invalid.
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    expires_at = Column(DateTime, nullable=False)
    last_used_at = Column(DateTime, nullable=True)
    ip = Column(String(64), nullable=True)
    user_agent = Column(String(256), nullable=True)


class ApiKey(Base):
    __tablename__ = "api_keys"

    id = Column(Integer, primary_key=True, index=True)
    # User-supplied label so keys can be told apart in the settings list
    name = Column(String, nullable=False)
    # SHA-256 of the key. The plaintext is shown once at creation and never stored.
    key_hash = Column(String, nullable=False, unique=True, index=True)
    # Leading characters of the key, kept so the list can identify it without the secret
    key_prefix = Column(String, nullable=False)
    # The account the key acts as. A key can never do more than its user.
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True)
    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    last_used_at = Column(DateTime, nullable=True)
    last_used_ip = Column(String(64), nullable=True)
    last_used_user_agent = Column(String(256), nullable=True)


class Feed(Base):
    __tablename__ = "feeds"
    # A podcast can be followed by several people, each with their own row,
    # folder and files — so the URL is unique per owner, not per instance.
    __table_args__ = (UniqueConstraint("owner_id", "url", name="uq_feeds_owner_url"),)

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    title = Column(String, nullable=True)
    url = Column(String, nullable=False)
    description = Column(Text, nullable=True)
    image_url = Column(String, nullable=True)
    website_url = Column(String, nullable=True)
    author = Column(String, nullable=True)
    language = Column(String, nullable=True)
    category = Column(String, nullable=True)

    # Per-feed overrides (None = inherit global)
    download_path = Column(String, nullable=True)
    check_interval = Column(Integer, nullable=True)
    filename_date_prefix = Column(Boolean, nullable=True)
    filename_episode_number = Column(Boolean, nullable=True)
    organize_by_year = Column(Boolean, nullable=True)
    save_xml = Column(Boolean, nullable=True)

    # ID3 tagging
    id3_enabled = Column(Boolean, default=False)
    # Maps ID3 tag name -> RSS source field name
    id3_field_mapping = Column(JSON, default=dict)

    # Podcast grouping: feeds with the same group share a download folder
    podcast_group = Column(String, nullable=True)

    # Supplementary feed: if set, this feed's episodes go into the primary feed's folder
    primary_feed_id = Column(Integer, ForeignKey("feeds.id"), nullable=True, index=True)

    # Auto-download: None = inherit from GlobalSettings
    auto_download_new = Column(Boolean, nullable=True)

    # Episode numbering: sequence starts at this value (default 1)
    episode_number_start = Column(Integer, default=1, nullable=False)

    # False until the first background sync completes; used to suppress
    # auto-download on the initial batch of historical episodes
    initial_sync_complete = Column(Boolean, default=False)

    # When True, queue all episodes for download after the initial sync
    download_all_on_first_sync = Column(Boolean, default=False)

    # User-supplied cover art (overrides image_url from RSS)
    custom_image_url = Column(String, nullable=True)
    # Whether the RSS last came from a private address; decides whether the
    # URLs it names may too (app.netfetch.discovered_may_use_private).
    on_private_network = Column(Boolean, nullable=True)

    # Auto-cleanup: keep only the N most recent downloaded episodes (None = disabled)
    keep_latest = Column(Integer, nullable=True)
    # When True, unplayed episodes are exempt from keep_latest cleanup
    keep_unplayed = Column(Boolean, default=True, nullable=True)
    # Per-feed standalone autoclean (only active when global autoclean is disabled)
    autoclean_enabled = Column(Boolean, default=False, nullable=True)
    autoclean_mode = Column(String, nullable=True)  # "recent" | "unplayed"; None = inherit global
    # When True, this feed is skipped by the global scheduled autoclean job
    autoclean_exclude = Column(Boolean, default=False, nullable=True)

    # How "Play" treats this feed.  None/'newest' = start with the newest
    # unplayed episode (ordinary podcast).  'oldest' = listen in order: resume
    # where you left off, else the oldest unplayed, then keep going (a story
    # or serial).  Sync fills in 'oldest' from itunes:type=serial only while
    # this is still NULL, so a user's choice is never overridden.
    play_order = Column(String, nullable=True)

    # Status
    active = Column(Boolean, default=True)
    last_checked = Column(DateTime, nullable=True)
    last_error = Column(Text, nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    episodes = relationship(
        "Episode", back_populates="feed", cascade="all, delete-orphan",
        order_by="Episode.published_at.desc()",
    )
    # ORM-level cascade as well as the FK's: the ORM-only test fixture never
    # turns PRAGMA foreign_keys on.
    shares = relationship("FeedShare", cascade="all, delete-orphan", passive_deletes=True)


class FeedShare(Base):
    """A podcast one account lets another listen to. Rows attach to PRIMARY
    feeds only (supplementary feeds inherit). Every flag off = listen only;
    the owner alone can delete the feed or change who it is shared with."""
    __tablename__ = "feed_shares"
    __table_args__ = (UniqueConstraint("feed_id", "user_id", name="uq_feed_shares_feed_user"),)

    id = Column(Integer, primary_key=True)
    feed_id = Column(Integer, ForeignKey("feeds.id", ondelete="CASCADE"), nullable=False)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    granted_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=True)
    can_download = Column(Boolean, nullable=False, default=False)
    can_manage_files = Column(Boolean, nullable=False, default=False)
    can_edit_metadata = Column(Boolean, nullable=False, default=False)
    can_manage_feed = Column(Boolean, nullable=False, default=False)


class Episode(Base):
    __tablename__ = "episodes"

    id = Column(Integer, primary_key=True, index=True)
    # Indexed via the covering composite ix_episodes_feed_window created in
    # app/database.py — see the note there. A ForeignKey gets no index of its own
    # from SQLAlchemy or SQLite, and every per-feed query needs one.
    feed_id = Column(Integer, ForeignKey("feeds.id", ondelete="CASCADE"), nullable=False)

    # RSS fields
    title = Column(String, nullable=True)
    guid = Column(String, nullable=False)
    enclosure_url = Column(String, nullable=True)
    enclosure_type = Column(String, nullable=True)   # e.g. audio/mpeg
    enclosure_length = Column(BigInteger, nullable=True)
    published_at = Column(DateTime, nullable=True)
    date_is_approximate = Column(Boolean, default=False, nullable=False)
    description = Column(Text, nullable=True)
    duration = Column(String, nullable=True)
    episode_number = Column(Integer, nullable=True)
    season_number = Column(Integer, nullable=True)
    episode_image_url = Column(String, nullable=True)
    author = Column(String, nullable=True)
    link = Column(String, nullable=True)

    # Download state
    # pending | queued | downloading | downloaded | failed | skipped
    status = Column(String, default="pending", nullable=False, index=True)
    file_path = Column(String, nullable=True)
    file_size = Column(BigInteger, nullable=True)
    download_progress = Column(Integer, default=0)  # 0-100
    download_date = Column(DateTime, nullable=True)
    queued_at = Column(DateTime, nullable=True)
    error_message = Column(Text, nullable=True)

    # User-supplied cover art (overrides episode_image_url from RSS)
    custom_image_url = Column(String, nullable=True)

    # Episode management
    hidden = Column(Boolean, default=False, index=True)  # user-suppressed duplicate
    seq_number = Column(Integer, nullable=True)      # sequential number across podcast group
    seq_number_locked = Column(Boolean, default=False)  # if True, seq_number is a manual override
    filename_outdated = Column(Boolean, default=False)  # seq_number changed; file needs renaming
    custom_id3_tags = Column(JSON, nullable=True)   # per-episode tag overrides {TAG: value}
    id3_tags_outdated = Column(Boolean, default=False)  # custom tags set but not yet written to file
    imported = Column(Boolean, default=False)  # True when episode file was imported (not downloaded from RSS)

    # Playback state (played, position, last played) is per listener and lives
    # in EpisodeUserState. The old episodes.played / play_position_seconds /
    # last_played_at columns still exist in upgraded databases, zeroed and
    # unread; they are deliberately absent from this model so a stale shared
    # value can never be serialised by mistake.

    created_at = Column(DateTime, default=datetime.utcnow)

    feed = relationship("Feed", back_populates="episodes")


class EpisodeUserState(Base):
    """One listener's state for one episode. Rows exist only once an episode
    has been touched (played, position > 0, or last_played_at set), so the
    table stays small; absence means "never played"."""
    __tablename__ = "episode_user_state"
    __table_args__ = (
        # Cascade speed: deleting a feed deletes its episodes, and SQLite checks
        # this table for each one.
        Index("ix_eus_episode", "episode_id"),
        # "My activity" queries: continue listening, in-progress counts, resume.
        Index("ix_eus_user_activity", "user_id", "played", "last_played_at"),
        # The composite PK is the clustered storage, so a (user, episode) probe
        # reads the row without a second lookup.
        {"sqlite_with_rowid": False},
    )

    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    episode_id = Column(Integer, ForeignKey("episodes.id", ondelete="CASCADE"), primary_key=True)
    played = Column(Boolean, nullable=False, default=False)
    play_position_seconds = Column(Integer, nullable=False, default=0)
    last_played_at = Column(DateTime, nullable=True)


class Playlist(Base):
    __tablename__ = "playlists"

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String, nullable=False)
    description = Column(Text, nullable=True)
    # 'custom' (shown as "Manual") playlists use PlaylistEpisode rows; 'smart'
    # playlists are computed live from `rules` (JSON, see schemas.SmartRules).
    # The kind is chosen at creation and never changes.  The old 'feed' kind was
    # migrated into 'smart' (a single "podcast is" condition).
    type = Column(String, nullable=False)          # 'custom' | 'smart'
    feed_id = Column(Integer, ForeignKey("feeds.id", ondelete="CASCADE"), nullable=True)   # legacy
    filter = Column(String, default="unplayed")    # legacy ('all' | 'unplayed')
    rules = Column(Text, nullable=True)            # JSON, smart playlists only
    # Built-in playlists ("Catch up") cannot be deleted or renamed; rules can change.
    is_system = Column(Boolean, default=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    episodes = relationship("PlaylistEpisode", back_populates="playlist",
                            order_by="PlaylistEpisode.position", cascade="all, delete-orphan")


class PlaylistEpisode(Base):
    __tablename__ = "playlist_episodes"

    id = Column(Integer, primary_key=True, index=True)
    playlist_id = Column(Integer, ForeignKey("playlists.id", ondelete="CASCADE"), nullable=False)
    episode_id = Column(Integer, ForeignKey("episodes.id", ondelete="CASCADE"), nullable=False)
    position = Column(Integer, nullable=False)
    added_at = Column(DateTime, default=datetime.utcnow)

    playlist = relationship("Playlist", back_populates="episodes")
    episode = relationship("Episode")


class PlayerState(Base):
    """What each user is listening to: one row per user, keyed by user_id."""
    __tablename__ = "player_state"

    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    current_episode_id = Column(Integer, ForeignKey("episodes.id", ondelete="SET NULL"), nullable=True)
    context_type = Column(String, nullable=True)   # 'feed' | 'playlist'
    context_id = Column(Integer, nullable=True)    # feed_id or playlist_id
    context_filter = Column(String, nullable=True) # 'all' | 'unplayed' (for feed context)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    current_episode = relationship("Episode")
