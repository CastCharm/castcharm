"""Listening state is per account: played, position, continue listening,
suggestions, counts, Get Caught Up, the player and stats all follow the caller."""
from datetime import datetime, timedelta

from app.models import Episode, EpisodeUserState, Feed
from tests.conftest import admin_id
from tests.helpers import enable_login, login_as, make_user_row, make_feed_for
from tests.helpers import session as _session


def _episode(fid, title, days_ago=1, **kw):
    db = _session()
    try:
        e = Episode(feed_id=fid, title=title, guid=f"{fid}-{title}",
                    published_at=datetime.utcnow() - timedelta(days=days_ago),
                    status=kw.pop("status", "downloaded"), duration=kw.pop("duration", "600"),
                    file_path=f"/nonexistent/{fid}-{title}.mp3", **kw)
        db.add(e); db.commit(); return e.id
    finally:
        db.close()


def _two_users(client):
    """The admin (signed in on `client`) and a second account on its own client."""
    enable_login(client)
    make_user_row("bob", "bob-password")
    return client, login_as("bob", "bob-password")


def test_mark_played_is_per_user(client):
    a, b = _two_users(client)
    fid = make_feed_for(a, "Show")["id"]
    ep = _episode(fid, "one")
    # Bob cannot see the admin's episode at all in later batches; for now the
    # state rows are what this test is about, so give Bob his own feed too.
    bfid = make_feed_for(b, "Bob's show")["id"]
    bep = _episode(bfid, "theirs")

    assert a.post(f"/api/episodes/{ep}/played", json={"played": True}).json()["played"] is True
    assert a.get(f"/api/episodes/{ep}").json()["played"] is True
    assert b.get(f"/api/episodes/{bep}").json()["played"] is False
    # A's state never leaks onto the shared row, and B's is independent.
    db = _session()
    try:
        rows = db.query(EpisodeUserState).all()
        assert {(r.user_id, r.episode_id, r.played) for r in rows} == {(admin_id(), ep, True)}
    finally:
        db.close()
    assert b.post(f"/api/episodes/{bep}/played", json={"played": True}).json()["played"] is True
    assert a.get(f"/api/episodes/{ep}").json()["played"] is True


def test_progress_and_continue_listening_per_user(client):
    a, b = _two_users(client)
    fid = make_feed_for(a, "Show")["id"]
    e1, e2 = _episode(fid, "one"), _episode(fid, "two")
    bfid = make_feed_for(b, "Bob")["id"]
    be = _episode(bfid, "b1")
    a.post(f"/api/episodes/{e1}/progress", json={"position_seconds": 120})
    b.post(f"/api/episodes/{be}/progress", json={"position_seconds": 30})
    assert [e["id"] for e in a.get("/api/episodes/continue-listening").json()] == [e1]
    assert [e["id"] for e in b.get("/api/episodes/continue-listening").json()] == [be]
    assert a.get(f"/api/episodes/{e1}").json()["play_position_seconds"] == 120
    assert a.get(f"/api/episodes/{e2}").json()["play_position_seconds"] == 0


def test_toggle_without_body_uses_callers_state(client):
    a, b = _two_users(client)
    fid = make_feed_for(a, "Show")["id"]
    ep = _episode(fid, "one")
    assert a.post(f"/api/episodes/{ep}/played").json()["played"] is True
    assert a.post(f"/api/episodes/{ep}/played").json()["played"] is False
    # Marking played moves the position to the end; unmarking resets it.
    assert a.post(f"/api/episodes/{ep}/played", json={"played": True}).json()["play_position_seconds"] == 600
    assert a.post(f"/api/episodes/{ep}/played", json={"played": False}).json()["play_position_seconds"] == 0


def test_episode_index_and_feed_counts_per_user(client):
    a, b = _two_users(client)
    fid = make_feed_for(a, "Show")["id"]
    e1, e2, e3 = _episode(fid, "one", 3), _episode(fid, "two", 2), _episode(fid, "three", 1)
    a.post(f"/api/episodes/{e1}/played", json={"played": True})
    a.post(f"/api/episodes/{e2}/progress", json={"position_seconds": 10})
    assert a.get(f"/api/feeds/{fid}/episode-index?filter=unplayed").json()["ids"] == [e3, e2]
    assert a.get(f"/api/feeds/{fid}/episode-index?filter=in_progress").json()["ids"] == [e2]
    feed = a.get(f"/api/feeds/{fid}").json()
    assert feed["unplayed_count"] == 2 and feed["episode_count"] == 3
    # Someone else's view of the same rows (direct query; visibility rules come
    # in the next batch) shows nothing played.
    db = _session()
    try:
        from app.routers.feeds import _bulk_episode_counts
        bob = db.execute(__import__("sqlalchemy").text("select id from users where username='bob'")).scalar()
        assert _bulk_episode_counts([fid], db, bob)[fid]["unplayed_count"] == 3
    finally:
        db.close()


def test_mark_all_and_bulk_are_per_user(client):
    a, b = _two_users(client)
    fid = make_feed_for(a, "Show")["id"]
    ids = [_episode(fid, f"e{i}", i) for i in range(3)]
    assert a.post(f"/api/feeds/{fid}/mark-all-played").json()["updated"] == 3
    assert a.post(f"/api/feeds/{fid}/mark-all-played").json()["updated"] == 0
    assert a.post("/api/episodes/bulk", json={"episode_ids": ids[:2], "action": "mark_unplayed"}).json()["affected"] == 2
    # Newest first: e0 was published today, e1 yesterday.
    assert a.get(f"/api/feeds/{fid}/episode-index?filter=unplayed").json()["ids"] == ids[:2]
    db = _session()
    try:
        assert db.query(EpisodeUserState).filter(EpisodeUserState.user_id != admin_id()).count() == 0
    finally:
        db.close()


