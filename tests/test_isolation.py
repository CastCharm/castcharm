"""Nobody sees anyone else's library. Every route that names a feed, episode
or playlist answers 404 to a stranger; a listen-only share answers 403 on
anything beyond listening; lists and global actions never cross accounts."""
from datetime import datetime, timedelta

import pytest

from app.models import Episode, Feed, FeedShare
from tests.conftest import admin_id
from tests.helpers import enable_login, login_as, make_user_row, make_feed_for
from tests.helpers import session as _session, user_id as _user_id, share as _share


def _episode(fid, title, days_ago=1, **kw):
    db = _session()
    try:
        e = Episode(feed_id=fid, title=title, guid=f"{fid}-{title}",
                    published_at=datetime.utcnow() - timedelta(days=days_ago),
                    status=kw.pop("status", "downloaded"), duration=kw.pop("duration", "600"),
                    file_path=kw.pop("file_path", f"/nonexistent/{fid}-{title}.mp3"),
                    enclosure_url=kw.pop("enclosure_url", "https://x.test/a.mp3"), **kw)
        db.add(e); db.commit(); return e.id
    finally:
        db.close()


@pytest.fixture()
def two(client):
    """Admin (on `client`) with a feed + episodes + playlist; Bob on his own client."""
    enable_login(client)
    make_user_row("bob", "bob-password")
    bob = login_as("bob", "bob-password")
    fid = make_feed_for(client, "Admin Show")["id"]
    e1 = _episode(fid, "one", 2)
    e2 = _episode(fid, "two", 1, status="pending", file_path=None)
    pl = client.post("/api/playlists", json={"name": "Mine"}).json()["id"]
    client.post(f"/api/playlists/{pl}/episodes", json={"episode_id": e1})
    return {"a": client, "b": bob, "fid": fid, "e1": e1, "e2": e2, "pl": pl, "bob_id": _user_id("bob")}


# ── the matrix ───────────────────────────────────────────────────────────────

# A minimal valid body per method so validation never masks the access answer.
_BODIES = {
    ("PUT", "/api/feeds/{feed_id}"): {"title": "x"},
    ("POST", "/api/feeds/{feed_id}/import-files"): {"directory": "/tmp"},
    ("POST", "/api/feeds/{feed_id}/import-preview"): {"directory": "/tmp"},
    ("POST", "/api/feeds/{feed_id}/import-stage"): {"items": []},
    ("POST", "/api/feeds/{feed_id}/supplementary"): {"url": "https://x.test/rss"},
    ("POST", "/api/feeds/{feed_id}/commit-feed-xml"): {"temp_id": "x"},
    ("PUT", "/api/feeds/{feed_id}/shares/{user_id}"): {},
    ("POST", "/api/episodes/{episode_id}/set-number"): {"seq_number": 1},
    ("POST", "/api/episodes/{episode_id}/set-image"): {"url": None},
    ("POST", "/api/episodes/{episode_id}/set-id3-tags"): {"tags": None},
    ("POST", "/api/episodes/{episode_id}/played"): {"played": True},
    ("POST", "/api/episodes/{episode_id}/progress"): {"position_seconds": 1},
    ("PUT", "/api/playlists/{playlist_id}"): {"name": "x"},
    ("POST", "/api/playlists/{playlist_id}/episodes"): {"episode_id": 1},
    ("PUT", "/api/playlists/{playlist_id}/episodes/reorder"): {"episode_ids": []},
}
_UPLOADS = {"/api/feeds/{feed_id}/upload-cover", "/api/feeds/{feed_id}/import-feed-xml",
            "/api/feeds/{feed_id}/preview-feed-xml", "/api/episodes/{episode_id}/upload-image"}
# Routes that don't take a visible object (or not yet in this batch).
_SKIP = {"/api/feeds/{feed_id}/shares", "/api/feeds/{feed_id}/shares/{user_id}"}


def _object_routes():
    import app.main
    out = []
    for r in app.main.app.routes:
        path = getattr(r, "path", "")
        if not any(k in path for k in ("{feed_id}", "{episode_id}", "{playlist_id}")) or path in _SKIP:
            continue
        if path.startswith("/api/users/"):
            continue          # admin-only; covered by test_users_admin
        for m in sorted(r.methods - {"HEAD", "OPTIONS"}):
            out.append((m, path))
    return out


def _call(client, method, path, params, as_sharee=False):
    url = path.format(**params)
    body = _BODIES.get((method, path))
    files = {"image": ("a.jpg", b"x", "image/jpeg"), "file": ("a.xml", b"<rss/>", "text/xml")} if path in _UPLOADS else None
    kw = {}
    if files:
        kw["files"] = files
    elif body is not None:
        kw["json"] = body
    return client.request(method, url, **kw)


