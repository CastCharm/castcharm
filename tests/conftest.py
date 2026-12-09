"""Shared fixtures: an isolated SQLite database and tiny tagged MP3 files."""
import os
import sys
from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.database import Base  # noqa: E402
from app import models  # noqa: E402,F401
from app.models import Episode, Feed, GlobalSettings, User, UserSettings  # noqa: E402

@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """Tests never touch the network. Host names under the reserved test
    domains (.test, .example, example.com) resolve to one public address, so
    the SSRF guard treats them as an ordinary internet host; any other name
    fails to resolve, and any outbound connection fails, loudly."""
    import ipaddress
    import socket

    real_getaddrinfo = socket.getaddrinfo

    def getaddrinfo(host, port, *args, **kwargs):
        name = (host or "").strip("[]").lower()
        try:
            ipaddress.ip_address(name)
            return real_getaddrinfo(host, port, *args, **kwargs)   # a literal: no lookup
        except ValueError:
            pass
        if name.endswith((".test", ".example", "example.com")):
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.215.14", port or 0))]
        raise socket.gaierror(f"network disabled in tests (lookup of {host!r})")

    def connect(self, address):
        raise OSError(f"network disabled in tests (connect to {address!r})")

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect)


# The root admin every library belongs to in the ORM-only fixtures (the real
# app bootstraps it in the migration; see app/database.py).
ADMIN_ID = 1


@pytest.fixture()
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False)
    s = Session()
    gs = GlobalSettings()
    gs.download_path = str(tmp_path / "downloads")
    s.add(gs)
    s.add(User(id=ADMIN_ID, username="admin", role="admin", storage_root="",
               can_create_api_keys=True, can_import=True))
    s.add(UserSettings(user_id=ADMIN_ID))
    s.commit()
    try:
        yield s
    finally:
        s.close()
        engine.dispose()


@pytest.fixture()
def feed(db):
    f = Feed(owner_id=ADMIN_ID, title="The Long Show", url="manual:test", filename_date_prefix=True,
             filename_episode_number=True, organize_by_year=True)
    db.add(f)
    db.commit()
    return f


def add_episode(db, feed, *, title, number=None, date=None, guid=None, duration=None, seq=None):
    ep = Episode(feed_id=feed.id, title=title, guid=guid or f"guid-{title}",
                 episode_number=number, published_at=date, duration=duration, seq_number=seq)
    db.add(ep)
    db.commit()
    return ep


# One MPEG-1 Layer III frame: 128 kbps, 44.1 kHz, no padding → 417 bytes.
_FRAME = b"\xff\xfb\x90\x00" + b"\x00" * 413


def make_mp3(path, *, title=None, tracknumber=None, date=None, artist=None, frames=40):
    """Write a small but real MP3 (mutagen can read its length) with easy ID3 tags."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # Distinct audio payload per file so content hashes differ, as they would
    # for real recordings.
    import random
    rnd = random.Random(path)
    with open(path, "wb") as fh:
        for _ in range(frames):
            fh.write(_FRAME[:4] + bytes(rnd.getrandbits(8) for _ in range(413)))
    from mutagen.easyid3 import EasyID3
    from mutagen.id3 import ID3NoHeaderError
    try:
        tags = EasyID3(path)
    except ID3NoHeaderError:
        tags = EasyID3()
    if title:
        tags["title"] = title
    if tracknumber is not None:
        tags["tracknumber"] = str(tracknumber)
    if date:
        tags["date"] = date
    if artist:
        tags["artist"] = artist
    tags.save(path)
    return path


D = datetime


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """The real FastAPI app on a throwaway database.

    The engine is created at import time from DATABASE_URL, so instead of
    reloading modules (which would split Base from the models) we swap the
    engine and session factory wherever they were imported."""
    from sqlalchemy import create_engine, event
    from sqlalchemy.orm import sessionmaker
    import app.database as adb
    import app.main
    import app.startup_scan

    engine = create_engine(f"sqlite:///{tmp_path / 'app.db'}", connect_args={"check_same_thread": False})
    event.listen(engine, "connect", adb.set_sqlite_pragma)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    monkeypatch.setattr(adb, "engine", engine)
    monkeypatch.setattr(adb, "SessionLocal", Session)
    monkeypatch.setattr(app.main, "SessionLocal", Session)
    monkeypatch.setattr(app.startup_scan, "SessionLocal", Session)
    # The root admin's id is cached per process; every test gets a new database.
    from app.users import reset_root_admin_cache
    reset_root_admin_cache()
    import app.auth as _auth
    _auth._failure_log.clear()
    _auth._account_failures.clear()

    from fastapi.testclient import TestClient
    with TestClient(app.main.app) as c:
        yield c
    engine.dispose()
    reset_root_admin_cache()


def admin_id():
    """The root admin's id on the database behind the `client` fixture."""
    import app.database as adb
    from app.users import root_admin_id
    db = adb.SessionLocal()
    try:
        return root_admin_id(db)
    finally:
        db.close()
