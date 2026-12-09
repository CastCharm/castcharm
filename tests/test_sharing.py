"""Sharing a podcast: who may share, what a share allows, and what happens
when it is withdrawn or the feed goes away."""
from datetime import datetime, timedelta

import pytest

from app.models import Episode, EpisodeUserState, Feed, FeedShare, PlaylistEpisode
from tests.conftest import admin_id
from tests.helpers import enable_login, login_as, make_user_row, make_feed_for
from tests.helpers import session as _session


def _episode(fid, title, days_ago=1, **kw):
    db = _session()
    try:
        e = Episode(feed_id=fid, title=title, guid=f"{fid}-{title}",
                    published_at=datetime.utcnow() - timedelta(days=days_ago),
                    status=kw.pop("status", "downloaded"), duration=kw.pop("duration", "600"),
                    file_path=kw.pop("file_path", f"/nonexistent/{fid}-{title}.mp3"),
                    enclosure_url="https://x.test/a.mp3", **kw)
        db.add(e); db.commit(); return e.id
    finally:
        db.close()


@pytest.fixture()
def world(client):
    enable_login(client)
    bob_id = make_user_row("bob", "bob-password")
    carol_id = make_user_row("carol", "carol-password")
    bob = login_as("bob", "bob-password")
    carol = login_as("carol", "carol-password")
    fid = make_feed_for(client, "Admin Show")["id"]
    e1, e2 = _episode(fid, "one", 2), _episode(fid, "two", 1, status="pending", file_path=None)
    return dict(a=client, b=bob, c=carol, bob_id=bob_id, carol_id=carol_id, fid=fid, e1=e1, e2=e2)


def test_share_default_is_listen_only_and_owner_sees_list(world):
    a, b, fid = world["a"], world["b"], world["fid"]
    assert b.get(f"/api/feeds/{fid}").status_code == 404
    r = a.put(f"/api/feeds/{fid}/shares/{world['bob_id']}", json={})
    assert r.status_code == 200, r.text
    sh = r.json()
    assert sh["username"] == "bob" and not any(sh[f] for f in ("can_download", "can_manage_files", "can_edit_metadata", "can_manage_feed"))
    assert [s["username"] for s in a.get(f"/api/feeds/{fid}/shares").json()] == ["bob"]
    own = a.get(f"/api/feeds/{fid}").json()
    assert own["shared_with"][0]["username"] == "bob" and own["is_owner"] and own["owner_username"] == "admin"
    f = b.get(f"/api/feeds/{fid}").json()
    assert f["shared_with"] is None and f["owner_username"] == "admin" and f["is_owner"] is False
    assert [x["id"] for x in b.get("/api/feeds").json()] == [fid]
    ep = b.get(f"/api/episodes/{world['e1']}").json()
    assert ep["permissions"] == {"can_download": False, "can_manage_files": False, "can_edit_metadata": False,
                                 "can_manage_feed": False, "is_owner": False}
    assert all(a.get(f"/api/episodes/{world['e1']}").json()["permissions"].values())
    # Upsert changes flags and stamps updated_at.
    r = a.put(f"/api/feeds/{fid}/shares/{world['bob_id']}", json={"can_download": True})
    assert r.json()["can_download"] is True and r.json()["updated_at"]
    assert b.get(f"/api/feeds/{fid}/episodes").json()[0]["permissions"]["can_download"] is True


def test_only_the_owner_shares(world):
    a, b, c, fid = world["a"], world["b"], world["c"], world["fid"]
    a.put(f"/api/feeds/{fid}/shares/{world['bob_id']}", json={"can_manage_feed": True})
    # Bob (every flag but ownership) cannot share on, list shares, or unshare Carol.
    assert b.put(f"/api/feeds/{fid}/shares/{world['carol_id']}", json={}).status_code == 403
    assert b.get(f"/api/feeds/{fid}/shares").status_code == 403
    assert b.delete(f"/api/feeds/{fid}/shares/{world['carol_id']}").status_code == 403
    # Carol cannot even see it.
    assert c.put(f"/api/feeds/{fid}/shares/{world['bob_id']}", json={}).status_code == 404
    # An admin's own library is ordinary: Bob's feed is invisible to the admin.
    bfid = make_feed_for(b, "Bob Show")["id"]
    assert a.put(f"/api/feeds/{bfid}/shares/{world['carol_id']}", json={}).status_code == 404


