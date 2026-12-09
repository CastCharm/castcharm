from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker, DeclarativeBase
from app.config import settings
from app.limits import WORKER_THREADS


# Pool sizing follows from how FastAPI runs this app, not from how many users
# there are. Every sync endpoint runs in anyio's worker threadpool and holds a
# connection for the life of its request, so the number of connections that can
# be wanted at once is WORKER_THREADS plus the handful of background threads —
# download workers and the scheduler — that open their own sessions.
#
# SQLAlchemy's stock pool is 5 + 10 overflow = 15. Under that, a burst of
# concurrent requests ran the pool dry, callers blocked for pool_timeout (30s by
# default) and then 500'd, and a transient spike became a stall long enough that
# the queue never drained.
#
# So the pool is derived from the thread ceiling rather than guessed at: sized
# above it by design, which is what makes exhaustion impossible rather than
# merely unlikely. Excess load queues for a worker thread — where waiting is
# cheap and bounded — instead of queueing for a connection.
_BACKGROUND_DB_USERS = 8

engine = create_engine(
    settings.database_url,
    connect_args={"check_same_thread": False},
    pool_size=WORKER_THREADS + _BACKGROUND_DB_USERS,
    max_overflow=8,
    # Short, because with the pool sized above demand, hitting this at all means
    # something is wrong. Failing fast sheds load; a 30s block does not.
    pool_timeout=10,
)

# Enable WAL mode and foreign keys for SQLite
@event.listens_for(engine, "connect")
def set_sqlite_pragma(dbapi_conn, connection_record):
    cursor = dbapi_conn.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    # SQLite keeps a page cache per connection, and the pool holds many
    # connections open. At the 2 MB default that is tens of megabytes of cache
    # sitting behind an idle pool — real money on a 512 MB box, and of little use
    # here because WAL already lets readers work without blocking each other.
    # Negative means KiB rather than pages.
    cursor.execute("PRAGMA cache_size=-1024")
    cursor.close()


SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    pass


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db():
    from app import models  # noqa: F401
    Base.metadata.create_all(bind=engine)
    _migrate_db()


