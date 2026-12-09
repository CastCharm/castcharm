"""The weak spots the review found, each pinned by a test."""
from datetime import datetime, timedelta

import pytest

from app.models import Episode, Feed, FeedShare, GlobalSettings, User
from tests.conftest import admin_id
from tests.helpers import enable_login, login_as, make_user_row, make_feed_for
from tests.helpers import session as _session, set_root as _set_root, user_id as _uid, share as _share


@pytest.fixture()
def two(client, tmp_path):
    root = tmp_path / "lib"; root.mkdir()
    _set_root(root)
    enable_login(client)
    make_user_row("bob", "bob-password")
    bob = login_as("bob", "bob-password")
    return {"a": client, "b": bob, "root": root, "bob_id": _uid("bob")}


# ── folders ──────────────────────────────────────────────────────────────────

def test_dot_dot_titles_cannot_name_a_folder(two):
    _a, b, root = two["a"], two["b"], two["root"]
    for bad in ("..", ".", " .. ", "..."):
        assert b.post("/api/feeds/manual", json={"title": bad, "allow_existing_folder": True}).status_code == 422, bad
    fid = make_feed_for(b, "Fine")["id"]
    assert b.put(f"/api/feeds/{fid}", json={"podcast_group": ".."}).status_code == 422
    # And a row that somehow carries such a name still resolves inside the sandbox.
    from app.paths import podcast_folder, safe_folder_name
    assert safe_folder_name("..") == "" and safe_folder_name("a/../b") == "a..b" and safe_folder_name("ok.") == "ok." and safe_folder_name("...") == ""
    db = _session()
    try:
        f = db.get(Feed, fid); f.podcast_group = ".."; db.commit()
        assert podcast_folder(f, db) == str(root / "users" / "bob" / "Unknown Podcast")
    finally:
        db.close()


def test_delete_feed_never_removes_the_root_or_a_foreign_folder(two):
    from app.paths import remove_podcast_folder
    _a, b, root = two["a"], two["b"], two["root"]
    fid = make_feed_for(b, "Show")["id"]
    (root / "users" / "bob" / "Show").mkdir(parents=True)
    (root / "users" / "carol").mkdir()
    (root / "Admin Show").mkdir()
    db = _session()
    try:
        f = db.get(Feed, fid)
        assert remove_podcast_folder(str(root / "users" / "bob"), f, db) is False        # the sandbox root itself
        assert remove_podcast_folder(str(root / "users" / "carol"), f, db) is False      # someone else's
        assert remove_podcast_folder(str(root / "Admin Show"), f, db) is False           # the admin's
        assert remove_podcast_folder(str(root / "users" / "bob" / "Show"), f, db) is True
    finally:
        db.close()
    assert (root / "users" / "carol").exists() and (root / "Admin Show").exists()


def test_destructive_episode_routes_leave_foreign_paths_alone(two, tmp_path):
    _a, b, root = two["a"], two["b"], two["root"]
    fid = make_feed_for(b, "Show")["id"]
    foreign = root / "Admin Show" / "theirs.mp3"
    foreign.parent.mkdir(parents=True)
    foreign.write_bytes(b"x" * 5)
    db = _session()
    try:
        ep = Episode(feed_id=fid, title="t", guid="g", status="downloaded", file_path=str(foreign))
        db.add(ep); db.commit(); eid = ep.id
    finally:
        db.close()
    assert b.post(f"/api/episodes/{eid}/upload-image", files={"image": ("a.jpg", b"x", "image/jpeg")}).status_code == 403
    r = b.delete(f"/api/episodes/{eid}/file")
    assert r.status_code == 200 and r.json()["status"] == "pending"
    assert foreign.exists()                       # the row was reset, the admin's file untouched


def test_admin_download_path_override_is_validated(two):
    a, _b, root = two["a"], two["b"], two["root"]
    fid = make_feed_for(a, "Admin Show")["id"]
    assert a.put(f"/api/feeds/{fid}", json={"download_path": str(root / "users" / "bob")}).status_code == 422
    assert a.put(f"/api/feeds/{fid}", json={"download_path": str(root / "users")}).status_code == 422  # the accounts folder itself
    assert a.put(f"/api/feeds/{fid}", json={"download_path": "/etc"}).status_code == 422
    assert a.put(f"/api/feeds/{fid}", json={"download_path": str(root / "elsewhere")}).status_code == 200