def test_share_validation(world):
    a, fid = world["a"], world["fid"]
    assert a.put(f"/api/feeds/{fid}/shares/{admin_id()}", json={}).status_code == 422
    assert a.put(f"/api/feeds/{fid}/shares/9999", json={}).status_code == 404
    a.patch(f"/api/users/{world['carol_id']}", json={"is_active": False})
    assert a.put(f"/api/feeds/{fid}/shares/{world['carol_id']}", json={}).status_code == 404   # same answer as no such account
    assert a.put(f"/api/feeds/{fid}/shares/{world['bob_id']}", json={"bogus": True}).status_code in (200, 422)
    assert a.delete(f"/api/feeds/{fid}/shares/{world['carol_id']}").status_code == 404


def test_share_on_supplementary_points_to_primary(world, monkeypatch):
    import app.routers.feeds as F
    monkeypatch.setattr(F, "resolve_feed_url", lambda u: u)
    monkeypatch.setattr(F, "fetch_feed_metadata", lambda u, **k: {"title": "Extra"})
    monkeypatch.setattr(F, "_bg_sync", lambda fid: None)
    a, b, fid = world["a"], world["b"], world["fid"]
    sub = a.post(f"/api/feeds/{fid}/supplementary", json={"url": "https://x.test/extra"}).json()
    assert a.put(f"/api/feeds/{sub['id']}/shares/{world['bob_id']}", json={}).status_code == 422
    a.put(f"/api/feeds/{fid}/shares/{world['bob_id']}", json={})
    assert b.get(f"/api/feeds/{sub['id']}").status_code == 200
    # Listing shares through the supplementary resolves to the primary's.
    assert [s["username"] for s in a.get(f"/api/feeds/{sub['id']}/shares").json()] == ["bob"]


def test_unshare_and_leave_purge_the_listeners_state(world):
    a, b, fid, e1 = world["a"], world["b"], world["fid"], world["e1"]
    a.put(f"/api/feeds/{fid}/shares/{world['bob_id']}", json={})
    pl = b.post("/api/playlists", json={"name": "mine"}).json()["id"]
    b.post(f"/api/playlists/{pl}/episodes", json={"episode_id": e1})
    b.post(f"/api/episodes/{e1}/progress", json={"position_seconds": 42})
    b.post("/api/player/play", json={"context_type": "feed", "context_id": fid, "episode_id": e1})
    a.post(f"/api/episodes/{e1}/progress", json={"position_seconds": 7})
    # Owner withdraws: Bob's rows go, the owner's stay.
    assert a.delete(f"/api/feeds/{fid}/shares/{world['bob_id']}").status_code == 204
    assert b.get(f"/api/feeds/{fid}").status_code == 404
    assert b.get(f"/api/playlists/{pl}/episodes").json() == []
    assert b.get("/api/player/state").json()["context_id"] is None
    db = _session()
    try:
        assert db.query(EpisodeUserState).filter(EpisodeUserState.user_id == world["bob_id"]).count() == 0
        assert db.query(PlaylistEpisode).count() == 0
        assert db.get(EpisodeUserState, (admin_id(), e1)).play_position_seconds == 7
    finally:
        db.close()
    # Shared again; Bob leaves by the shares route this time.
    a.put(f"/api/feeds/{fid}/shares/{world['bob_id']}", json={})
    assert b.get(f"/api/feeds/{fid}").status_code == 200
    assert b.delete(f"/api/feeds/{fid}/shares/{world['bob_id']}").status_code == 204
    assert b.get(f"/api/feeds/{fid}").status_code == 404
    assert a.get(f"/api/feeds/{fid}").json()["shared_with"] == []