def test_matrix_every_object_route_is_404_for_a_stranger(two):
    params = {"feed_id": two["fid"], "episode_id": two["e1"], "playlist_id": two["pl"], "sub_id": 1, "user_id": two["bob_id"]}
    routes = _object_routes()
    assert len(routes) > 50
    wrong = [(m, p, r.status_code) for m, p in routes
             if (r := _call(two["b"], m, p, params)).status_code != 404]
    assert wrong == [], wrong


# The level each gated route needs; a listen-only share must get 403 on these.
_PERM_ROUTES = [
    ("POST", "/api/feeds/{feed_id}/refresh"), ("POST", "/api/feeds/{feed_id}/clear-error"),
    ("POST", "/api/feeds/{feed_id}/download-all"), ("POST", "/api/feeds/{feed_id}/download-unplayed"),
    ("POST", "/api/feeds/{feed_id}/cancel-queued"), ("POST", "/api/feeds/{feed_id}/renumber"),
    ("POST", "/api/feeds/{feed_id}/apply-file-updates"), ("POST", "/api/feeds/{feed_id}/import-preview"),
    ("POST", "/api/feeds/{feed_id}/import-files"), ("POST", "/api/feeds/{feed_id}/import-stage"),
    ("POST", "/api/feeds/{feed_id}/upload-cover"), ("DELETE", "/api/feeds/{feed_id}/cover"),
    ("POST", "/api/feeds/{feed_id}/supplementary"), ("DELETE", "/api/feeds/{feed_id}/supplementary/{sub_id}"),
    ("POST", "/api/feeds/{feed_id}/import-feed-xml"), ("POST", "/api/feeds/{feed_id}/preview-feed-xml"),
    ("POST", "/api/feeds/{feed_id}/commit-feed-xml"), ("GET", "/api/feeds/{feed_id}/cleanup-preview"),
    ("POST", "/api/feeds/{feed_id}/autoclean/run"), ("PUT", "/api/feeds/{feed_id}"),
    ("POST", "/api/episodes/{episode_id}/download"), ("POST", "/api/episodes/{episode_id}/retry"),
    ("POST", "/api/episodes/{episode_id}/cancel"), ("POST", "/api/episodes/{episode_id}/dismiss"),
    ("DELETE", "/api/episodes/{episode_id}/file"), ("POST", "/api/episodes/{episode_id}/set-number"),
    ("POST", "/api/episodes/{episode_id}/set-image"), ("POST", "/api/episodes/{episode_id}/upload-image"),
    ("POST", "/api/episodes/{episode_id}/set-id3-tags"), ("POST", "/api/episodes/{episode_id}/hide"),
    ("POST", "/api/episodes/{episode_id}/unhide"),
]


def test_matrix_listen_only_share_gets_403_on_every_gated_route(two):
    _share(two["fid"], two["bob_id"])
    params = {"feed_id": two["fid"], "episode_id": two["e1"], "playlist_id": two["pl"], "sub_id": 1, "user_id": 0}
    wrong = [(m, p, r.status_code) for m, p in _PERM_ROUTES
             if (r := _call(two["b"], m, p, params)).status_code != 403]
    assert wrong == [], wrong
    # …while listening works: the feed, its episodes, the file, its state.
    b = two["b"]
    assert b.get(f"/api/feeds/{two['fid']}").status_code == 200
    assert [e["id"] for e in b.get(f"/api/feeds/{two['fid']}/episodes").json()] == [two["e2"], two["e1"]]
    assert b.post(f"/api/episodes/{two['e1']}/played", json={"played": True}).json()["played"] is True
    assert b.get(f"/api/episodes/{two['e1']}").json()["played"] is True
    assert two["a"].get(f"/api/episodes/{two['e1']}").json()["played"] is False
    assert b.get(f"/api/feeds/{two['fid']}/episode-index?filter=unplayed").json()["ids"] == [two["e2"]]


def test_share_flags_unlock_exactly_their_routes(two):
    _share(two["fid"], two["bob_id"], can_download=True)
    b = two["b"]
    assert b.post(f"/api/episodes/{two['e2']}/download").status_code == 200
    assert b.post(f"/api/feeds/{two['fid']}/cancel-queued").json()["cancelled"] == 1
    assert b.delete(f"/api/episodes/{two['e1']}/file").status_code == 403
    assert b.post(f"/api/episodes/{two['e1']}/hide").status_code == 403
    assert b.put(f"/api/feeds/{two['fid']}", json={"title": "x"}).status_code == 403


