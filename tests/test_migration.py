"""Upgrading a single-user database: the one account becomes the root admin,
every row becomes theirs, listening state moves to episode_user_state, and
running it again changes nothing."""
import os
import sqlite3
from datetime import datetime

import pytest
from sqlalchemy import create_engine, event

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "schema_pre_multiuser.sql")


def _old_db(path, *, login: bool):
    """Build a database exactly as the last single-user release left it."""
    c = sqlite3.connect(path)
    c.executescript(open(FIXTURE).read())
    from app.auth import hash_password
    c.execute(
        "INSERT INTO global_settings (id, download_path, theme, organize_by_year, autoclean_enabled, "
        "default_play_order, setup_complete, auth_enabled, auth_username, auth_password_hash, api_enabled) "
        "VALUES (1, '/dl', 'dawn', 0, 1, 'newest', 1, ?, ?, ?, 1)",
        (1 if login else 0, "olduser" if login else None, hash_password("old-password") if login else None),
    )
    # Booleans spelled out: the real app's ADD COLUMN defaults fill these, but
    # this fixture inserts straight into the create_all shape.
    feed_cols = ("active, episode_number_start, id3_enabled, initial_sync_complete, download_all_on_first_sync, "
                 "keep_unplayed, autoclean_enabled, autoclean_exclude, id3_field_mapping, created_at, updated_at")
    vals = "1, 1, 0, 1, 0, 1, 0, 0, '{}', '2026-01-01 00:00:00', '2026-01-01 00:00:00'"
    c.execute(f"INSERT INTO feeds (id, url, title, {feed_cols}) VALUES (1, 'https://a.test/rss', 'A', {vals})")
    c.execute(f"INSERT INTO feeds (id, url, title, primary_feed_id, {feed_cols}) "
              f"VALUES (2, 'https://a.test/extra', 'A extra', 1, {vals})")
    for i in range(1, 6):
        c.execute(
            "INSERT INTO episodes (id, feed_id, title, guid, status, played, play_position_seconds, last_played_at, "
            "hidden, date_is_approximate, download_progress, created_at, seq_number_locked, filename_outdated, "
            "id3_tags_outdated, imported) "
            "VALUES (?, ?, ?, ?, 'downloaded', ?, ?, ?, 0, 0, 100, '2026-01-01 00:00:00', 0, 0, 0, 0)",
            (i, 1 if i < 5 else 2, f"ep{i}", f"g{i}", 1 if i in (1, 2) else 0,
             300 if i == 3 else 0, datetime(2026, 1, i).isoformat(" ") if i in (1, 2, 3) else None),
        )
    c.execute("INSERT INTO playlists (id, name, type, rules, is_system) VALUES (1, 'Get Caught Up', 'smart', '{}', 1)")
    c.execute("INSERT INTO playlists (id, name, type) VALUES (2, 'Mine', 'custom')")
    c.execute("INSERT INTO playlist_episodes (playlist_id, episode_id, position) VALUES (2, 4, 0)")
    c.execute("INSERT INTO player_state (id, current_episode_id, context_type, context_id) VALUES (1, 3, 'feed', 1)")
    c.execute("INSERT INTO auth_sessions (token, expires_at) VALUES ('tok', '2099-01-01 00:00:00')")
    c.execute("INSERT INTO api_keys (name, key_hash, key_prefix) VALUES ('phone', 'h', 'cc_abc')")
    c.commit()
    c.close()


def _migrate(path, monkeypatch):
    import app.database as adb
    engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    event.listen(engine, "connect", adb.set_sqlite_pragma)
    monkeypatch.setattr(adb, "engine", engine)
    from app.users import reset_root_admin_cache
    reset_root_admin_cache()
    adb.init_db()
    return engine