def test_owner_delete_and_user_delete_cascade_shares(world):
    a, b, _c, fid = world["a"], world["b"], world["c"], world["fid"]
    a.put(f"/api/feeds/{fid}/shares/{world['bob_id']}", json={})
    a.put(f"/api/feeds/{fid}/shares/{world['carol_id']}", json={})
    # Deleting the sharee account drops its share; the feed is untouched.
    a.delete(f"/api/users/{world['carol_id']}")
    assert [s["username"] for s in a.get(f"/api/feeds/{fid}/shares").json()] == ["bob"]
    # Bob shares his feed with the admin, then Bob is deleted: the admin loses it.
    bfid = make_feed_for(b, "Bob Show")["id"]
    b.put(f"/api/feeds/{bfid}/shares/{admin_id()}", json={})
    assert a.get(f"/api/feeds/{bfid}").status_code == 200
    a.delete(f"/api/users/{world['bob_id']}")
    assert a.get(f"/api/feeds/{bfid}").status_code == 404
    db = _session()
    try:
        assert db.query(FeedShare).count() == 0 and db.query(Feed).filter(Feed.id == bfid).count() == 0
    finally:
        db.close()


def test_sharee_downloads_land_with_the_owner_and_global_actions_respect_the_flag(world):
    a, b, fid, e2 = world["a"], world["b"], world["fid"], world["e2"]
    a.put(f"/api/feeds/{fid}/shares/{world['bob_id']}", json={})
    assert b.post("/api/episodes/download-all").json()["queued"] == 0
    a.put(f"/api/feeds/{fid}/shares/{world['bob_id']}", json={"can_download": True})
    assert b.post("/api/episodes/download-all").json()["queued"] == 1
    assert a.get(f"/api/episodes/{e2}").json()["status"] in ("queued", "downloading")
    assert b.post(f"/api/feeds/{fid}/cancel-queued").json()["cancelled"] == 1
    # Bob's own auto-download default has no bearing on the owner's feed.
    b.put("/api/settings", json={"auto_download_new": False})
    db = _session()
    try:
        from app.users import effective_settings
        assert effective_settings(db.get(Feed, fid), db).auto_download_new is True
    finally:
        db.close()


def test_sharee_stats_and_opml(world):
    a, b, fid, e1 = world["a"], world["b"], world["fid"], world["e1"]
    a.put(f"/api/feeds/{fid}/shares/{world['bob_id']}", json={})
    b.post(f"/api/episodes/{e1}/progress", json={"position_seconds": 100})
    st = b.get("/api/stats").json()
    assert st["total_listen_seconds"] == 100 and st["by_feed"][0]["feed_id"] == fid
    assert a.get("/api/stats").json()["total_listen_seconds"] == 0
    a.put(f"/api/feeds/{fid}", json={"active": True})       # manual feeds start paused
    assert "Admin Show" not in b.get("/api/feeds/opml").text
    assert "Admin Show" in a.get("/api/feeds/opml").text


def test_api_key_carries_its_users_share_permissions(world):
    a, b, fid, e1 = world["a"], world["b"], world["fid"], world["e1"]
    a.put(f"/api/feeds/{fid}/shares/{world['bob_id']}", json={"can_edit_metadata": True})
    a.patch(f"/api/users/{world['bob_id']}", json={"can_create_api_keys": True})
    b = login_as("bob", "bob-password")
    key = b.post("/api/auth/exchange-key", json={"name": "k"}).json()["key"]
    import app.main
    from fastapi.testclient import TestClient
    anon = TestClient(app.main.app)
    h = {"X-API-Key": key}
    assert anon.post(f"/api/episodes/{e1}/hide", headers=h).status_code == 200
    assert anon.delete(f"/api/episodes/{e1}/file", headers=h).status_code == 403
    assert anon.put(f"/api/feeds/{fid}/shares/{world['carol_id']}", json={}, headers=h).status_code == 403


def test_sharing_with_login_off_is_refused(client):
    fid = make_feed_for(client, "Show")["id"]
    assert client.put(f"/api/feeds/{fid}/shares/2", json={}).status_code in (404, 422)
    assert client.get(f"/api/feeds/{fid}").json()["shared_with"] == []
