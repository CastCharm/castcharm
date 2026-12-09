"""A changed download link is an "[edited]" re-upload only when the file
itself changed. Private feeds re-sign their links on every fetch (#110)."""
import feedparser
import pytest

import app.rss_parser as rp
from app.models import Episode, Feed
from app.rss_parser import sync_feed_episodes
from tests.conftest import admin_id
from tests.helpers import session


def _rss(url, length=None):
    size = f' length="{length}"' if length else ""
    return f"""<?xml version="1.0"?><rss version="2.0"><channel><title>Private</title>
    <item><title>One</title><guid>ep-1</guid>
    <enclosure url="{url}" type="audio/mpeg"{size}/></item></channel></rss>"""


@pytest.fixture
def feed(client, monkeypatch):
    served = {}
    monkeypatch.setattr(rp, "_parse_remote", lambda src, *a, **k: (feedparser.parse(served["xml"]), False))
    db = session()
    f = Feed(owner_id=admin_id(), title="Private", url="https://x.test/feed.xml", auto_download_new=False)
    db.add(f); db.commit()

    def sync(url, length=None):
        served["xml"] = _rss(url, length)
        sync_feed_episodes(f, db)
        db.commit()
        return sorted(db.query(Episode).filter(Episode.feed_id == f.id).all(), key=lambda e: e.id)

    yield f, db, sync
    db.close()


@pytest.mark.parametrize("urls, length", [
    (["https://cdn.test/ep1.mp3?token=a", "https://cdn.test/ep1.mp3?token=b", "https://cdn.test/ep1.mp3?token=c"], 5000),
    (["https://cdn.test/s/aaa/ep1.mp3", "https://cdn.test/s/bbb/ep1.mp3", "https://cdn.test/s/ccc/ep1.mp3"], 5000),
    (["https://cdn.test/ep1.mp3?token=a", "https://cdn.test/ep1.mp3?token=b", "https://cdn.test/ep1.mp3?token=c"], None),
], ids=["token-in-query", "token-in-path", "query-without-size"])
def test_a_rotating_link_is_the_same_episode(feed, urls, length):
    _, _, sync = feed
    for url in urls:
        eps = sync(url, length)
    assert len(eps) == 1 and "[edited]" not in eps[0].title
    assert eps[0].enclosure_url == urls[-1]          # kept fresh for the next download


def test_a_real_reupload_is_one_edit_even_as_its_link_rotates(feed):
    _, _, sync = feed
    sync("https://cdn.test/ep1.mp3?token=a", 5000)
    eps = sync("https://cdn.test/ep1-v2.mp3?token=b", 6000)
    assert [e.title for e in eps] == ["One", "One [edited]"]
    eps = sync("https://cdn.test/ep1-v2.mp3?token=c", 6000)
    assert [e.title for e in eps] == ["One", "One [edited]"]
    assert eps[1].enclosure_url.endswith("token=c")


def test_copies_made_by_rotation_are_cleared_unless_downloaded(feed, tmp_path):
    f, db, sync = feed
    sync("https://cdn.test/ep1.mp3?token=a", 5000)
    kept_file = tmp_path / "copy.mp3"; kept_file.write_bytes(b"x")

    def copy(tag, status, length=5000, **kw):
        db.add(Episode(feed_id=f.id, guid=f"ep-1--edit-{tag}", title="One [edited]", status=status,
                       enclosure_url=f"https://cdn.test/{tag}.mp3", enclosure_length=length, **kw))
    copy("pending", "pending")
    copy("queued", "queued")
    copy("downloaded", "downloaded", file_path=str(kept_file))
    copy("genuine", "pending", length=6000)
    db.commit()

    eps = sync("https://cdn.test/ep1.mp3?token=z", 5000)
    assert sorted(e.guid for e in eps) == ["ep-1", "ep-1--edit-downloaded", "ep-1--edit-genuine"]
    assert eps[0].enclosure_url.endswith("token=z")  # the original's link is kept fresh too
    assert kept_file.exists()