def test_rename_targets_only_the_root_admin(two):
    a, b = two["a"], two["b"]
    # Bob (storage_root users/bob) can never be renamed.
    assert b.put("/api/auth/credentials", json={"current_password": "bob-password", "new_username": "robert",
                                               "new_password": "bob-password-2"}).status_code == 403
    # A second admin with a folder can't be renamed either; the root admin can, within the charset.
    a.post("/api/users", json={"username": "carol", "password": "password1", "role": "admin"})
    carol = login_as("carol", "password1")
    assert carol.put("/api/auth/credentials", json={"current_password": "password1", "new_username": "caroline",
                                                    "new_password": "password12"}).status_code == 403
    # The root admin's name is not a folder: any non-empty name up to 200 chars, as the wizard allows.
    assert a.put("/api/auth/credentials", json={"current_password": "correct horse", "new_username": "x" * 201,
                                                "new_password": "correct horse"}).status_code == 422
    assert a.put("/api/auth/credentials", json={"current_password": "correct horse", "new_username": "ryan boyd!",
                                                "new_password": "correct horse"}).status_code == 200
    # Mirrored into the legacy columns so a rollback still requires login.
    db = _session()
    try:
        gs = db.query(GlobalSettings).first()
        assert gs.auth_username == "ryan boyd!" and gs.auth_password_hash
    finally:
        db.close()


# ── sharing ──────────────────────────────────────────────────────────────────

def test_sharee_cannot_absorb_the_owners_other_podcast(two, monkeypatch):
    import app.routers.feeds as F
    monkeypatch.setattr(F, "resolve_feed_url", lambda u: u)
    monkeypatch.setattr(F, "fetch_feed_metadata", lambda u, **k: {"title": u.rsplit("/", 1)[-1]})
    monkeypatch.setattr(F, "_bg_sync", lambda fid: None)
    a, b = two["a"], two["b"]
    shared = a.post("/api/feeds", json={"url": "https://a.test/shared"}).json()["id"]
    private = a.post("/api/feeds", json={"url": "https://a.test/private"}).json()["id"]
    _share(shared, two["bob_id"], can_manage_feed=True)
    # Sources are the owner's: a sharee, even with the settings flag, can
    # neither add one nor learn from the answer what else the owner follows.
    for url in ("https://a.test/private", "https://a.test/unknown"):
        assert b.post(f"/api/feeds/{shared}/supplementary", json={"url": url}).status_code == 403
    assert b.post(f"/api/feeds/{shared}/import-feed-xml", files={"file": ("f.xml", b"<rss/>")}).status_code == 403
    assert b.get(f"/api/feeds/{private}").status_code == 404
    # The owner gets the same answer while the podcast is shared ...
    assert a.post(f"/api/feeds/{shared}/supplementary", json={"url": "https://a.test/private"}).status_code == 409
    # ... and folds their own standalone in, as before multi-user, once it is not.
    assert a.delete(f"/api/feeds/{shared}/shares/{two['bob_id']}").status_code == 204
    r = a.post(f"/api/feeds/{shared}/supplementary", json={"url": "https://a.test/private"})
    assert r.status_code == 201 and r.json()["id"] == private


def test_cleanup_fields_need_the_files_flag(two):
    a, b = two["a"], two["b"]
    fid = make_feed_for(a, "Admin Show")["id"]
    _share(fid, two["bob_id"], can_manage_feed=True)
    assert b.put(f"/api/feeds/{fid}", json={"autoclean_enabled": True, "keep_latest": 0}).status_code == 403
    assert b.put(f"/api/feeds/{fid}", json={"check_interval": 30}).status_code == 200


def test_sharee_never_sees_enclosure_urls_or_the_rss_export(two):
    a, b = two["a"], two["b"]
    fid = make_feed_for(a, "Admin Show")["id"]
    db = _session()
    try:
        ep = Episode(feed_id=fid, title="t", guid="g", status="pending", enclosure_url="https://paid.test/x?token=SECRET",
                     error_message="GET https://paid.test/x?token=SECRET failed", published_at=datetime.utcnow())
        db.add(ep); db.commit(); eid = ep.id
    finally:
        db.close()
    _share(fid, two["bob_id"])
    e = b.get(f"/api/episodes/{eid}").json()
    assert e["enclosure_url"] is None and e["error_message"] is None
    assert all("SECRET" not in (x["enclosure_url"] or "") for x in b.get(f"/api/feeds/{fid}/episodes").json())
    assert "SECRET" in a.get(f"/api/episodes/{eid}").json()["enclosure_url"]
    assert b.get(f"/api/episodes/{eid}/stream").status_code == 404      # no redirect to the secret URL
    assert a.get(f"/api/episodes/{eid}/stream", follow_redirects=False).status_code == 302
    assert b.get(f"/api/feeds/{fid}/clean-rss").status_code == 403
    assert a.get(f"/api/feeds/{fid}/clean-rss").status_code == 200
    # The podcast_group conflict body does not carry the owner's path for a sharee.
    db = _session()
    try:
        db.query(FeedShare).update({"can_manage_feed": True}); db.commit()
    finally:
        db.close()
    (two["root"] / "Taken").mkdir(); (two["root"] / "Taken" / "a.mp3").write_bytes(b"x")
    r = b.put(f"/api/feeds/{fid}", json={"podcast_group": "Taken"})
    assert r.status_code == 409 and "folder_path" not in r.json()["detail"]