def _migrate_db():
    """Add columns introduced after initial schema without dropping existing data."""
    migrations = [
        ("global_settings", "auto_download_new",       "BOOLEAN DEFAULT 1"),
        ("global_settings", "filename_episode_number", "BOOLEAN DEFAULT 1"),
        ("feeds", "podcast_group",                     "VARCHAR"),
        ("feeds", "primary_feed_id",                   "INTEGER REFERENCES feeds(id)"),
        ("feeds", "auto_download_new",                 "BOOLEAN"),
        ("feeds", "initial_sync_complete",             "BOOLEAN DEFAULT 0"),
        ("feeds", "filename_episode_number",           "BOOLEAN"),
        ("feeds", "episode_number_start",              "INTEGER DEFAULT 1"),
        ("feeds", "custom_image_url",                  "VARCHAR"),
        ("episodes", "custom_image_url",               "VARCHAR"),
        ("episodes", "hidden",                         "BOOLEAN DEFAULT 0"),
        ("episodes", "seq_number",                     "INTEGER"),
        ("episodes", "seq_number_locked",              "BOOLEAN DEFAULT 0"),
        ("episodes", "filename_outdated",              "BOOLEAN DEFAULT 0"),
        ("episodes", "custom_id3_tags",               "JSON"),
        ("episodes", "id3_tags_outdated",             "BOOLEAN DEFAULT 0"),
        ("global_settings", "log_max_entries",         "INTEGER DEFAULT 500"),
        ("global_settings", "episode_page_size",         "INTEGER DEFAULT 10000"),
        ("global_settings", "keep_latest",              "INTEGER"),
        ("global_settings", "keep_unplayed",            "BOOLEAN DEFAULT 1"),
        ("feeds",           "keep_latest",              "INTEGER"),
        ("feeds",           "keep_unplayed",            "BOOLEAN DEFAULT 1"),
        ("global_settings", "auto_played_threshold",     "INTEGER DEFAULT 95"),
        # (episodes.played and friends are not added: listening state is per
        # user, in episode_user_state. Old databases keep the columns, zeroed.)
        ("feeds",           "download_all_on_first_sync", "BOOLEAN DEFAULT 0"),
        ("episodes",        "date_is_approximate",        "BOOLEAN DEFAULT 0"),
        ("global_settings", "theme",                      "VARCHAR DEFAULT 'midnight'"),
        ("global_settings", "show_suggested_listening",   "BOOLEAN DEFAULT 1"),
        # Existing installs are already set up — default 1 so wizard doesn't appear for them.
        # Fresh installs get setup_complete=False from the model default (column created by
        # create_all before this migration runs, so ALTER TABLE is a no-op on fresh DBs).
        ("global_settings", "setup_complete",              "BOOLEAN DEFAULT 1"),
        ("global_settings", "auth_enabled",                "BOOLEAN DEFAULT 0"),
        ("global_settings", "auth_username",               "VARCHAR"),
        ("global_settings", "auth_password_hash",          "VARCHAR"),
        ("episodes",        "queued_at",                   "DATETIME"),
        ("global_settings", "timezone",                    "VARCHAR DEFAULT 'UTC'"),
        ("global_settings", "scheduled_xml_enabled",        "BOOLEAN DEFAULT 1"),
        ("global_settings", "scheduled_xml_time",           "VARCHAR DEFAULT '00:00'"),
        ("global_settings", "scheduled_opml_enabled",       "BOOLEAN DEFAULT 1"),
        ("global_settings", "scheduled_opml_time",          "VARCHAR DEFAULT '00:00'"),
        ("global_settings", "scheduled_sync_enabled",       "BOOLEAN DEFAULT 0"),
        ("global_settings", "scheduled_sync_time",          "VARCHAR DEFAULT '03:00'"),
        ("global_settings", "download_window_enabled",      "BOOLEAN DEFAULT 0"),
        ("global_settings", "download_window_start",        "VARCHAR DEFAULT '21:00'"),
        ("global_settings", "download_window_end",          "VARCHAR DEFAULT '06:00'"),
        ("global_settings", "autoclean_enabled",             "BOOLEAN DEFAULT 0"),
        ("global_settings", "autoclean_mode",               "VARCHAR DEFAULT 'recent'"),
        ("global_settings", "autoclean_time",               "VARCHAR DEFAULT '02:00'"),
        ("feeds",           "autoclean_enabled",             "BOOLEAN DEFAULT 0"),
        ("feeds",           "autoclean_mode",                "VARCHAR"),
        ("feeds",           "autoclean_exclude",             "BOOLEAN DEFAULT 0"),
        ("feeds",           "play_order",                    "VARCHAR"),
        ("global_settings", "sync_lookback_limit",           "INTEGER DEFAULT 50"),
        ("episodes",        "imported",                      "BOOLEAN DEFAULT 0"),
        ("playlists",       "description",                   "TEXT"),
        # On by default. Safe on upgrade because an existing install has no API
        # keys, and the gate is "enabled AND valid key" — so this alone opens
        # nothing. Being on is what lets a native client enrol itself later.
        ("global_settings", "api_enabled",                   "BOOLEAN DEFAULT 1"),
        ("global_settings", "default_play_order",            "VARCHAR DEFAULT 'oldest'"),
        ("global_settings", "notify_enabled",                "BOOLEAN DEFAULT 0"),
        ("global_settings", "notify_kind",                   "VARCHAR"),
        ("global_settings", "notify_url",                    "VARCHAR"),
        ("global_settings", "notify_token",                  "VARCHAR"),
        ("global_settings", "public_url",                    "VARCHAR"),
        ("playlists",       "rules",                         "TEXT"),
        ("playlists",       "is_system",                     "BOOLEAN DEFAULT 0"),
        # Accounts. Nullable at the DDL level (ADD COLUMN cannot be NOT NULL
        # without a constant default); _bootstrap_users fills them in.
        ("auth_sessions",   "user_id",                       "INTEGER REFERENCES users(id) ON DELETE CASCADE"),
        ("auth_sessions",   "ip",                            "VARCHAR(64)"),
        ("auth_sessions",   "user_agent",                    "VARCHAR(256)"),
        ("api_keys",        "user_id",                       "INTEGER REFERENCES users(id) ON DELETE CASCADE"),
        ("api_keys",        "created_by",                    "INTEGER REFERENCES users(id) ON DELETE SET NULL"),
        ("api_keys",        "last_used_ip",                  "VARCHAR(64)"),
        ("api_keys",        "last_used_user_agent",          "VARCHAR(256)"),
        ("playlists",       "owner_id",                      "INTEGER REFERENCES users(id) ON DELETE CASCADE"),
        ("feeds",           "on_private_network",            "BOOLEAN"),
    ]
    # New tables need no statements here: init_db's create_all() has
    # already made every table the models declare, before this runs.
    with engine.connect() as conn:
        for table, column, col_def in migrations:
            existing = {
                row[1]
                for row in conn.execute(text(f"PRAGMA table_info({table})"))
            }
            if column not in existing:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}"))
                conn.commit()

        admin_id = _bootstrap_users(conn)
        _migrate_ownership(conn, admin_id)

        # Sessions from before this version hold the raw cookie value; store
        # its digest instead (app.auth.session_key), so they keep working here
        # and match nothing if the image is rolled back.
        from app.auth import session_key
        for sid, token in conn.execute(
                text("SELECT id, token FROM auth_sessions WHERE token NOT LIKE 's1:%'")).all():
            conn.execute(text("UPDATE auth_sessions SET token = :t WHERE id = :id"),
                         {"t": session_key(token), "id": sid})
        conn.commit()

        # Playlists of the old 'feed' kind become smart playlists with one
        # "podcast is" condition, so nothing a user set up is lost and there are
        # exactly two kinds from here on: manual ('custom') and 'smart'.
        import json as _json
        for pid, feed_id, filt in conn.execute(
                text("SELECT id, feed_id, filter FROM playlists WHERE type = 'feed'")).all():
            rules = {"sort": "oldest", "played": "unplayed" if (filt or "unplayed") == "unplayed" else "any"}
            if feed_id is not None:
                rules["feeds"] = {"mode": "include", "ids": [int(feed_id)]}
            conn.execute(text("UPDATE playlists SET type = 'smart', rules = :r WHERE id = :id"),
                         {"r": _json.dumps(rules), "id": pid})
        conn.commit()

        # Indexes introduced after initial schema — IF NOT EXISTS makes these idempotent.
        #
        # episodes.feed_id had none. It is a ForeignKey, and neither SQLAlchemy nor
        # SQLite indexes those automatically, so every per-feed query was a full
        # scan of the episodes table: opening a podcast, listing its episodes,
        # counting them for the feed cards, pruning, renumbering. On a library of
        # any size that is the single most expensive thing the app does, and the
        # episode-index endpoint made it hotter by running on every feed open.
        #
        # All five columns are here so the index COVERS the query: feed_id for the
        # equality, published_at and id for the ordering, and hidden and status
        # because they are filtered too. Leaving those last two out looks like it
        # should still help, and does not — measured against real data, SQLite
        # declined to use a (feed_id, published_at, id) index at all and scanned
        # instead, because it would have had to visit all 1,609 rows anyway to
        # test hidden and status. Covering removes the table lookups entirely:
        # 2.2 ms -> 0.26 ms on a 1,609-episode feed, and it holds without ANALYZE.
        #
        # Column ORDER is what makes it work for both callers. published_at and id
        # sit immediately after feed_id so the ORDER BY is satisfied whether or not
        # hidden is being filtered — the web UI passes include_hidden=true, and
        # putting hidden second instead cost that path a sort (17 ms vs 6.8 ms on a
        # 10,000-row page).
        #
        # Nothing else is added. The per-feed aggregate behind the feed cards is
        # deliberately NOT covered: doing so would need enclosure_url,
        # play_position_seconds, filename_outdated, id3_tags_outdated and
        # download_date as well — roughly a second copy of the table — to take it
        # from 1.1 ms to 0.4 ms on real storage. It uses this index for the feed_id
        # seek and reads the rows it needs, which is the right trade.
        #
        # Every column here was checked against the queries that actually run.
        # file_size was in an earlier version of this index and has been removed:
        # no feed-scoped query reads it, so it was pure write amplification on
        # every episode inserted during a sync.
        # played is not in the index: listening state lives in
        # episode_user_state, one primary-key probe per row (0.26 -> 0.36 ms for
        # filter=unplayed on that feed). An index from before, which did include
        # it, is dropped here so it is rebuilt once.
        old_window = conn.execute(text(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='ix_episodes_feed_window'"
        )).scalar()
        if old_window and "played" in old_window:
            conn.execute(text("DROP INDEX IF EXISTS ix_episodes_feed_window"))
            conn.commit()
        indexes = [
            "CREATE INDEX IF NOT EXISTS ix_episodes_status         ON episodes (status)",
            "CREATE INDEX IF NOT EXISTS ix_episodes_hidden         ON episodes (hidden)",
            "DROP INDEX IF EXISTS ix_episodes_played",
            # Renamed rather than redefined: CREATE INDEX IF NOT EXISTS will not
            # replace an index that already exists under the same name, so an
            # instance that booted with the earlier three-column version would
            # silently keep it. Dropping the old name is a no-op everywhere else.
            "DROP INDEX IF EXISTS ix_episodes_feed_published",
            "CREATE INDEX IF NOT EXISTS ix_episodes_feed_window ON episodes (feed_id, published_at, id, hidden, status)",
            # Accounts and sharing.
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_users_username_nocase ON users (username COLLATE NOCASE)",
            "CREATE INDEX IF NOT EXISTS ix_auth_sessions_user_id ON auth_sessions (user_id)",
            "CREATE INDEX IF NOT EXISTS ix_api_keys_user_id      ON api_keys (user_id)",
            "CREATE INDEX IF NOT EXISTS ix_playlists_owner_id    ON playlists (owner_id)",
            "CREATE INDEX IF NOT EXISTS ix_feeds_owner_id        ON feeds (owner_id)",
            "CREATE INDEX IF NOT EXISTS ix_feed_shares_user_id   ON feed_shares (user_id)",
            "CREATE INDEX IF NOT EXISTS ix_eus_episode           ON episode_user_state (episode_id)",
            "CREATE INDEX IF NOT EXISTS ix_eus_user_activity     ON episode_user_state (user_id, played, last_played_at)",
            # The Downloads view: "downloaded episodes, most recently fetched
            # first". Covering, so SQLite answers it from the index alone.
            "CREATE INDEX IF NOT EXISTS ix_episodes_status_download ON episodes (status, download_date)",
            # playlist_episodes is joined and filtered on both its foreign keys and
            # ordered by position, and like every FK here it had no index of its
            # own. Small today, but it grows with every episode added to a playlist.
            "CREATE INDEX IF NOT EXISTS ix_playlist_episodes_playlist ON playlist_episodes (playlist_id, position)",
            "CREATE INDEX IF NOT EXISTS ix_playlist_episodes_episode  ON playlist_episodes (episode_id)",
            "CREATE INDEX IF NOT EXISTS ix_feeds_primary_feed_id   ON feeds    (primary_feed_id)",
            "CREATE INDEX IF NOT EXISTS ix_api_keys_key_hash       ON api_keys (key_hash)",
        ]
        for stmt in indexes:
            conn.execute(text(stmt))
        conn.commit()