def test_get_caught_up_and_player_follow_the_listener(client):
    a, b = _two_users(client)
    fid = make_feed_for(a, "Show")["id"]
    e1, e2 = _episode(fid, "one", 2), _episode(fid, "two", 1)
    # Each account has its own built-in playlist.
    pls_a = [p for p in a.get("/api/playlists").json() if p["is_system"]]
    pls_b = [p for p in b.get("/api/playlists").json() if p["is_system"]]
    assert len(pls_a) == 1 and len(pls_b) == 1 and pls_a[0]["id"] != pls_b[0]["id"]
    # Another account's playlist does not exist for the caller.
    assert b.get(f"/api/playlists/{pls_a[0]['id']}").status_code == 404
    assert b.delete(f"/api/playlists/{pls_a[0]['id']}").status_code == 404
    a.post(f"/api/episodes/{e1}/played", json={"played": True})
    assert [e["id"] for e in a.get(f"/api/playlists/{pls_a[0]['id']}/episodes").json()] == [e2]
    # Player state is per account.
    st = a.post("/api/player/play", json={"context_type": "feed", "context_id": fid, "context_filter": "unplayed"}).json()
    assert st["current_episode_id"] == e2
    assert b.get("/api/player/state").json()["current_episode_id"] is None
    assert a.get("/api/player/state").json()["current_episode_id"] == e2


def test_stats_listen_time_and_counts_per_user(client):
    a, b = _two_users(client)
    fid = make_feed_for(a, "Show")["id"]
    e1, e2 = _episode(fid, "one", 2), _episode(fid, "two", 1)
    a.post(f"/api/episodes/{e1}/progress", json={"position_seconds": 100})
    a.post(f"/api/episodes/{e2}/played", json={"played": True})
    sa = a.get("/api/stats").json()
    assert sa["total_listen_seconds"] == 700 and sa["total_unplayed_count"] == 1 and sa["total_partially_played_count"] == 1
    sb = b.get("/api/stats").json()
    assert sb["total_listen_seconds"] == 0 and sb["total_partially_played_count"] == 0
    fa = a.get(f"/api/stats/feeds/{fid}").json()
    assert fa["listen_seconds"] == 700 and fa["unplayed_count"] == 1


def test_cleanup_uses_owners_played_state(client, tmp_path):
    from app.cleanup import run_keep_latest_cleanup
    from app.models import GlobalSettings
    a, b = _two_users(client)
    fid = make_feed_for(a, "Show")["id"]
    # Cleanup only ever removes files inside the owner's folder.
    (tmp_path / "Show").mkdir()
    f = tmp_path / "Show" / "ep.mp3"
    f.write_bytes(b"x" * 10)
    db = _session()
    try:
        db.query(GlobalSettings).first().download_path = str(tmp_path); db.commit()
        ep = Episode(feed_id=fid, title="one", guid="g1", status="downloaded", file_path=str(f), duration="600")
        db.add(ep); db.commit()
        eid = ep.id
        feed = db.get(Feed, fid)
        feed.autoclean_enabled, feed.autoclean_mode = True, "unplayed"
        bob = db.execute(__import__("sqlalchemy").text("select id from users where username='bob'")).scalar()
        # Bob (not the owner) has played it; the owner has not → the file stays.
        db.add(EpisodeUserState(user_id=bob, episode_id=eid, played=True)); db.commit()
        assert run_keep_latest_cleanup(fid, db) == [] and f.exists()
        # The owner plays it → the owner's policy deletes it.
        db.add(EpisodeUserState(user_id=admin_id(), episode_id=eid, played=True)); db.commit()
        assert run_keep_latest_cleanup(fid, db) == [eid] and not f.exists()
    finally:
        db.close()


def test_state_rows_cascade_with_episode_and_user(client):
    a, b = _two_users(client)
    fid = make_feed_for(a, "Show")["id"]
    ep = _episode(fid, "one")
    a.post(f"/api/episodes/{ep}/played", json={"played": True})
    db = _session()
    try:
        assert db.query(EpisodeUserState).count() == 1
        db.delete(db.get(Episode, ep)); db.commit()
        assert db.query(EpisodeUserState).count() == 0
    finally:
        db.close()


def test_default_play_order_is_per_user(client):
    a, b = _two_users(client)
    fid = make_feed_for(a, "Show")["id"]
    _e1, _e2 = _episode(fid, "one", 2), _episode(fid, "two", 1)
    assert a.put("/api/settings", json={"default_play_order": "newest"}).json()["default_play_order"] == "newest"
    assert b.get("/api/settings").json()["default_play_order"] == "oldest"
    assert a.get(f"/api/feeds/{fid}").json()["play_order"] == "newest"
    # Instance-wide values stay shared and the admin's own values stay theirs.
    assert a.put("/api/settings", json={"theme": "dawn", "check_interval": 90}).status_code == 200
    gb = b.get("/api/settings").json()
    assert gb["theme"] == "midnight" and "check_interval" not in gb       # not theirs to see
    assert a.get("/api/settings").json()["check_interval"] == 90