def test_sharing_needs_a_session_and_a_real_password(two):
    a, b = two["a"], two["b"]
    fid = make_feed_for(a, "Admin Show")["id"]
    key = a.post("/api/settings/api-keys", json={"name": "k"}).json()["key"]
    import app.main
    from fastapi.testclient import TestClient
    anon = TestClient(app.main.app)
    assert anon.put(f"/api/feeds/{fid}/shares/{two['bob_id']}", json={}, headers={"X-API-Key": key}).status_code == 403
    assert a.put(f"/api/feeds/{fid}/shares/{two['bob_id']}", json={}).status_code == 200
    bob_id = two["bob_id"]
    bfid = make_feed_for(b, "Bob Show")["id"]
    a.post(f"/api/users/{bob_id}/reset-password", json={})      # temporary password
    db = _session()
    try:
        from app.auth import hash_password
        u = db.get(User, bob_id); u.password_hash = hash_password("temp-pass-123"); db.commit()
    finally:
        db.close()
    bob = login_as("bob", "temp-pass-123")
    assert bob.put(f"/api/feeds/{bfid}/shares/{admin_id()}", json={}).status_code == 403


def test_leave_via_supplementary_id_purges_the_whole_group(two, monkeypatch):
    import app.routers.feeds as F
    monkeypatch.setattr(F, "resolve_feed_url", lambda u: u)
    monkeypatch.setattr(F, "fetch_feed_metadata", lambda u, **k: {"title": "Extra"})
    monkeypatch.setattr(F, "_bg_sync", lambda fid: None)
    a, b = two["a"], two["b"]
    fid = make_feed_for(a, "Admin Show")["id"]
    sub = a.post(f"/api/feeds/{fid}/supplementary", json={"url": "https://x.test/extra"}).json()["id"]
    db = _session()
    try:
        ep = Episode(feed_id=fid, title="p", guid="p", status="downloaded", file_path="/nonexistent/p.mp3", duration="600")
        db.add(ep); db.commit(); eid = ep.id
    finally:
        db.close()
    _share(fid, two["bob_id"])
    b.post(f"/api/episodes/{eid}/progress", json={"position_seconds": 9})
    assert b.delete(f"/api/feeds/{sub}").status_code == 204
    db = _session()
    try:
        from app.models import EpisodeUserState
        assert db.query(EpisodeUserState).filter(EpisodeUserState.user_id == two["bob_id"]).count() == 0
    finally:
        db.close()


# ── accounts ─────────────────────────────────────────────────────────────────

def test_admins_are_peers(two):
    a = two["a"]
    me = admin_id()
    carol_id = a.post("/api/users", json={"username": "carol", "password": "password1", "role": "admin"}).json()["id"]
    carol = login_as("carol", "password1")
    # Carol cannot reset, sign out or mint for the root admin; the root admin cannot for Carol.
    assert carol.post(f"/api/users/{me}/reset-password", json={}).status_code == 409
    assert carol.delete(f"/api/users/{me}/sessions").status_code == 409
    assert carol.post(f"/api/users/{me}/api-keys", json={"name": "x"}).status_code == 409
    assert a.post(f"/api/users/{carol_id}/reset-password", json={}).status_code == 409
    assert a.post(f"/api/users/{carol_id}/api-keys", json={"name": "x"}).status_code == 409
    # Regular accounts are still administered.
    bob_id = two["bob_id"]
    assert a.post(f"/api/users/{bob_id}/api-keys", json={"name": "x"}).status_code == 200