# ── Multi-user migration ──────────────────────────────────────────────────────
# Every step is guarded so that it runs once on an upgraded database and not at
# all on a fresh one (where create_all already made the final shape).


def _bootstrap_users(conn) -> int:
    """Make sure the root admin exists and return its id.

    On an upgraded database the one credential pair that lived on
    global_settings becomes the root admin (username/hash carried over, or
    "admin" with no password when login was never set up); its per-user
    settings are copied from global_settings; every existing session and API
    key is attached to it. The legacy credential columns on global_settings are
    left in place (and kept in step by users.sync_legacy_credentials) so a
    rollback to an older release still requires login. Idempotent: a second
    run finds the users table populated and skips every backfill.
    """
    import json as _json
    import logging as _logging
    from datetime import datetime as _dt
    log = _logging.getLogger(__name__)

    admin_id = conn.execute(text(
        "SELECT id FROM users WHERE storage_root = '' AND role = 'admin' ORDER BY id LIMIT 1"
    )).scalar()
    if admin_id is None:
        gs = conn.execute(text("SELECT * FROM global_settings LIMIT 1")).mappings().first()
        username = ((gs or {}).get("auth_username") or "").strip() or "admin"
        password_hash = (gs or {}).get("auth_password_hash") or None
        res = conn.execute(text(
            "INSERT INTO users (username, password_hash, role, is_active, storage_root, "
            "can_create_api_keys, can_import, must_change_password, failed_login_count, created_at) "
            "VALUES (:u, :h, 'admin', 1, '', 1, 1, 0, 0, :now)"
        ), {"u": username, "h": password_hash, "now": _dt.utcnow()})
        admin_id = res.lastrowid
        log.info("Multi-user bootstrap: created admin '%s' (login %s)",
                 username, "enabled" if password_hash else "not configured")

    have_settings = conn.execute(text(
        "SELECT 1 FROM user_settings WHERE user_id = :id"), {"id": admin_id}).scalar()
    if not have_settings:
        gs = conn.execute(text("SELECT * FROM global_settings LIMIT 1")).mappings().first()
        from app.models import DEFAULT_ID3_MAPPING
        from app.models import UserSettings, USER_SETTING_FIELDS
        values = {}
        for col in USER_SETTING_FIELDS:
            v = gs.get(col) if gs is not None and col in gs else None
            d = UserSettings.__table__.c[col].default
            values[col] = v if v is not None else (d.arg if d is not None and d.is_scalar else None)
        if values["default_id3_mapping"] is None:
            values["default_id3_mapping"] = _json.dumps(DEFAULT_ID3_MAPPING)
        elif not isinstance(values["default_id3_mapping"], str):
            values["default_id3_mapping"] = _json.dumps(values["default_id3_mapping"])
        cols = ", ".join(values)
        params = ", ".join(f":{c}" for c in values)
        conn.execute(text(f"INSERT INTO user_settings (user_id, {cols}) VALUES (:user_id, {params})"),
                     {"user_id": admin_id, **values})

    # Each backfill is preceded by a SELECT: SQLite refuses even a 0-row UPDATE
    # on a read-only file, and a read-only database must still start.
    n_sess = n_keys = 0
    if conn.execute(text("SELECT 1 FROM auth_sessions WHERE user_id IS NULL LIMIT 1")).scalar():
        n_sess = conn.execute(text("UPDATE auth_sessions SET user_id = :id WHERE user_id IS NULL"),
                              {"id": admin_id}).rowcount
    if conn.execute(text("SELECT 1 FROM api_keys WHERE user_id IS NULL LIMIT 1")).scalar():
        n_keys = conn.execute(text(
            "UPDATE api_keys SET user_id = :id, created_by = COALESCE(created_by, :id) WHERE user_id IS NULL"),
            {"id": admin_id}).rowcount
    if n_sess or n_keys:
        log.info("Multi-user bootstrap: attached %d session(s) and %d API key(s) to the admin", n_sess, n_keys)
    conn.commit()
    return int(admin_id)


