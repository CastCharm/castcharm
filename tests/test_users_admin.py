"""The Users API: who may call it, what it refuses, and what deleting an
account takes with it."""
from datetime import datetime, timedelta


from pathlib import Path

from app.models import AuthSession, Episode, Feed, FeedShare, User
from tests.conftest import admin_id
from tests.helpers import enable_login, login_as, make_user_row, make_feed_for
from tests.helpers import session as _session


def _anon():
    import app.main
    from fastapi.testclient import TestClient
    return TestClient(app.main.app)


def test_users_endpoints_need_an_admin_session(client):
    enable_login(client)
    make_user_row("bob", "bob-password")
    bob = login_as("bob", "bob-password")
    assert bob.get("/api/users").status_code == 403
    assert bob.post("/api/users", json={"username": "x", "password": "password1"}).status_code == 403
    assert _anon().get("/api/users").status_code == 401
    # An admin's API key may read but not change.
    key = client.post("/api/settings/api-keys", json={"name": "k"}).json()["key"]
    a = _anon()
    assert a.get("/api/users", headers={"X-API-Key": key}).status_code == 200
    assert a.post("/api/users", json={"username": "x", "password": "password1"}, headers={"X-API-Key": key}).status_code == 403
    # Any logged-in account may read the directory (everyone but itself).
    assert [d["username"] for d in bob.get("/api/users/directory").json()] == ["admin"]
    assert [d["username"] for d in client.get("/api/users/directory").json()] == ["bob"]


def test_users_mutations_refused_while_login_is_off(client):
    # With login off there are no accounts to administer: every users route is closed.
    assert client.get("/api/users").status_code == 403
    assert client.get("/api/users/1/sessions").status_code == 403
    r = client.post("/api/users", json={"username": "bob", "password": "password1"})
    assert r.status_code == 403 and "login" in r.json()["detail"].lower()
    assert client.get("/api/users/directory").json() == []


def test_create_user_rules_and_temporary_password(client):
    enable_login(client)
    r = client.post("/api/users", json={"username": "Bob.Smith", "can_import": True})
    assert r.status_code == 201, r.text
    u = r.json()
    assert u["username"] == "Bob.Smith" and u["storage_root"] == "users/Bob.Smith" and u["must_change_password"]
    assert u["can_import"] is True and u["can_create_api_keys"] is False and u["role"] == "user"
    temp = u["temporary_password"]
    assert temp and len(temp) >= 16
    # Case-insensitive uniqueness; charset; reserved names.
    assert client.post("/api/users", json={"username": "bob.smith", "password": "password1"}).status_code == 409
    for bad in ("ab", "a b", "../x", "users", "CON", "x..y", "a" * 33):
        assert client.post("/api/users", json={"username": bad, "password": "password1"}).status_code == 422, bad
    assert client.post("/api/users", json={"username": "carol", "password": "short"}).status_code == 422
    assert client.post("/api/users", json={"username": "carol", "password": "CAROL"}).status_code == 422
    # The temporary password works, flags the change, and blocks key minting.
    bob = login_as("Bob.Smith", temp)
    st = bob.get("/api/auth/status").json()
    assert st["must_change_password"] is True and st["permissions"] == {"can_create_api_keys": False, "can_import": True}
    assert bob.post("/api/auth/exchange-key", json={"name": "phone"}).status_code == 403
    r = bob.put("/api/auth/credentials", json={"current_password": temp, "new_username": "Bob.Smith", "new_password": "a-real-password"})
    assert r.status_code == 200, r.text
    assert bob.get("/api/auth/status").json()["must_change_password"] is False
    # A non-admin cannot rename themselves.
    assert bob.put("/api/auth/credentials", json={"current_password": "a-real-password", "new_username": "other", "new_password": "a-real-password2"}).status_code == 403
    # Each new account has its own Get Caught Up list.
    assert [p["name"] for p in bob.get("/api/playlists").json()] == ["Get Caught Up"]


def test_patch_rules_protect_self_root_and_last_admin(client):
    enable_login(client)
    me = admin_id()
    assert client.patch(f"/api/users/{me}", json={"role": "user"}).status_code == 409
    assert client.patch(f"/api/users/{me}", json={"is_active": False}).status_code == 409
    other = client.post("/api/users", json={"username": "carol", "password": "password1", "role": "admin"}).json()
    # Carol (an admin) may not demote the root admin either.
    carol = login_as("carol", "password1")
    assert carol.patch(f"/api/users/{me}", json={"role": "user"}).status_code == 409
    assert carol.patch(f"/api/users/{me}", json={"is_active": False}).status_code == 409
    # Deactivating Carol signs her out at once; her key stops; re-activation restores it.
    key = carol.post("/api/auth/exchange-key", json={"name": "k"}).json()["key"]
    assert client.patch(f"/api/users/{other['id']}", json={"is_active": False}).json()["is_active"] is False
    assert carol.get("/api/feeds").status_code == 401
    assert _anon().get("/api/feeds", headers={"X-API-Key": key}).status_code == 401
    r = _anon().post("/api/auth/login", json={"username": "carol", "password": "password1"})
    assert r.status_code == 401
    client.patch(f"/api/users/{other['id']}", json={"is_active": True})
    assert _anon().get("/api/feeds", headers={"X-API-Key": key}).status_code == 200
    # Permissions flip and reflect in auth status.
    client.patch(f"/api/users/{other['id']}", json={"role": "user", "can_create_api_keys": True})
    carol = login_as("carol", "password1")
    st = carol.get("/api/auth/status").json()
    assert st["role"] == "user" and st["permissions"]["can_create_api_keys"] is True and st["permissions"]["can_import"] is False
    assert client.get("/api/users/999").status_code == 404


