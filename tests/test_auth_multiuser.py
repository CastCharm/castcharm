"""Identity on a fresh install: the wizard creates the admin, an open instance
runs as that admin, and keys minted there belong to it."""
from tests.helpers import enable_login


def test_wizard_creates_the_admin_account(client):
    st = client.get("/api/auth/status").json()
    assert st["setup_complete"] is False and st["auth_enabled"] is False
    # Open instance: the root admin, with no session.
    assert st["logged_in"] is True and st["role"] == "admin" and st["auth_method"] == "none"
    r = client.post("/api/setup/complete", json={
        "enable_auth": True, "username": "ryan", "password": "a-long-password",
        "theme": "dawn", "organize_by_year": False, "default_play_order": "newest", "timezone": "America/Chicago",
    })
    assert r.status_code == 200, r.text
    st = client.get("/api/auth/status").json()
    assert st["auth_enabled"] and st["logged_in"] and st["username"] == "ryan" and st["auth_method"] == "session"
    s = client.get("/api/settings").json()
    assert s["theme"] == "dawn" and s["organize_by_year"] is False and s["default_play_order"] == "newest"
    assert s["timezone"] == "America/Chicago"
    # Second run of the wizard is refused, as before.
    assert client.post("/api/setup/complete", json={"enable_auth": False}).status_code == 403
    # Fresh client: locked out until it logs in with the wizard's credentials.
    from tests.helpers import login_as
    other = login_as("ryan", "a-long-password")
    assert other.get("/api/feeds").status_code == 200


def test_open_instance_mints_admin_keys_and_scopes_them(client):
    r = client.post("/api/auth/exchange-key", json={"name": "Pixel"})
    assert r.status_code == 200, r.text
    key = r.json()["key"]
    keys = client.get("/api/settings/api-keys").json()
    assert [k["name"] for k in keys] == ["Pixel"]
    # Turn login on: the key keeps working and still belongs to the admin.
    enable_login(client)
    import app.main
    from fastapi.testclient import TestClient
    anon = TestClient(app.main.app)
    assert anon.get("/api/feeds").status_code == 401
    assert anon.get("/api/feeds", headers={"X-API-Key": key}).status_code == 200
    # A key authenticating sees only itself and may rename only itself.
    mine = anon.get("/api/settings/api-keys", headers={"X-API-Key": key}).json()
    assert len(mine) == 1 and mine[0]["name"] == "Pixel"
    assert anon.patch(f"/api/settings/api-keys/{mine[0]['id']}", json={"name": "Pixel 9"},
                      headers={"X-API-Key": key}).json()["name"] == "Pixel 9"
    # Keys cannot mint keys; an unknown id is a 404.
    assert anon.post("/api/settings/api-keys", json={"name": "x"}, headers={"X-API-Key": key}).status_code == 403
    assert client.delete("/api/settings/api-keys/9999").status_code == 404


def test_disable_login_refused_while_other_accounts_exist(client):
    from tests.helpers import make_user_row
    enable_login(client)
    make_user_row("bob")
    r = client.post("/api/auth/disable", json={"username": "admin", "password": "correct horse"})
    assert r.status_code == 409 and "Users" in r.json()["detail"]