def test_only_the_root_admin_changes_instance_settings(two, tmp_path):
    """A second admin who could move the library root would put the root
    admin's folder outside every guard, and one who could set the notification
    target would read the root admin's new-episode titles."""
    a, root = two["a"], two["root"]
    a.post("/api/users", json={"username": "carol", "password": "password1", "role": "admin"})
    carol = login_as("carol", "password1")
    for body in ({"download_path": str(tmp_path / "elsewhere")}, {"notify_url": "https://carol.example/hook"},
                 {"api_enabled": False}, {"public_url": "https://x.example"}):
        assert carol.put("/api/settings", json=body).status_code == 422, body
    assert "download_path" not in carol.get("/api/settings").json()
    assert carol.put("/api/settings", json={"theme": "light"}).status_code == 200      # her own still work
    assert carol.post("/api/settings/notifications/test").status_code == 403
    assert carol.get("/api/auth/status").json()["is_root_admin"] is False
    assert a.get("/api/auth/status").json()["is_root_admin"] is True
    assert a.put("/api/settings", json={"download_path": str(root)}).status_code == 200


def test_no_import_from_above_the_library(two, tmp_path):
    """Walking a folder that contains the library walks every account's files."""
    a, root = two["a"], two["root"]
    a.post("/api/users", json={"username": "carol", "password": "password1", "role": "admin"})
    carol = login_as("carol", "password1")
    from app.paths import assert_import_source
    from fastapi import HTTPException
    db = _session()
    try:
        admin, carol_row = db.get(User, admin_id()), db.query(User).filter_by(username="carol").one()
        (tmp_path / "other").mkdir()
        for who in (admin, carol_row):
            for src in (str(tmp_path), "/"):
                with pytest.raises(HTTPException):
                    assert_import_source(src, who, db)
            assert assert_import_source(str(tmp_path / "other"), who, db)
        with pytest.raises(HTTPException):
            assert_import_source(str(root), carol_row, db)
        assert assert_import_source(str(root), admin, db)
    finally:
        db.close()
    # Listing the way down is fine; the library's own other folders stay hidden.
    for c in (a, carol):
        assert c.get("/api/system/browse-dirs", params={"path": "/"}).status_code == 200
        assert c.get("/api/system/browse-dirs", params={"path": str(tmp_path)}).status_code == 200
    assert carol.get("/api/system/browse-dirs", params={"path": str(root)}).status_code == 403


def test_a_download_override_is_rechecked_when_used(two, tmp_path):
    """An admin's per-feed folder that was fine when set stops counting once
    the library root is moved over it."""
    a = two["a"]
    a.post("/api/users", json={"username": "carol", "password": "password1", "role": "admin"})
    carol = login_as("carol", "password1")
    outside = tmp_path / "media" / "carol-shows"; outside.mkdir(parents=True)
    fid = make_feed_for(carol, "Show")["id"]
    assert carol.put(f"/api/feeds/{fid}", json={"download_path": str(outside)}).status_code == 200
    from app.paths import owner_root_for
    db = _session()
    try:
        assert owner_root_for(db.get(Feed, fid), db) == str(outside)
    finally:
        db.close()
    assert a.put("/api/settings", json={"download_path": str(tmp_path / "media")}).status_code == 200
    db = _session()
    try:
        assert owner_root_for(db.get(Feed, fid), db) == str(tmp_path / "media" / "users" / "carol")
    finally:
        db.close()


def test_temporary_password_blocks_administration(two):
    a = two["a"]
    r = a.post("/api/users", json={"username": "dave", "role": "admin"}).json()
    dave = login_as("dave", r["temporary_password"])
    assert dave.get("/api/users").status_code == 403
    assert dave.post("/api/users", json={"username": "eve", "password": "password1"}).status_code == 403
    assert dave.patch(f"/api/users/{two['bob_id']}", json={"can_import": True}).status_code == 403


def test_lockout_blocks_the_guessing_address_not_the_owner(two, monkeypatch):
    import app.auth as A
    import app.routers.auth as RA
    monkeypatch.setattr(A, "ACCOUNT_LOCK_THRESHOLD", 3)
    monkeypatch.setattr(A, "_MAX_FAILURES", 100)
    import app.main
    from fastapi.testclient import TestClient
    # Every test client connects as "testclient"; give the two a distinct address each.
    monkeypatch.setattr(RA, "client_ip", lambda request: request.headers.get("X-Test-Ip", "testclient"))
    attacker = TestClient(app.main.app, headers={"X-Test-Ip": "203.0.113.9"})
    for _ in range(3):
        assert attacker.post("/api/auth/login", json={"username": "bob", "password": "wrong"}).status_code == 401
    assert attacker.post("/api/auth/login", json={"username": "bob", "password": "bob-password"}).status_code == 401
    # Bob, from an address that never failed, still gets in.
    owner = TestClient(app.main.app, headers={"X-Test-Ip": "198.51.100.7"})
    assert owner.post("/api/auth/login", json={"username": "bob", "password": "bob-password"}).status_code == 200
    # Wrong password confirmations count too: the change-password form is not a free oracle.
    for _ in range(3):
        assert owner.put("/api/auth/credentials", json={"current_password": "nope", "new_username": "bob",
                                                        "new_password": "bob-password-2"}).status_code == 403
    assert owner.put("/api/auth/credentials", json={"current_password": "bob-password", "new_username": "bob",
                                                    "new_password": "bob-password-2"}).status_code == 403