def test_reset_password_and_admin_issued_keys(client):
    enable_login(client)
    me = admin_id()
    bob_id = client.post("/api/users", json={"username": "bob", "password": "password1"}).json()["id"]
    bob = login_as("bob", "password1")
    bkey = client.post(f"/api/users/{bob_id}/api-keys", json={"name": "Bob's phone"}).json()
    assert bkey["key"].startswith("cc_") and bkey["created_by_admin"] is True
    assert _anon().get("/api/feeds", headers={"X-API-Key": bkey["key"]}).status_code == 200
    assert [k["name"] for k in client.get(f"/api/users/{bob_id}/api-keys").json()] == ["Bob's phone"]
    # Reset: old password dead, sessions gone, keys kept only when asked.
    assert client.post(f"/api/users/{me}/reset-password", json={}).status_code == 409
    r = client.post(f"/api/users/{bob_id}/reset-password", json={"revoke_api_keys": False})
    assert r.status_code == 200 and r.json()["temporary_password"]
    assert bob.get("/api/feeds").status_code == 401
    assert _anon().post("/api/auth/login", json={"username": "bob", "password": "password1"}).status_code == 401
    assert _anon().get("/api/feeds", headers={"X-API-Key": bkey["key"]}).status_code == 200
    r = client.post(f"/api/users/{bob_id}/reset-password", json={"password": "another-pass", "revoke_api_keys": True})
    assert r.json()["revoked_keys"] == 1
    assert _anon().get("/api/feeds", headers={"X-API-Key": bkey["key"]}).status_code == 401
    bob = login_as("bob", "another-pass")
    assert bob.get("/api/auth/status").json()["must_change_password"] is True
    # Sessions: list shows the admin's own as current; revoke one; revoke all.
    sess = client.get(f"/api/users/{me}/sessions").json()
    assert any(s["current"] for s in sess)
    bsess = client.get(f"/api/users/{bob_id}/sessions").json()
    assert len(bsess) == 1 and bsess[0]["current"] is False
    assert client.delete(f"/api/users/{bob_id}/sessions/{bsess[0]['id']}").status_code == 204
    assert bob.get("/api/feeds").status_code == 401
    assert client.delete(f"/api/users/{me}/sessions/{bsess[0]['id']}").status_code == 404


def test_delete_user_cascades_and_file_choice(client, tmp_path):
    from app.models import GlobalSettings
    root = tmp_path / "lib"
    root.mkdir()
    db = _session()
    try:
        db.query(GlobalSettings).first().download_path = str(root); db.commit()
    finally:
        db.close()
    enable_login(client)
    me = admin_id()
    assert client.delete(f"/api/users/{me}").status_code == 409
    bob_id = client.post("/api/users", json={"username": "bob", "password": "password1"}).json()["id"]
    bob = login_as("bob", "password1")
    fid = make_feed_for(bob, "Bob Show")["id"]
    f = root / "users" / "bob" / "Bob Show" / "one.mp3"
    f.parent.mkdir(parents=True)
    f.write_bytes(b"x" * 10)
    db = _session()
    try:
        ep = Episode(feed_id=fid, title="one", guid="g1", status="downloaded", file_path=str(f))
        db.add(ep); db.commit(); eid = ep.id
        db.add(FeedShare(feed_id=fid, user_id=me)); db.commit()
    finally:
        db.close()
    bob.post(f"/api/episodes/{eid}/played", json={"played": True})
    assert client.get(f"/api/feeds/{fid}").status_code == 200          # shared with the admin
    # Keep files: rows go; the folder is moved aside under a name no account can have.
    r = client.delete(f"/api/users/{bob_id}?delete_files=false")
    assert r.status_code == 200 and r.json()["feeds_deleted"] == 1 and r.json()["files_deleted"] == 0
    kept = r.json()["kept_folder"]
    assert kept and "(deleted" in kept and not (root / "users" / "bob").exists()
    assert (Path(kept) / "Bob Show" / "one.mp3").exists()
    assert client.get(f"/api/feeds/{fid}").status_code == 404
    db = _session()
    try:
        assert db.query(User).filter(User.id == bob_id).count() == 0
        assert db.query(Feed).filter(Feed.id == fid).count() == 0
        assert db.query(FeedShare).count() == 0
        assert db.query(AuthSession).filter(AuthSession.user_id == bob_id).count() == 0
    finally:
        db.close()
    assert bob.get("/api/feeds").status_code == 401
    # Delete files: the sandbox is removed; the admin's library is not touched.
    carol_id = client.post("/api/users", json={"username": "carol", "password": "password1"}).json()["id"]
    (root / "users" / "carol" / "x").mkdir(parents=True)
    (root / "users" / "carol" / "x" / "a.mp3").write_bytes(b"y" * 5)
    (root / "Admin Show").mkdir()
    r = client.delete(f"/api/users/{carol_id}?delete_files=true")
    assert r.json()["files_deleted"] == 1 and r.json()["bytes_freed"] == 5
    assert not (root / "users" / "carol").exists() and (root / "Admin Show").exists()
    # A new "bob" starts clean: the retired folder is not his, and a stray non-empty
    # users/bob put there by hand blocks creation until it is moved.
    (root / "users" / "bob").mkdir()
    (root / "users" / "bob" / "x.mp3").write_bytes(b"z")
    assert client.post("/api/users", json={"username": "bob", "password": "password1"}).status_code == 409