def _rebuild_table(conn, table_obj, copy_cols: list[str], extra_cols: dict):
    """SQLite's documented ALTER procedure: create <name>_new from the model,
    copy the rows, drop the old table, rename. Foreign keys must already be OFF
    on this connection — with them on, DROP TABLE runs an implicit DELETE that
    would cascade into every child table (for feeds: the whole episodes table).
    """
    from sqlalchemy.schema import CreateTable, CreateIndex
    name = table_obj.name
    ddl = str(CreateTable(table_obj).compile(dialect=engine.dialect)).strip()
    if not ddl.startswith(f"CREATE TABLE {name} "):
        raise RuntimeError(f"Unexpected DDL for {name}: {ddl[:60]!r}")
    ddl = f"CREATE TABLE {name}_new " + ddl[len(f"CREATE TABLE {name} "):]
    # DDL autocommits under pysqlite, so a rebuild that failed part-way on an
    # earlier start leaves <name>_new behind; clear it rather than fail forever.
    conn.execute(text(f"DROP TABLE IF EXISTS {name}_new"))
    conn.execute(text(ddl))
    dest = copy_cols + list(extra_cols)
    src = copy_cols + [f":{c}" for c in extra_cols]
    conn.execute(text(
        f"INSERT INTO {name}_new ({', '.join(dest)}) SELECT {', '.join(src)} FROM {name}"
    ), extra_cols)
    conn.execute(text(f"DROP TABLE {name}"))
    conn.execute(text(f"ALTER TABLE {name}_new RENAME TO {name}"))
    for idx in table_obj.indexes:
        conn.execute(text(str(CreateIndex(idx).compile(dialect=engine.dialect))))
    conn.commit()