def _snapshot(path):
    c = sqlite3.connect(path)
    try:
        tables = {t: c.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall()
                  for (t,) in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        schema = c.execute("SELECT type, name, sql FROM sqlite_master ORDER BY type, name").fetchall()
        return tables, schema
    finally:
        c.close()


@pytest.mark.parametrize("login", [True, False])
def test_upgrade_from_single_user_db(tmp_path, monkeypatch, login):
    path = str(tmp_path / "old.db")
    _old_db(path, login=login)
    _migrate(path, monkeypatch)

    c = sqlite3.connect(path)
    # The one account is now the root admin, with the same credentials.
    users = c.execute("SELECT id, username, role, storage_root, password_hash IS NOT NULL, can_import FROM users").fetchall()
    assert users == [(1, "olduser" if login else "admin", "admin", "", 1 if login else 0, 1)]
    # The legacy credential columns stay as they were: a rollback to the
    # previous release must still require login.
    en, un, ph = c.execute("SELECT auth_enabled, auth_username, auth_password_hash FROM global_settings").fetchone()
    assert (en, un, ph is not None) == (1 if login else 0, "olduser" if login else None, login)
    # Their settings were copied off global_settings.
    assert c.execute("SELECT theme, organize_by_year, autoclean_enabled, default_play_order FROM user_settings").fetchone() == \
        ("dawn", 0, 1, "newest")
    # Nothing was lost: the feeds rebuild did not cascade into episodes.
    assert c.execute("SELECT count(*) FROM episodes").fetchone() == (5,)
    assert c.execute("SELECT id, owner_id, primary_feed_id FROM feeds ORDER BY id").fetchall() == [(1, 1, None), (2, 1, 1)]
    assert c.execute("SELECT id, owner_id FROM playlists ORDER BY id").fetchall() == [(1, 1), (2, 1)]
    assert c.execute("SELECT playlist_id, episode_id FROM playlist_episodes").fetchall() == [(2, 4)]
    assert c.execute("SELECT user_id, current_episode_id, context_type, context_id FROM player_state").fetchall() == \
        [(1, 3, "feed", 1)]
    assert c.execute("SELECT user_id FROM auth_sessions").fetchall() == [(1,)]
    assert c.execute("SELECT user_id, created_by FROM api_keys").fetchall() == [(1, 1)]
    # Listening state moved to the admin's rows and left the shared row.
    assert c.execute(
        "SELECT episode_id, played, play_position_seconds FROM episode_user_state ORDER BY episode_id").fetchall() == \
        [(1, 1, 0), (2, 1, 0), (3, 0, 300)]
    assert c.execute("SELECT count(*) FROM episodes WHERE played = 1 OR play_position_seconds > 0 OR last_played_at IS NOT NULL").fetchone() == (0,)
    # URL uniqueness is per owner now, and the old global unique index is gone.
    uniques = [tuple(r[2] for r in c.execute(f"PRAGMA index_info({name})"))
               for (name, unique) in [(r[1], r[2]) for r in c.execute("PRAGMA index_list(feeds)")] if unique]
    assert ("owner_id", "url") in uniques and ("url",) not in uniques
    assert "played" not in c.execute("SELECT sql FROM sqlite_master WHERE name='ix_episodes_feed_window'").fetchone()[0]
    assert c.execute("SELECT name FROM sqlite_master WHERE name='ix_episodes_played'").fetchone() is None
    assert c.execute("PRAGMA foreign_key_check").fetchall() == []
    assert c.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    c.close()


def test_upgrade_is_idempotent(tmp_path, monkeypatch):
    path = str(tmp_path / "old.db")
    _old_db(path, login=True)
    _migrate(path, monkeypatch)
    first = _snapshot(path)
    import app.database as adb
    adb._migrate_db()
    adb.init_db()
    assert _snapshot(path) == first


def test_same_url_allowed_for_two_owners_not_one(tmp_path, monkeypatch):
    path = str(tmp_path / "old.db")
    _old_db(path, login=True)
    _migrate(path, monkeypatch)
    c = sqlite3.connect(path)
    c.execute("INSERT INTO users (username, role, storage_root, is_active, can_create_api_keys, can_import, "
              "must_change_password, failed_login_count) VALUES ('bob', 'user', 'users/bob', 1, 0, 0, 0, 0)")
    c.execute("INSERT INTO feeds (owner_id, url, title, episode_number_start) VALUES (2, 'https://a.test/rss', 'A for bob', 1)")
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("INSERT INTO feeds (owner_id, url, title, episode_number_start) VALUES (1, 'https://a.test/rss', 'dup', 1)")
    c.close()


def test_fresh_db_is_a_noop_for_the_rebuilds(tmp_path, monkeypatch):
    """create_all already makes the final shape; the migration must not touch it."""
    path = str(tmp_path / "fresh.db")
    _migrate(path, monkeypatch)
    before = _snapshot(path)[1]
    import app.database as adb
    adb._migrate_db()
    assert _snapshot(path)[1] == before
    c = sqlite3.connect(path)
    assert c.execute("SELECT username, role, storage_root FROM users").fetchall() == [("admin", "admin", "")]
    assert c.execute("SELECT count(*) FROM user_settings").fetchone() == (1,)
    c.close()


def test_login_still_works_after_upgrade(tmp_path, monkeypatch):
    """The same username/password, cookie and API key keep working."""
    import app.main
    import app.startup_scan
    from sqlalchemy.orm import sessionmaker
    from app.auth import hash_api_key
    path = str(tmp_path / "old.db")
    _old_db(path, login=True)
    c = sqlite3.connect(path)
    c.execute("UPDATE api_keys SET key_hash = ?", (hash_api_key("cc_realkey")[3:],))   # 1.17's bare digest
    c.commit(); c.close()
    engine = _migrate(path, monkeypatch)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    import app.database as adb
    monkeypatch.setattr(adb, "SessionLocal", Session)
    monkeypatch.setattr(app.main, "SessionLocal", Session)
    monkeypatch.setattr(app.startup_scan, "SessionLocal", Session)
    from fastapi.testclient import TestClient
    with TestClient(app.main.app) as client:
        assert client.get("/api/feeds").status_code == 401
        assert client.get("/api/feeds", headers={"X-API-Key": "cc_realkey"}).status_code == 200
        client.cookies.set("cc_session", "tok")
        assert client.get("/api/feeds").status_code == 200
        client.cookies.clear()
        r = client.post("/api/auth/login", json={"username": "OLDUSER", "password": "old-password"})
        assert r.status_code == 200, r.text
        st = client.get("/api/auth/status").json()
        assert st["logged_in"] and st["username"] == "olduser" and st["role"] == "admin"
        # The admin's listening state came along.
        assert client.get("/api/episodes/1").json()["played"] is True
        assert client.get("/api/episodes/3").json()["play_position_seconds"] == 300

        # Rolled back, 1.17 looks sessions up by the raw cookie and keys by
        # their bare digest, and grants either full access, whoever owns it.
        # From this database it must find only the original admin's old key.
        import hashlib
        client.post("/api/users", json={"username": "bob", "password": "bob-password"})
        bob_key = client.post("/api/users/2/api-keys", json={"name": "phone"}).json()["key"]
        own_key = client.post("/api/settings/api-keys", json={"name": "mine"}).json()["key"]
        cookie = client.cookies.get("cc_session")
    c = sqlite3.connect(path)
    for token in ("tok", cookie):
        assert c.execute("SELECT count(*) FROM auth_sessions WHERE token = ?", (token,)).fetchone() == (0,)
    def old_match(plain):
        return c.execute("SELECT count(*) FROM api_keys WHERE key_hash = ?",
                         (hashlib.sha256(plain.encode()).hexdigest(),)).fetchone()[0]
    assert old_match("cc_realkey") == 1
    assert old_match(bob_key) == 0 and old_match(own_key) == 0
    c.close()