def test_user_stats_match_their_own_view(client):
    enable_login(client)
    bob_id = client.post("/api/users", json={"username": "bob", "password": "password1"}).json()["id"]
    bob = login_as("bob", "password1")
    fid = make_feed_for(bob, "Bob Show")["id"]
    db = _session()
    try:
        ep = Episode(feed_id=fid, title="one", guid="g1", status="downloaded", file_path="/nonexistent/a.mp3",
                     duration="600", published_at=datetime.utcnow() - timedelta(days=1))
        db.add(ep); db.commit(); eid = ep.id
    finally:
        db.close()
    bob.post(f"/api/episodes/{eid}/progress", json={"position_seconds": 120})
    own = bob.get("/api/stats").json()
    r = client.get(f"/api/users/{bob_id}/stats")
    assert r.status_code == 200
    body = r.json()
    assert body["stats"]["total_listen_seconds"] == own["total_listen_seconds"] == 120
    assert body["stats"]["by_feed"] == own["by_feed"]
    assert body["account"]["username"] == "bob" and len(body["account"]["sessions"]) == 1
    assert body["account"]["last_login_ip"] and body["account"]["feeds_total"] == 1
    assert client.get(f"/api/users/{bob_id}/stats/feeds/{fid}").json()["listen_seconds"] == 120
    # The admin's own stats page does not include Bob's feed.
    assert client.get("/api/stats").json()["by_feed"] == []
    row = [u for u in client.get("/api/users").json() if u["id"] == bob_id][0]
    assert row["feeds_total"] == 1 and row["episodes_total"] == 1 and row["session_count"] == 1


def test_account_lockout_after_repeated_failures(client, monkeypatch):
    import app.auth as A
    monkeypatch.setattr(A, "ACCOUNT_LOCK_THRESHOLD", 3)
    # Keep the per-IP limiter out of the way so the per-account rule is what trips.
    monkeypatch.setattr(A, "_MAX_FAILURES", 100)
    enable_login(client)
    bob_id = client.post("/api/users", json={"username": "bob", "password": "password1"}).json()["id"]
    anon = _anon()
    for _ in range(3):
        assert anon.post("/api/auth/login", json={"username": "bob", "password": "wrong"}).status_code == 401
    # Locked: the right password is refused with the same generic answer.
    r = anon.post("/api/auth/login", json={"username": "bob", "password": "password1"})
    assert r.status_code == 401 and r.json()["detail"] == "Username and password do not match."
    assert client.get(f"/api/users/{bob_id}").json()["locked_until"] is not None
    client.patch(f"/api/users/{bob_id}", json={"unlock": True})
    assert anon.post("/api/auth/login", json={"username": "bob", "password": "password1"}).status_code == 200


def test_promotion_drops_keys_others_made_and_unlock_is_root_only(client):
    enable_login(client)
    carol_id = client.post("/api/users", json={"username": "carol", "password": "password1", "role": "admin"}).json()["id"]
    ulla_id = client.post("/api/users", json={"username": "ulla", "password": "password1"}).json()["id"]
    carol = login_as("carol", "password1")
    key = carol.post(f"/api/users/{ulla_id}/api-keys", json={"name": "x"}).json()["key"]
    assert carol.patch(f"/api/users/{ulla_id}", json={"role": "admin"}).status_code == 200
    assert _anon().get("/api/feeds", headers={"X-API-Key": key}).status_code == 401
    assert carol.patch(f"/api/users/{ulla_id}", json={"unlock": True}).status_code == 409
    assert client.patch(f"/api/users/{carol_id}", json={"unlock": True}).status_code == 200