def _migrate_ownership(conn, admin_id: int) -> None:
    """Give every pre-existing row to the root admin and move listening state
    into episode_user_state. Each step checks the schema first, so this is a
    no-op on a database that has already been through it."""
    import logging as _logging
    from app import models
    log = _logging.getLogger(__name__)

    def cols(table):
        return [row[1] for row in conn.execute(text(f"PRAGMA table_info({table})"))]

    feeds_cols = cols("feeds")
    state_cols = cols("player_state")
    need_feeds = "owner_id" not in feeds_cols
    need_state = "user_id" not in state_cols

    if need_feeds or need_state:
        # The pragma only takes effect outside a transaction, and pysqlite does
        # not begin one before a PRAGMA, so it must be the first statement here.
        conn.execute(text("PRAGMA foreign_keys=OFF"))
        if need_feeds:
            model_cols = [c.name for c in models.Feed.__table__.columns if c.name != "owner_id"]
            keep = [c for c in model_cols if c in feeds_cols]
            _rebuild_table(conn, models.Feed.__table__, keep, {"owner_id": admin_id})
            log.info("Multi-user migration: feeds now owned by the admin, URL unique per owner")
        if need_state:
            model_cols = [c.name for c in models.PlayerState.__table__.columns if c.name != "user_id"]
            keep = [c for c in model_cols if c in state_cols]
            # The singleton (id=1) becomes the admin's row; nothing else existed.
            conn.execute(text("DELETE FROM player_state WHERE id <> 1"))
            _rebuild_table(conn, models.PlayerState.__table__, keep, {"user_id": admin_id})
        bad = conn.execute(text("PRAGMA foreign_key_check")).fetchall()
        conn.execute(text("PRAGMA foreign_keys=ON"))
        if bad:
            raise RuntimeError(f"Multi-user migration left dangling foreign keys: {bad[:5]}")

    if conn.execute(text("SELECT 1 FROM playlists WHERE owner_id IS NULL LIMIT 1")).scalar():
        conn.execute(text("UPDATE playlists SET owner_id = :id WHERE owner_id IS NULL"), {"id": admin_id})
        conn.commit()

    ep_cols = cols("episodes")
    if "played" in ep_cols:
        moved = conn.execute(text(
            "INSERT OR IGNORE INTO episode_user_state (user_id, episode_id, played, play_position_seconds, last_played_at) "
            "SELECT :id, id, COALESCE(played, 0), COALESCE(play_position_seconds, 0), last_played_at FROM episodes "
            "WHERE played = 1 OR play_position_seconds > 0 OR last_played_at IS NOT NULL"
        ), {"id": admin_id}).rowcount
        # Zeroing is what makes the copy idempotent: a re-run selects nothing.
        if moved:
            conn.execute(text(
                "UPDATE episodes SET played = 0, play_position_seconds = 0, last_played_at = NULL "
                "WHERE played = 1 OR play_position_seconds > 0 OR last_played_at IS NOT NULL"
            ))
            conn.commit()
        if moved:
            log.info("Multi-user migration: moved listening state for %d episode(s) to the admin", moved)