def test_sharee_feed_view_is_redacted(two):
    _share(two["fid"], two["bob_id"])
    f = two["b"].get(f"/api/feeds/{two['fid']}").json()
    assert f["is_owner"] is False and f["owner_id"] == admin_id()
    assert f["permissions"] == {"can_download": False, "can_manage_files": False,
                                "can_edit_metadata": False, "can_manage_feed": False}
    assert f["download_path"] is None and f["podcast_folder"] is None
    assert f["url"] in ("shared:",) or f["url"].endswith("/")      # origin only
    mine = two["a"].get(f"/api/feeds/{two['fid']}").json()
    assert mine["is_owner"] is True and all(mine["permissions"].values())
    # Owner-only fields are refused even with every flag.
    db = _session(); db.query(FeedShare).update({"can_manage_feed": True, "can_edit_metadata": True}); db.commit(); db.close()
    assert two["b"].put(f"/api/feeds/{two['fid']}", json={"url": "https://y.test/rss"}).status_code == 403
    assert two["b"].put(f"/api/feeds/{two['fid']}", json={"title": "ok", "download_path": "/x"}).status_code == 403
    assert two["b"].put(f"/api/feeds/{two['fid']}", json={"title": "renamed"}).json()["title"] == "renamed"


def test_lists_and_global_actions_never_cross_accounts(two, monkeypatch):
    import app.routers.episodes as E
    monkeypatch.setattr(E, "enqueue_download", lambda _id: None)   # stays queued for cancel-all to find
    a, b = two["a"], two["b"]
    bfid = make_feed_for(b, "Bob Show")["id"]
    be = _episode(bfid, "b1", status="pending", file_path=None)
    assert [f["id"] for f in b.get("/api/feeds").json()] == [bfid]
    assert [e["id"] for e in b.get("/api/episodes?limit=50").json()] == [be]
    assert b.get(f"/api/episodes?feed_id={two['fid']}").status_code == 404
    assert b.post("/api/episodes/download-all").json()["queued"] == 1
    assert a.get(f"/api/episodes/{two['e2']}").json()["status"] == "pending"
    assert b.post("/api/episodes/cancel-all").json()["cancelled"] == 1
    st = b.get("/api/status").json()
    assert st["feeds_total"] == 1 and st["episodes_total"] == 1
    assert b.get("/api/stats").json()["by_feed"][0]["feed_id"] == bfid
    assert b.get(f"/api/stats/feeds/{two['fid']}").status_code == 404
    assert b.get("/api/playlists/feed-memberships", params={"feed_id": two["fid"]}).status_code == 404
    assert b.get("/api/playlists/episode-memberships", params={"episode_id": two["e1"]}).status_code == 404
    assert b.get("/api/episodes/suggestions").status_code == 200
    assert b.get("/api/settings/logs").status_code == 403
    assert a.get("/api/settings/logs").status_code == 200


def test_bulk_skips_invisible_ids_and_refuses_missing_permission_atomically(two):
    a, b = two["a"], two["b"]
    bfid = make_feed_for(b, "Bob Show")["id"]
    be = _episode(bfid, "b1")
    # Admin's ids are invisible to Bob: skipped, nothing written, nothing learned.
    r = b.post("/api/episodes/bulk", json={"episode_ids": [two["e1"], be, 999999], "action": "mark_played"})
    assert r.json()["affected"] == 1
    assert a.get(f"/api/episodes/{two['e1']}").json()["played"] is False
    # Listen-only share: hide refused for the whole batch, including Bob's own episode.
    _share(two["fid"], two["bob_id"])
    r = b.post("/api/episodes/bulk", json={"episode_ids": [two["e1"], be], "action": "hide"})
    assert r.status_code == 403
    assert b.get(f"/api/episodes/{be}").json()["hidden"] is False


def test_same_url_two_users_two_feeds_delete_one_keeps_other(two, monkeypatch):
    import app.routers.feeds as F
    monkeypatch.setattr(F, "resolve_feed_url", lambda u: u)
    monkeypatch.setattr(F, "fetch_feed_metadata", lambda u, **k: {"title": "Same Show"})
    monkeypatch.setattr(F, "_bg_sync", lambda fid: None)
    a, b = two["a"], two["b"]
    fa = a.post("/api/feeds", json={"url": "https://same.test/rss"}).json()
    fb = b.post("/api/feeds", json={"url": "https://same.test/rss"}).json()
    assert fa["id"] != fb["id"] and fa["title"] == fb["title"] == "Same Show"
    assert a.post("/api/feeds", json={"url": "https://same.test/rss"}).status_code == 409
    assert a.delete(f"/api/feeds/{fa['id']}").status_code == 204
    assert b.get(f"/api/feeds/{fb['id']}").status_code == 200


