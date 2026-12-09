"""Every account's files stay in its own sandbox: where they land, what may
be served, what may be imported, and what a delete may remove."""
import os
from datetime import datetime

import pytest

from app.models import Episode, Feed, FeedShare
from tests.conftest import admin_id
from tests.helpers import enable_login, login_as, make_user_row, make_feed_for
from tests.helpers import session as _session, set_root as _set_root, user_id as _user_id


def _episode_with_file(fid, path, title="one"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(b"\xff\xfb" + b"\x00" * 100)
    db = _session()
    try:
        e = Episode(feed_id=fid, title=title, guid=f"{fid}-{title}", status="downloaded", file_path=str(path),
                    enclosure_type="audio/mpeg", published_at=datetime(2024, 1, 1))
        db.add(e); db.commit(); return e.id
    finally:
        db.close()


@pytest.fixture()
def sandbox(client, tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    _set_root(root)
    enable_login(client)
    make_user_row("bob", "bob-password")
    bob = login_as("bob", "bob-password")
    return {"a": client, "b": bob, "root": root, "bob_id": _user_id("bob")}


def test_feed_folders_land_in_the_owners_sandbox(sandbox):
    a, b, root = sandbox["a"], sandbox["b"], sandbox["root"]
    fa = make_feed_for(a, "My Show")
    fb = make_feed_for(b, "My Show")                   # same title, other account: fine
    assert fa["podcast_folder"] == str(root / "My Show")
    assert fb["podcast_folder"] == str(root / "users" / "bob" / "My Show")
    # Within one account the title still clashes.
    assert a.post("/api/feeds/manual", json={"title": "My Show"}).status_code == 409
    # An admin podcast called "users" moves aside from the accounts folder.
    fu = make_feed_for(a, "users")
    assert fu["podcast_folder"] == str(root / "users (podcast)")


def test_download_path_override_is_admin_only(sandbox):
    a, b = sandbox["a"], sandbox["b"]
    fb = make_feed_for(b, "Bob Show")["id"]
    assert b.put(f"/api/feeds/{fb}", json={"download_path": "/etc"}).status_code == 422
    fa = make_feed_for(a, "Admin Show")["id"]
    assert a.put(f"/api/feeds/{fa}", json={"download_path": str(sandbox["root"] / "elsewhere")}).status_code == 200


def test_streams_only_from_the_owners_sandbox(sandbox, tmp_path):
    a, b, root = sandbox["a"], sandbox["b"], sandbox["root"]
    fa = make_feed_for(a, "Admin Show")["id"]
    inside = _episode_with_file(fa, root / "Admin Show" / "2024" / "one.mp3", "inside")
    outside = _episode_with_file(fa, tmp_path / "elsewhere" / "two.mp3", "outside")
    in_users = _episode_with_file(fa, root / "users" / "bob" / "Sneaky" / "three.mp3", "in-users")
    assert a.get(f"/api/episodes/{inside}/stream").status_code == 200
    assert a.get(f"/api/episodes/{inside}/file").status_code == 200
    assert a.get(f"/api/episodes/{outside}/stream").status_code == 403
    assert a.get(f"/api/episodes/{in_users}/stream").status_code == 403
    # A symlink that points out of the sandbox is refused too.
    link = root / "Admin Show" / "link.mp3"
    try:
        os.symlink(tmp_path / "elsewhere" / "two.mp3", link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not available")
    db = _session()
    try:
        e = Episode(feed_id=fa, title="linked", guid="linked", status="downloaded", file_path=str(link))
        db.add(e); db.commit(); linked = e.id
    finally:
        db.close()
    assert a.get(f"/api/episodes/{linked}/stream").status_code == 403
    # A sharee streams the OWNER's file (checked against the owner's root, not theirs).
    db = _session()
    try:
        db.add(FeedShare(feed_id=fa, user_id=sandbox["bob_id"])); db.commit()
    finally:
        db.close()
    assert b.get(f"/api/episodes/{inside}/stream").status_code == 200
    assert b.get(f"/api/episodes/{inside}/cover.jpg").status_code == 404


def test_bobs_files_live_under_users_bob(sandbox):
    b, root = sandbox["b"], sandbox["root"]
    fb = make_feed_for(b, "Bob Show")["id"]
    ok = _episode_with_file(fb, root / "users" / "bob" / "Bob Show" / "one.mp3")
    bad = _episode_with_file(fb, root / "Admin Show" / "stolen.mp3", "stolen")
    assert b.get(f"/api/episodes/{ok}/stream").status_code == 200
    assert b.get(f"/api/episodes/{bad}/stream").status_code == 403


def test_import_sources_are_confined(sandbox, tmp_path):
    a, b, root = sandbox["a"], sandbox["b"], sandbox["root"]
    (root / "users" / "bob" / "inbox").mkdir(parents=True)
    (root / "users" / "carol").mkdir(parents=True)
    (tmp_path / "anywhere").mkdir()
    fa = make_feed_for(a, "Admin Show")["id"]
    fb = make_feed_for(b, "Bob Show")["id"]
    # Bob has no import permission at all.
    r = b.post(f"/api/feeds/{fb}/import-preview", json={"directory": str(root / "users" / "bob" / "inbox")})
    assert r.status_code == 403 and "admin" in r.json()["detail"].lower()
    assert b.get("/api/system/browse-dirs").status_code == 403
    # Granted: only inside their own sandbox.
    db = _session()
    try:
        from app.models import User
        db.get(User, sandbox["bob_id"]).can_import = True; db.commit()
    finally:
        db.close()
    assert b.post(f"/api/feeds/{fb}/import-preview", json={"directory": str(root / "users" / "bob" / "inbox")}).status_code == 200
    assert b.post(f"/api/feeds/{fb}/import-preview", json={"directory": str(tmp_path / "anywhere")}).status_code == 403
    assert b.post(f"/api/feeds/{fb}/import-preview", json={"directory": str(root / "users" / "carol")}).status_code == 403
    assert b.post(f"/api/feeds/{fb}/import-preview", json={"directory": str(root)}).status_code == 403
    # The admin browses the server but never another account's sandbox.
    assert a.post(f"/api/feeds/{fa}/import-preview", json={"directory": str(tmp_path / "anywhere")}).status_code == 200
    assert a.post(f"/api/feeds/{fa}/import-preview", json={"directory": str(root / "users" / "bob" / "inbox")}).status_code == 403
    assert a.post(f"/api/feeds/{fa}/import-stage", json={"items": [{"path": str(root / "users" / "carol" / "x.mp3")}]}).status_code == 403
    listing = a.get("/api/system/browse-dirs", params={"path": str(root)}).json()
    assert "users" not in [e["name"] for e in listing["entries"]]
    bob_listing = b.get("/api/system/browse-dirs").json()
    assert bob_listing["parent"] is None and [e["name"] for e in bob_listing["entries"]] == ["inbox"]


def test_startup_scan_scans_each_root_for_its_owner(sandbox):
    from app.startup_scan import scan_orphan_folders
    root = sandbox["root"]
    (root / "Found Admin" / "2020").mkdir(parents=True)
    (root / "Found Admin" / "2020" / "a.mp3").write_bytes(b"x")
    (root / "users" / "bob" / "Found Bob").mkdir(parents=True)
    (root / "users" / "bob" / "Found Bob" / "b.mp3").write_bytes(b"x")
    db = _session()
    try:
        created = scan_orphan_folders(db)
        owners = {f.title: f.owner_id for f in db.query(Feed).all()}
    finally:
        db.close()
    assert created == 2
    assert owners == {"Found Admin": admin_id(), "Found Bob": sandbox["bob_id"]}


def test_opml_export_per_root_and_purge_guard(sandbox, monkeypatch):
    from app.scheduler import _export_opml_to_disk
    from app.paths import purge_user_library_files
    import app.scheduler as S
    monkeypatch.setattr(S, "mark_opml_start", lambda: None, raising=False)
    a, b, root = sandbox["a"], sandbox["b"], sandbox["root"]
    make_feed_for(a, "Admin Show"); make_feed_for(b, "Bob Show")
    db = _session()
    try:
        for f in db.query(Feed).all():
            f.active = True
        db.commit()
    finally:
        db.close()
    _export_opml_to_disk()
    assert "Admin Show" in (root / "castcharm-export.opml").read_text()
    assert "Bob Show" in (root / "users" / "bob" / "castcharm-export.opml").read_text()
    assert "Bob Show" not in (root / "castcharm-export.opml").read_text()
    db = _session()
    try:
        from app.models import User
        admin = db.get(User, admin_id()); bob = db.get(User, sandbox["bob_id"])
        with pytest.raises(RuntimeError):
            purge_user_library_files(admin, db)          # never the library root
        files, _ = purge_user_library_files(bob, db)
        assert files == 1 and not (root / "users" / "bob").exists() and (root / "castcharm-export.opml").exists()
    finally:
        db.close()


def test_username_rules():
    from app.users import validate_username
    for bad in ["ab", "a b", "../x", "users", "CON", "com1.x", "name.", ".name", "a" * 33, "ryän", "x..y"]:
        with pytest.raises(ValueError):
            validate_username(bad)
    assert validate_username("Ryan_B.2") == "Ryan_B.2"


@pytest.mark.parametrize("declared,served", [
    ("text/html", "audio/mpeg"), ("text/javascript", "audio/mpeg"), ("image/svg+xml", "audio/mpeg"),
    (None, "audio/mpeg"), ("audio/mp4; codecs=mp4a", "audio/mp4"), ("video/mp4", "video/mp4"),
])
def test_a_feed_cannot_choose_how_its_file_is_rendered(sandbox, declared, served):
    """A downloaded file is served as audio or video only, sandboxed, never as
    a page or script the browser would run with the viewer's session."""
    a, root = sandbox["a"], sandbox["root"]
    fid = make_feed_for(a, "Show")["id"]
    eid = _episode_with_file(fid, root / "Show" / "ep.mp3")
    db = _session()
    db.get(Episode, eid).enclosure_type = declared; db.commit(); db.close()
    r = a.get(f"/api/episodes/{eid}/stream")
    assert r.headers["content-type"].split(";")[0] == served
    assert r.headers["content-security-policy"].startswith("sandbox")
    r = a.get(f"/api/episodes/{eid}/file")
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["content-disposition"].startswith("attachment")
    assert r.headers["content-security-policy"].startswith("sandbox")


def test_a_download_stays_within_size_space_and_time(tmp_path, monkeypatch):
    """A podcast host decides how much it sends; one download must not be able
    to fill the disk every account shares, or hold a download slot forever."""
    import time
    import app.downloader as D
    monkeypatch.setattr(D, "MAX_DOWNLOAD_BYTES", 10 * D._MB)
    now = time.monotonic()
    D._check_download_limits(0, 5 * D._MB, str(tmp_path), now)                 # fine
    with pytest.raises(ValueError, match="larger than"):
        D._check_download_limits(0, 11 * D._MB, str(tmp_path), now)            # announced too big
    with pytest.raises(ValueError, match="larger than"):
        D._check_download_limits(11 * D._MB, None, str(tmp_path), now)         # turned out too big
    with pytest.raises(ValueError, match="6 hours"):
        D._check_download_limits(D.CHUNK_SIZE, None, str(tmp_path), now - D.DOWNLOAD_DEADLINE - 1)
    import shutil
    free = shutil.disk_usage(tmp_path).free
    monkeypatch.setattr(D, "MIN_FREE_BYTES", free + D._MB)
    with pytest.raises(ValueError, match="disk space"):
        D._check_download_limits(0, None, str(tmp_path), now)


def test_links_in_a_users_folder_lead_nowhere(sandbox, tmp_path):
    """Someone who can put files in their own folder (a share, a sync tool)
    can put links there too. The server must not write, delete or import
    through them into anybody else's files."""
    from app.importer import _collect_audio_files
    from app.paths import open_for_writing
    a, b, root, _bob_id = sandbox["a"], sandbox["b"], sandbox["root"], sandbox["bob_id"]
    secret = root / "Admin Show" / "ep.mp3"
    _episode_with_file(make_feed_for(a, "Admin Show")["id"], secret)
    bob_root = root / "users" / "bob"
    bob_root.mkdir(parents=True, exist_ok=True)

    # A podcast folder that is really a link to the admin's.
    fid = make_feed_for(b, "Linked")["id"]
    import shutil
    shutil.rmtree(bob_root / "Linked", ignore_errors=True)
    (bob_root / "Linked").symlink_to(root / "Admin Show")
    b.put(f"/api/feeds/{fid}", json={"keep_latest": 3})             # writes castcharm.json, normally
    assert not (root / "Admin Show" / "castcharm.json").exists()
    assert b.delete(f"/api/feeds/{fid}/cover").status_code in (200, 204)
    assert secret.exists()

    # A link where the server writes a file.
    target = tmp_path / "outside.txt"; target.write_text("keep")
    (bob_root / "note.txt").symlink_to(target)
    with pytest.raises(OSError):
        open_for_writing(str(bob_root / "note.txt"))
    assert target.read_text() == "keep"

    # A linked audio file in the folder being imported.
    (bob_root / "imports").mkdir()
    (bob_root / "imports" / "stolen.mp3").symlink_to(secret)
    assert _collect_audio_files(str(bob_root / "imports")) == []


def test_deleting_one_podcast_spares_another_in_the_same_folder(sandbox):
    a, root = sandbox["a"], sandbox["root"]
    one = make_feed_for(a, "Same")["id"]
    db = _session()
    two = Feed(owner_id=admin_id(), url="manual:two", title="Same"); db.add(two); db.commit(); two_id = two.id; db.close()
    _episode_with_file(one, root / "Same" / "one.mp3", "one")
    _episode_with_file(two_id, root / "Same" / "two.mp3", "two")
    assert a.delete(f"/api/feeds/{one}?delete_files=true").status_code == 204
    assert not (root / "Same" / "one.mp3").exists()
    assert (root / "Same" / "two.mp3").exists()