def test_users_routes_closed_on_an_open_instance(client):
    for path in ("/api/users", "/api/users/1", "/api/users/1/sessions", "/api/users/1/api-keys", "/api/users/1/stats"):
        assert client.get(path).status_code == 403, path
    assert client.post("/api/users/1/api-keys", json={"name": "x"}).status_code == 403
    assert client.get("/api/users/directory").json() == []


# ── network ──────────────────────────────────────────────────────────────────

def test_private_hosts_are_refused_for_users_and_allowed_for_admins():
    from app.netfetch import UnsafeURL, assert_allowed_host
    for url in ("http://127.0.0.1/", "http://10.0.0.5/x", "http://192.168.1.1/", "http://169.254.169.254/latest",
                "http://[::1]/", "http://localhost:8000/", "file:///etc/passwd", "http://[::ffff:10.0.0.1]/"):
        with pytest.raises(UnsafeURL):
            assert_allowed_host(url)
    assert_allowed_host("http://10.0.0.5/x", allow_private=True)
    assert_allowed_host("http://8.8.8.8/")


def test_feed_url_policy_follows_the_owner(two, monkeypatch):
    import app.routers.feeds as F
    a, b = two["a"], two["b"]
    monkeypatch.setattr(F, "resolve_feed_url", lambda u: u)
    monkeypatch.setattr(F, "_bg_sync", lambda fid: None)
    seen = {}
    def fake_fetch(url, allow_private=False):
        seen[url] = allow_private
        from app.utils import validate_http_url
        validate_http_url(url, public_only=not allow_private)
        return {"title": "t"}
    monkeypatch.setattr(F, "fetch_feed_metadata", fake_fetch)
    # Bob's add fails at fetch (last_error set), the admin's is allowed through.
    r = b.post("/api/feeds", json={"url": "http://192.168.1.50/rss"})
    assert r.status_code == 201 and "non-public" in (r.json()["last_error"] or "")
    r = a.post("/api/feeds", json={"url": "http://192.168.1.50/rss"})
    assert r.status_code == 201 and not r.json()["last_error"]


def _dns(monkeypatch, *answers):
    """Answer successive lookups with *answers* (the last one repeats), and
    record where connections go instead of making them."""
    import socket
    calls, connects = [], []
    def getaddrinfo(host, port, *a, **k):
        ip = answers[min(len(calls), len(answers) - 1)]
        calls.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]
    def connect(self, address):
        connects.append(address[0])
        raise OSError("no network in tests")
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", connect)
    return connects


def test_a_name_cannot_change_its_answer_between_check_and_connect(monkeypatch):
    """DNS rebinding: public when checked, loopback when connecting. The
    connection does its own lookup and check, and connects to the address it
    checked, never to the name."""
    import httpx
    from app.netfetch import UnsafeURL, safe_client
    _dns(monkeypatch, "93.184.215.14", "127.0.0.1")
    with safe_client() as c, pytest.raises(UnsafeURL):
        c.get("http://rebind.test/latest/meta-data")
    connects = _dns(monkeypatch, "93.184.215.14")
    with safe_client() as c, pytest.raises(httpx.ConnectError):
        c.get("http://steady.test/")
    assert connects == ["93.184.215.14"]


