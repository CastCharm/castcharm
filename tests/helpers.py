"""Shared helpers for multi-user tests: accounts, logins, feeds, shares."""
from app.auth import hash_password


def session():
    """A session on the test database (the caller closes it)."""
    import app.database as adb
    return adb.SessionLocal()


def user_id(username):
    import sqlalchemy
    db = session()
    try:
        return db.execute(sqlalchemy.text("select id from users where username=:u"), {"u": username}).scalar()
    finally:
        db.close()


def set_root(path):
    """Point the instance's download root at *path*."""
    from app.models import GlobalSettings
    db = session()
    try:
        db.query(GlobalSettings).first().download_path = str(path); db.commit()
    finally:
        db.close()


def share(feed_id, uid, **flags):
    from app.models import FeedShare
    db = session()
    try:
        db.add(FeedShare(feed_id=feed_id, user_id=uid, **flags)); db.commit()
    finally:
        db.close()


def enable_login(client, username="admin", password="correct horse"):
    """Switch login on for the root admin the way the migration leaves it
    (a password on the user row, the flag on global settings), then sign the
    client in."""
    from app.models import GlobalSettings, User
    from app.users import root_admin_id
    db = session()
    try:
        admin = db.get(User, root_admin_id(db))
        admin.username, admin.password_hash = username, hash_password(password)
        db.query(GlobalSettings).first().auth_enabled = True
        db.commit()
    finally:
        db.close()
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return r.json()


def login_as(username, password):
    """A fresh TestClient (its own cookie jar) signed in as *username*.

    The app's lifespan already ran on the primary `client` fixture, so no
    `with` block here: that would run it again."""
    import app.main
    from fastapi.testclient import TestClient
    c = TestClient(app.main.app)
    r = c.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return c


def make_user_row(username, password="pw-" + "x" * 8, role="user", **flags):
    """Insert an account directly, skipping the admin API."""
    from app.models import User, UserSettings
    db = session()
    try:
        u = User(username=username, password_hash=hash_password(password), role=role,
                 storage_root=f"users/{username}", **flags)
        db.add(u)
        db.flush()
        db.add(UserSettings(user_id=u.id))
        db.commit()
        from app.routers.playlists import ensure_system_playlists
        ensure_system_playlists(db, u.id)
        return u.id
    finally:
        db.close()


def make_feed_for(user_client, title):
    r = user_client.post("/api/feeds/manual", json={"title": title})
    assert r.status_code in (200, 201), r.text
    return r.json()
