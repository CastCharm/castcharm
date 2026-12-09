"""Settings: an admin sees the whole payload (instance plus their own), a
user sees and changes only what is theirs."""
from tests.helpers import enable_login, login_as, make_user_row

USER_FIELDS = {"theme", "default_play_order", "auto_played_threshold", "show_suggested_listening",
               "episode_page_size", "auto_download_new", "autoclean_enabled", "autoclean_mode",
               "keep_latest", "keep_unplayed", "filename_date_prefix", "filename_episode_number",
               "organize_by_year", "save_xml", "default_id3_mapping"}


def test_admin_payload_shape_unchanged_and_writes_split(client):
    enable_login(client)
    s = client.get("/api/settings").json()
    assert {"download_path", "check_interval", "theme", "organize_by_year", "notify_url_set"} <= set(s)
    r = client.put("/api/settings", json={"theme": "dawn", "check_interval": 90, "organize_by_year": False})
    assert r.status_code == 200
    s = r.json()
    assert s["theme"] == "dawn" and s["check_interval"] == 90 and s["organize_by_year"] is False


def test_user_sees_only_their_subset_and_instance_fields_are_refused(client):
    enable_login(client)
    make_user_row("bob", "bob-password")
    bob = login_as("bob", "bob-password")
    s = bob.get("/api/settings").json()
    assert set(s) == USER_FIELDS | {"timezone"}        # timezone is read-only for them
    assert bob.put("/api/settings", json={"theme": "dawn", "keep_latest": 5}).status_code == 200
    r = bob.put("/api/settings", json={"theme": "dawn", "check_interval": 5})
    assert r.status_code == 422 and "check_interval" in str(r.json()["detail"])
    r = bob.put("/api/settings", json={"download_path": "/etc"})
    assert r.status_code == 422
    assert bob.put("/api/settings", json={"timezone": "Europe/Paris"}).status_code == 422
    assert bob.put("/api/settings", json={"default_play_order": "sideways"}).status_code == 422
    # Nothing leaked across: the admin's values stayed theirs.
    a = client.get("/api/settings").json()
    assert a["theme"] == "midnight" and a["keep_latest"] is None and a["check_interval"] == 60
    assert bob.get("/api/settings").json()["theme"] == "dawn"


def test_user_cannot_touch_admin_surfaces(client):
    enable_login(client)
    make_user_row("bob", "bob-password")
    bob = login_as("bob", "bob-password")
    assert bob.get("/api/settings/logs").status_code == 403
    assert bob.post("/api/settings/notifications/test").status_code in (403, 422)
    assert bob.get("/api/settings/timezones").status_code == 200
    # Running auto-cleanup is theirs alone (no feeds: nothing deleted).
    assert bob.post("/api/settings/autoclean/run").json() == {"deleted": 0}