def test_only_a_feed_fetched_from_the_lan_may_name_lan_addresses(two, monkeypatch):
    """A public podcast cannot unlock private enclosures by adding a private
    record to its DNS: what counts is where the RSS actually came from."""
    import httpx
    from app.models import Feed
    from app.netfetch import art_policy, discovered_may_use_private, from_private_address
    admin_feed = Feed(owner_id=_uid("admin"), url="http://podcasts.test/rss")
    db = _session()
    try:
        _dns(monkeypatch, "10.0.0.7")                      # the name now says LAN-only
        admin_feed.on_private_network = False              # but the RSS came from a public address
        assert not discovered_may_use_private(admin_feed, db)
        admin_feed.on_private_network = True
        assert discovered_may_use_private(admin_feed, db)
        assert not art_policy(admin_feed, db, custom=True)  # typed artwork: public-only regardless
        admin_feed.on_private_network = None               # never fetched since the upgrade: the name decides,
        assert discovered_may_use_private(admin_feed, db)  # and only when it has no public address
        _dns(monkeypatch, "93.184.215.14")
        assert not discovered_may_use_private(admin_feed, db)
        bobs = Feed(owner_id=two["bob_id"], url="http://podcasts.test/rss", on_private_network=True)
        assert not discovered_may_use_private(bobs, db)     # never for a regular account's podcast
    finally:
        db.close()

    class Peer:
        def __init__(self, ip): self.ip = ip
        def get_extra_info(self, what): return (self.ip, 80) if what == "server_addr" else None
    assert from_private_address(httpx.Response(200, extensions={"network_stream": Peer("192.168.1.9")}))
    assert not from_private_address(httpx.Response(200, extensions={"network_stream": Peer("93.184.215.14")}))


def test_typed_artwork_urls_are_public_only_for_everyone(two):
    a = two["a"]
    fid = make_feed_for(a, "Show")["id"]
    assert a.put(f"/api/feeds/{fid}", json={"custom_image_url": "http://192.168.1.5/cam.jpg"}).status_code == 422
    assert a.put(f"/api/feeds/{fid}", json={"custom_image_url": "https://img.example.com/a.jpg"}).status_code == 200
    assert a.put(f"/api/feeds/{fid}", json={"custom_image_url": "javascript:alert(1)"}).status_code == 422


# ── settings / timezone ──────────────────────────────────────────────────────

def test_users_read_the_instance_timezone(two):
    a, b = two["a"], two["b"]
    a.put("/api/settings", json={"timezone": "America/Chicago"})
    assert b.get("/api/settings").json()["timezone"] == "America/Chicago"


def test_autoclean_rescheduled_when_toggled_with_an_instance_field(two, monkeypatch):
    calls = []
    monkeypatch.setattr("app.scheduler.schedule_autoclean", lambda: calls.append(1))
    a = two["a"]
    a.put("/api/settings", json={"autoclean_enabled": True, "check_interval": 30})
    assert calls


# ── startup reconcile ────────────────────────────────────────────────────────

def test_users_podcast_folder_is_moved_aside_on_startup(client, tmp_path):
    import app.main
    root = tmp_path / "lib"; root.mkdir()
    _set_root(root)
    fid = make_feed_for(client, "users")["id"]
    (root / "users").mkdir()
    (root / "users" / "castcharm.json").write_text("{}")
    (root / "users" / "ep.mp3").write_bytes(b"x")
    db = _session()
    try:
        db.add(Episode(feed_id=fid, title="e", guid="e", status="downloaded", file_path=str(root / "users" / "ep.mp3")))
        db.commit()
    finally:
        db.close()
    app.main._reconcile_users_folder()
    assert not (root / "users").exists() and (root / "users (podcast)" / "ep.mp3").exists()
    db = _session()
    try:
        assert db.query(Episode).filter(Episode.feed_id == fid).first().file_path == str(root / "users (podcast)" / "ep.mp3")
    finally:
        db.close()
    assert client.get(f"/api/feeds/{fid}").json()["podcast_folder"] == str(root / "users (podcast)")


def test_accounts_folder_is_never_mistaken_for_a_podcast(two):
    """Once an account has files under users/<name>/, the startup reconcile
    must leave the accounts folder alone (it used to match by path prefix)."""
    import app.main
    _a, b, root = two["a"], two["b"], two["root"]
    fid = make_feed_for(b, "Bob Show")["id"]
    f = root / "users" / "bob" / "Bob Show" / "one.mp3"
    f.parent.mkdir(parents=True)
    f.write_bytes(b"x")
    db = _session()
    try:
        db.add(Episode(feed_id=fid, title="o", guid="o", status="downloaded", file_path=str(f))); db.commit()
    finally:
        db.close()
    app.main._reconcile_users_folder()
    assert f.exists() and not (root / "users (podcast)").exists()