def test_sharee_delete_is_leave_and_owner_delete_cascades(two):
    a, b = two["a"], two["b"]
    _share(two["fid"], two["bob_id"])
    bpl = b.post("/api/playlists", json={"name": "Bob's"}).json()["id"]
    b.post(f"/api/playlists/{bpl}/episodes", json={"episode_id": two["e1"]})
    b.post(f"/api/episodes/{two['e1']}/progress", json={"position_seconds": 30})
    b.post("/api/player/play", json={"context_type": "feed", "context_id": two["fid"], "episode_id": two["e1"]})
    # Leaving: Bob's view goes, the owner's podcast and files stay.
    assert b.delete(f"/api/feeds/{two['fid']}?delete_files=true&force=true").status_code == 204
    assert b.get(f"/api/feeds/{two['fid']}").status_code == 404
    assert a.get(f"/api/feeds/{two['fid']}").status_code == 200
    assert b.get(f"/api/playlists/{bpl}/episodes").json() == []
    assert b.get("/api/player/state").json()["current_episode_id"] is None
    db = _session()
    try:
        assert db.query(FeedShare).count() == 0
    finally:
        db.close()
    # Shared again, then the owner deletes: Bob loses it too.
    _share(two["fid"], two["bob_id"])
    assert b.get(f"/api/feeds/{two['fid']}").status_code == 200
    assert a.delete(f"/api/feeds/{two['fid']}").status_code == 204
    assert b.get(f"/api/feeds/{two['fid']}").status_code == 404
    db = _session()
    try:
        assert db.query(FeedShare).count() == 0 and db.query(Feed).filter(Feed.id == two["fid"]).count() == 0
    finally:
        db.close()


def test_supplementary_inherits_owner_and_shares(two, monkeypatch):
    import app.routers.feeds as F
    monkeypatch.setattr(F, "resolve_feed_url", lambda u: u)
    monkeypatch.setattr(F, "fetch_feed_metadata", lambda u, **k: {"title": "Extra"})
    monkeypatch.setattr(F, "_bg_sync", lambda fid: None)
    a, b = two["a"], two["b"]
    sub = a.post(f"/api/feeds/{two['fid']}/supplementary", json={"url": "https://x.test/extra"}).json()
    assert sub["owner_id"] == admin_id() and sub["primary_feed_id"] == two["fid"]
    se = _episode(sub["id"], "sub-ep")
    assert b.get(f"/api/feeds/{sub['id']}").status_code == 404
    _share(two["fid"], two["bob_id"])
    assert b.get(f"/api/feeds/{sub['id']}").status_code == 200
    assert b.get(f"/api/episodes/{se}").status_code == 200
    assert b.post(f"/api/feeds/{two['fid']}/supplementary", json={"url": "https://x.test/more"}).status_code == 403


def test_playlists_player_follow_visibility(two):
    _a, b = two["a"], two["b"]
    bpl = b.post("/api/playlists", json={"name": "Bob's"}).json()["id"]
    assert b.post(f"/api/playlists/{bpl}/episodes", json={"episode_id": two["e1"]}).status_code == 404
    assert b.post("/api/player/play", json={"context_type": "feed", "context_id": two["fid"]}).status_code == 404
    assert b.post("/api/player/play", json={"context_type": "playlist", "context_id": two["pl"]}).status_code == 404
    assert b.put("/api/player/state", json={"context_type": "feed", "context_id": two["fid"], "episode_id": two["e1"]}).status_code == 404
    # Smart rules naming an invisible feed select nothing from it.
    r = b.post("/api/playlists/preview", json={"feeds": {"mode": "include", "ids": [two["fid"]]}, "played": "any"})
    assert r.status_code == 200 and r.json()["count"] == 0


def test_admin_has_no_special_view_of_other_libraries(two):
    a, b = two["a"], two["b"]
    bfid = make_feed_for(b, "Bob Show")["id"]
    be = _episode(bfid, "b1")
    assert a.get(f"/api/feeds/{bfid}").status_code == 404
    assert a.get(f"/api/episodes/{be}/stream").status_code == 404
    assert [f["id"] for f in a.get("/api/feeds").json()] == [two["fid"]]


def test_a_stale_player_context_shows_nothing_it_no_longer_may(client):
    """The player remembers what it was playing by feed id. Deleting the feed
    frees the id; whoever gets it next must not appear in the old queue."""
    enable_login(client)
    make_user_row("bob", "bob-password")
    make_user_row("carol", "carol-password")
    bob, carol = login_as("bob", "bob-password"), login_as("carol", "carol-password")
    bf = make_feed_for(bob, "Bob Temp")["id"]
    _episode(bf, "b1")
    assert bob.post("/api/player/play", json={"context_type": "feed", "context_id": bf,
                                              "context_filter": "all"}).status_code == 200
    assert bob.delete(f"/api/feeds/{bf}").status_code == 204
    cf = make_feed_for(carol, "Carol Private")["id"]
    assert cf == bf                                   # SQLite hands the id straight back
    _episode(cf, "carol-secret")
    st = bob.get("/api/player/state").json()
    assert st["queue"] == [] and st["current_episode"] is None