def test_lock_outlasts_the_ip_window(two, monkeypatch):
    """The attacker's address stays locked for the whole lock window, not just
    the five-minute per-IP window."""
    from datetime import datetime
    import app.auth as A
    monkeypatch.setattr(A, "ACCOUNT_LOCK_THRESHOLD", 3)
    monkeypatch.setattr(A, "_MAX_FAILURES", 100)
    import app.main
    from fastapi.testclient import TestClient
    attacker = TestClient(app.main.app)
    for _ in range(3):
        assert attacker.post("/api/auth/login", json={"username": "bob", "password": "wrong"}).status_code == 401
    # Age the per-IP limiter's record out of its window; the account lock must still hold.
    A._failure_log.clear()
    assert attacker.post("/api/auth/login", json={"username": "bob", "password": "bob-password"}).status_code == 401
    # Age the lock itself out: the right password works again.
    uid = _uid("bob")
    A._account_failures[(uid, "testclient")] = [datetime.utcnow() - timedelta(minutes=16)] * 3
    assert attacker.post("/api/auth/login", json={"username": "bob", "password": "bob-password"}).status_code == 200
    # And the admin's unlock clears a live lock.
    for _ in range(3):
        attacker.post("/api/auth/login", json={"username": "bob", "password": "wrong"})
    assert attacker.post("/api/auth/login", json={"username": "bob", "password": "bob-password"}).status_code == 401
    two["a"].patch(f"/api/users/{uid}", json={"unlock": True})
    assert attacker.post("/api/auth/login", json={"username": "bob", "password": "bob-password"}).status_code == 200


# ── client address ───────────────────────────────────────────────────────────

def test_forged_forwarded_for_cannot_dodge_the_login_limiter(two):
    """X-Forwarded-For from a peer that is not a configured proxy is ignored,
    so rotating it does not buy a fresh guessing budget."""
    import app.main
    from fastapi.testclient import TestClient
    c = TestClient(app.main.app)
    codes = [c.post("/api/auth/login", json={"username": "bob", "password": f"guess{i}"},
                    headers={"X-Forwarded-For": f"10.0.0.{i}"}).status_code for i in range(12)]
    assert codes[:10] == [401] * 10 and codes[10:] == [429, 429]


def test_a_configured_proxy_is_believed(monkeypatch):
    """CASTCHARM_TRUSTED_PROXIES: the proxy's peer address is replaced by the
    client it forwarded for (and X-Forwarded-Proto sets the scheme)."""
    import app.auth as A
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient
    monkeypatch.setattr(A, "TRUSTED_PROXIES", ["127.0.0.1", "testclient"])
    mini = FastAPI()

    @mini.get("/who")
    def who(request: Request):
        return {"ip": A.client_ip(request), "https": A.cookie_secure_for(request)}

    mini.add_middleware(A.ForwardedHeadersMiddleware)
    r = TestClient(mini).get("/who", headers={"X-Forwarded-For": "203.0.113.5, 127.0.0.1",
                                              "X-Forwarded-Proto": "https"})
    assert r.json() == {"ip": "203.0.113.5", "https": True}


def test_signing_in_to_your_own_account_does_not_reset_the_limiter(two):
    import app.main
    from fastapi.testclient import TestClient
    c = TestClient(app.main.app)
    for i in range(9):
        assert c.post("/api/auth/login", json={"username": "admin", "password": f"g{i}"}).status_code == 401
    assert c.post("/api/auth/login", json={"username": "bob", "password": "bob-password"}).status_code == 200
    assert c.post("/api/auth/login", json={"username": "admin", "password": "g9"}).status_code == 401
    assert c.post("/api/auth/login", json={"username": "admin", "password": "g10"}).status_code == 429


# ── setup and usernames ──────────────────────────────────────────────────────

def test_the_setup_wizard_cannot_be_finished_by_a_stranger_once_secured(client):
    """Login switched on from Settings before the wizard was finished: the
    unauthenticated wizard must not become a way to replace the admin."""
    import app.main
    from fastapi.testclient import TestClient
    from app.models import GlobalSettings
    db = _session(); db.query(GlobalSettings).first().setup_complete = False; db.commit(); db.close()
    enable_login(client)
    stranger = TestClient(app.main.app)
    takeover = {"enable_auth": True, "username": "mallory", "password": "mallory-password"}
    assert stranger.post("/api/setup/complete", json=takeover).status_code == 403
    assert stranger.post("/api/setup/complete", json={"enable_auth": False}).status_code == 403
    make_user_row("bob", "bob-password")
    bob = login_as("bob", "bob-password")
    assert bob.post("/api/setup/complete", json=takeover).status_code == 403
    # The admin themself can finish it, but not open an instance with other accounts on it.
    assert client.post("/api/setup/complete", json={"enable_auth": False}).status_code == 409
    assert client.post("/api/setup/complete", json={"enable_auth": True, "username": "bob",
                                                    "password": "whatever-123"}).status_code == 409
    assert client.post("/api/setup/complete", json={"enable_auth": True, "username": "admin",
                                                    "password": "correct horse"}).status_code == 200


def test_an_upgraded_admin_with_a_non_ascii_name_can_sign_in(client):
    import app.main
    from fastapi.testclient import TestClient
    enable_login(client, username="Émile", password="correct horse")
    c = TestClient(app.main.app)
    assert c.post("/api/auth/login", json={"username": "Émile", "password": "correct horse"}).status_code == 200


def test_writes_from_another_site_are_refused(client):
    """Form posts and fetches from another site, or a sibling subdomain,
    never act with the visitor's session (or on an open instance)."""
    for site in ("cross-site", "same-site"):
        r = client.post("/api/feeds/refresh-all", headers={"Sec-Fetch-Site": site})
        assert r.status_code == 403, site
    assert client.post("/api/feeds/refresh-all", headers={"Sec-Fetch-Site": "same-origin"}).status_code != 403
    assert client.get("/api/feeds", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 200


def test_a_temporary_password_opens_nothing_but_the_change_form(client):
    enable_login(client)
    r = client.post("/api/users", json={"username": "dave"}).json()
    dave = login_as("dave", r["temporary_password"])
    for path in ("/api/feeds", "/api/settings", "/api/users/directory", "/api/stats"):
        assert dave.get(path).status_code == 403, path
    assert dave.get("/api/auth/status").json()["must_change_password"] is True
    assert dave.put("/api/auth/credentials", json={"current_password": r["temporary_password"], "new_username": "dave",
                                                   "new_password": "daves-own-pw"}).status_code == 200
    assert dave.get("/api/feeds").status_code == 200


def test_reset_revokes_keys_and_disable_reveals_nothing(client):
    import app.main
    from fastapi.testclient import TestClient
    enable_login(client)
    make_user_row("bob", "bob-password")
    bob_id = _uid("bob")
    key = client.post(f"/api/users/{bob_id}/api-keys", json={"name": "phone"}).json()["key"]
    assert client.get("/api/feeds", headers={"X-API-Key": key}).status_code == 200
    assert client.post(f"/api/users/{bob_id}/reset-password", json={}).status_code == 200
    assert TestClient(app.main.app).get("/api/feeds", headers={"X-API-Key": key}).status_code == 401
    r = TestClient(app.main.app).post("/api/auth/disable", json={})
    assert r.status_code == 401 and "account" not in r.text


def test_peer_address_is_read_while_the_connection_is_open(monkeypatch):
    """An HTTP/1.0 server closes the socket once the body is sent; asking for
    the peer after that raised EBADF and failed every sync of such a feed."""
    import httpx
    import app.netfetch as N

    class Socket:
        closed = False

        def get_extra_info(self, key):
            if self.closed:
                raise OSError(9, "Bad file descriptor")
            return ("192.168.1.5", 80) if key == "server_addr" else None

    sock = Socket()

    class Body(httpx.SyncByteStream):
        def __iter__(self):
            yield b"<rss/>"
            sock.closed = True

    transport = httpx.MockTransport(lambda req: httpx.Response(200, stream=Body(), extensions={"network_stream": sock}))
    monkeypatch.setattr(N, "safe_client", lambda allow_private, **kw: httpx.Client(transport=transport, **kw))
    body, _, private = N.fetch_bytes("http://192.168.1.5/feed.xml", allow_private=True)
    assert body == b"<rss/>" and private is True
    # And an address that can't be read at all counts as public (fail closed).
    assert N.from_private_address(httpx.Response(200, extensions={"network_stream": sock})) is False


def test_a_chain_of_tracking_redirects_is_followed_but_a_loop_is_not():
    """Ad-supported podcasts send an episode through several tracking
    services (six hops is common) before the audio; a loop still stops."""
    import httpx
    from app.netfetch import MAX_REDIRECTS, safe_client

    def hops(request):
        if request.url.path == "/loop":
            return httpx.Response(302, headers={"Location": "/loop"})
        n = int(request.url.path.strip("/"))
        return httpx.Response(302, headers={"Location": f"/{n - 1}"}) if n else httpx.Response(200, content=b"audio")

    assert MAX_REDIRECTS == 20
    with safe_client(allow_private=True, transport=httpx.MockTransport(hops)) as c:
        r = c.get("http://tracker.test/6")
        assert r.content == b"audio" and len(r.history) == 6
        with pytest.raises(httpx.TooManyRedirects):
            c.get("http://tracker.test/loop")
