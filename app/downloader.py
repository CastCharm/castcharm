"""Synchronous episode downloader with a priority-ordered work queue."""
import logging
import os
import re
import threading
import urllib.parse
import xml.dom.minidom
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Optional

import httpx

from app.limits import MAX_CONCURRENT_DOWNLOADS
from app.models import Episode, Feed, GlobalSettings
from app.utils import sanitize_filename, get_group_feed_ids
from sqlalchemy.orm import Session, joinedload
from app.paths import assert_within_owner_root, open_for_writing

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Download worker — pull-based, DB-ordered.
#
# Instead of a push queue that locks in order at submission time, the worker
# always asks the DB "what is the next queued episode, newest first?" before
# each download.  This means the processing order always matches the UI order
# (published_at DESC) regardless of when or how episodes were submitted.
#
# enqueue_download() is kept as the public API so all call-sites are unchanged;
# it now just wakes the worker rather than pushing an ID onto a queue.
# ---------------------------------------------------------------------------

_wake_event: threading.Event = threading.Event()
_claim_lock = threading.Lock()       # serialize DB claim so two workers don't grab the same ep
_workers: list[threading.Thread] = []
_workers_lock = threading.Lock()
_cached_max_concurrent: int | None = None

# In-memory progress cache — updated on every chunk, no DB write needed.
# Keyed by episode_id; values are 0-100 integers.
_active_progress: dict[int, int] = {}
_active_progress_lock = threading.Lock()


def _get_max_concurrent() -> int:
    """Read max_concurrent_downloads from GlobalSettings (cached per process)."""
    global _cached_max_concurrent
    if _cached_max_concurrent is not None:
        return _cached_max_concurrent
    try:
        from app.database import SessionLocal
        db = SessionLocal()
        try:
            gs = db.query(GlobalSettings).first()
            val = (gs.max_concurrent_downloads if gs else None) or 2
            # Clamped both ways. The upper bound matters on the read path and not
            # just at the settings endpoint: a row written before the ceiling
            # existed can hold any number, and this is what turns it into threads.
            _cached_max_concurrent = min(MAX_CONCURRENT_DOWNLOADS, max(1, int(val)))
        finally:
            db.close()
    except Exception:
        _cached_max_concurrent = 2
    return _cached_max_concurrent


def _is_within_download_window() -> bool:
    """Check if current time falls within the configured download window.

    Returns True (allow downloads) when the window is disabled or on error.
    """
    try:
        from app.database import SessionLocal
        from zoneinfo import ZoneInfo
        db = SessionLocal()
        try:
            gs = db.query(GlobalSettings).first()
            if not gs or not gs.download_window_enabled:
                return True
            tz = ZoneInfo(gs.timezone or "UTC")
            now = datetime.now(tz)
            current = now.hour * 60 + now.minute
            sh, sm = (int(x) for x in (gs.download_window_start or "21:00").split(":"))
            eh, em = (int(x) for x in (gs.download_window_end or "06:00").split(":"))
            start = sh * 60 + sm
            end = eh * 60 + em
            if start == end:
                return True  # 0-minute window = always open
            if start < end:
                return start <= current < end
            else:
                # Overnight window (e.g. 21:00–06:00)
                return current >= start or current < end
        finally:
            db.close()
    except Exception:
        return True


def _claim_next() -> int | None:
    """Atomically find the next queued episode and mark it 'downloading'.

    Uses a lock so that multiple worker threads can't claim the same episode.
    Returns the episode id, or None if nothing is queued.
    """
    if not _is_within_download_window():
        return None
    from app.database import SessionLocal
    with _claim_lock:
        db = SessionLocal()
        try:
            # Fair across accounts: of the owners with something queued, take
            # the one with the fewest downloads in flight (ties: the one who
            # has waited longest), then that owner's oldest queued episode. One
            # account's "download all" no longer holds everyone else's single
            # download behind it.
            from sqlalchemy import func as _f
            from app.models import Feed
            inflight = dict(
                db.query(Feed.owner_id, _f.count(Episode.id))
                .join(Episode, Episode.feed_id == Feed.id)
                .filter(Episode.status == "downloading").group_by(Feed.owner_id).all()
            )
            waiting = (
                db.query(Feed.owner_id, _f.min(Episode.queued_at))
                .join(Episode, Episode.feed_id == Feed.id)
                .filter(Episode.status == "queued").group_by(Feed.owner_id).all()
            )
            if not waiting:
                return None
            owner = min(waiting, key=lambda r: (inflight.get(r[0], 0), r[1] or datetime.min))[0]
            ep = (
                db.query(Episode)
                .join(Feed, Feed.id == Episode.feed_id)
                .filter(Episode.status == "queued", Feed.owner_id == owner)
                .order_by(Episode.queued_at.asc().nullslast(), Episode.id.asc())
                .first()
            )
            if ep is None:
                return None
            ep.status = "downloading"
            db.commit()
            return ep.id
        except Exception:
            db.rollback()
            return None
        finally:
            db.close()


def _worker_loop() -> None:
    from app.database import SessionLocal
    while True:
        # Block until woken by enqueue_download() or the 30-s safety timeout.
        _wake_event.wait(timeout=30)
        _wake_event.clear()
        # Workers drain the queue internally (inner loop below) so we don't
        # need to re-set the event here.  If new episodes are enqueued while
        # workers are busy, the event will be set again and caught on the next
        # outer-loop iteration.

        # Drain queued episodes: claim one, download it, repeat.
        while True:
            episode_id = _claim_next()
            if episode_id is None:
                break  # nothing left — go back to waiting

            db = SessionLocal()
            try:
                download_episode(episode_id, db)
            except Exception as exc:
                log.error("Download worker: unhandled error for episode %d: %s", episode_id, exc)
                try:
                    ep = db.query(Episode).filter(
                        Episode.id == episode_id,
                        Episode.status.in_(["queued", "downloading"]),
                    ).first()
                    if ep:
                        ep.status = "failed"
                        ep.error_message = f"Unexpected error: {exc}"
                        db.commit()
                except Exception:
                    pass
            finally:
                with _active_progress_lock:
                    _active_progress.pop(episode_id, None)
                db.close()


def _ensure_workers() -> None:
    """Maintain a pool of worker threads sized to max_concurrent_downloads."""
    global _workers
    target = _get_max_concurrent()
    with _workers_lock:
        # Prune dead threads
        _workers = [t for t in _workers if t.is_alive()]
        while len(_workers) < target:
            t = threading.Thread(
                target=_worker_loop, daemon=True,
                name=f"download-worker-{len(_workers) + 1}",
            )
            t.start()
            _workers.append(t)



def enqueue_download(episode_id: int) -> None:
    """Wake the download workers.  They will claim the next episode from the DB in
    priority order (newest published_at first), so submission order no longer
    determines download order.

    Also clears any stale cancel signal for this ID.  _cancelled_ids is a
    process-lifetime set — cancel endpoints that reset queued-state episodes
    straight to pending never go through the worker, so their IDs accumulate
    in the set forever.  After a feed delete + re-add, SQLite's ROWID reuse
    can hand those IDs to completely unrelated new episodes; without this
    discard, their first queue attempt would be instantly cancelled.
    """
    _cancelled_ids.discard(episode_id)
    _ensure_workers()
    _wake_event.set()


def auto_download_new_episodes(feed, new_ids: list[int], db) -> None:
    """Queue and enqueue newly discovered episodes if auto-download is enabled
    for the feed (its own setting, else its owner's default)."""
    from app.models import Episode
    auto_dl = feed.auto_download_new
    if auto_dl is None:
        auto_dl = _get_effective_settings(feed, db).auto_download_new
    if not auto_dl:
        return
    now = datetime.utcnow()
    episodes = (
        db.query(Episode)
        .filter(Episode.id.in_(new_ids), Episode.status == "pending")
        .all()
    )
    for ep in episodes:
        ep.status = "queued"
        ep.queued_at = now
    db.commit()
    for ep in episodes:
        enqueue_download(ep.id)


def get_active_progress() -> dict[int, int]:
    """Return a snapshot of in-memory download progress (episode_id -> 0-100)."""
    with _active_progress_lock:
        return dict(_active_progress)


# ---------------------------------------------------------------------------
# Cancellation
# ---------------------------------------------------------------------------

# Episode IDs that have been cancelled mid-download. The downloader checks this
# set in the chunk loop and aborts cleanly when its episode ID appears here.
_cancelled_ids: set[int] = set()


def request_cancel(episode_id: int) -> None:
    """Signal that an in-progress download should be aborted."""
    _cancelled_ids.add(episode_id)


class _CancelledError(Exception):
    """Raised internally when a download is cancelled by request_cancel()."""


CHUNK_SIZE = 64 * 1024  # 64 KB
CONNECT_TIMEOUT = 15
READ_TIMEOUT = 120

# A podcast host decides how much it sends, and every account shares one disk.
# So one download may not exceed CASTCHARM_MAX_DOWNLOAD_MB, may not take the
# disk below CASTCHARM_MIN_FREE_MB, and may not hold a download slot past
# DOWNLOAD_DEADLINE however slowly the bytes arrive.
_MB = 1024 * 1024
MAX_DOWNLOAD_BYTES = int(os.environ.get("CASTCHARM_MAX_DOWNLOAD_MB", "4096")) * _MB
MIN_FREE_BYTES = int(os.environ.get("CASTCHARM_MIN_FREE_MB", "1024")) * _MB
DOWNLOAD_DEADLINE = 6 * 3600   # seconds
_SPACE_CHECK_EVERY = 16 * _MB


def _check_download_limits(received: int, expected: Optional[int], folder: str, started: float) -> None:
    """Raise ValueError when a download in progress breaks one of the limits
    above. *expected* (the Content-Length) is checked before the first byte."""
    import shutil
    import time
    size = max(received, expected or 0)
    if size > MAX_DOWNLOAD_BYTES:
        raise ValueError(f"Episode is larger than the {MAX_DOWNLOAD_BYTES // _MB} MB limit (CASTCHARM_MAX_DOWNLOAD_MB)")
    if received == 0 or received % _SPACE_CHECK_EVERY < CHUNK_SIZE:
        os.makedirs(folder, exist_ok=True)
        if shutil.disk_usage(folder).free - max(0, (expected or 0) - received) < MIN_FREE_BYTES:
            raise ValueError(f"Not enough disk space: keeping {MIN_FREE_BYTES // _MB} MB free (CASTCHARM_MIN_FREE_MB)")
    if time.monotonic() - started > DOWNLOAD_DEADLINE:
        raise ValueError("Download took longer than 6 hours and was stopped")


def _get_effective_settings(feed: Feed, db: Session):
    """The settings that govern *feed*: the instance-wide row merged with its
    OWNER's per-user settings (naming, year folders, XML, ID3 mapping,
    auto-download, cleanup), with download_path already inside the owner's
    sandbox. Memoised per session and owner (see app.users.effective_settings),
    because this runs for every feed and episode a request touches."""
    from app.users import effective_settings
    return effective_settings(feed, db)


def _effective(feed_val, global_val, default=None):
    """Return feed-level override if set, otherwise global, otherwise default."""
    if feed_val is not None:
        return feed_val
    if global_val is not None:
        return global_val
    return default


_sanitize_filename = sanitize_filename  # alias for modules that import from here


def _guess_extension(content_type: Optional[str], url: str) -> str:
    """Guess file extension from MIME type or URL."""
    mime_map = {
        "audio/mpeg": ".mp3",
        "audio/mp3": ".mp3",
        "audio/mp4": ".m4a",
        "audio/m4a": ".m4a",
        "audio/aac": ".aac",
        "audio/ogg": ".ogg",
        "audio/vorbis": ".ogg",
        "audio/flac": ".flac",
        "audio/wav": ".wav",
        "audio/x-wav": ".wav",
        "video/mp4": ".mp4",
        "video/quicktime": ".mov",
    }
    if content_type:
        base_mime = content_type.split(";")[0].strip().lower()
        ext = mime_map.get(base_mime)
        if ext:
            return ext

    # Fall back to URL path extension
    parsed = urllib.parse.urlparse(url)
    path = parsed.path.split("?")[0]
    _, ext = os.path.splitext(path)
    if ext.lower() in mime_map.values():
        return ext.lower()

    return ".mp3"  # safe default for podcasts


def get_podcast_folder(feed: Feed, db: Session) -> str:
    """Return the download folder for a podcast (primary or supplementary feed):
    inside its owner's sandbox, named after the podcast. One computation for
    every caller — see app.paths."""
    from app.paths import podcast_folder
    return podcast_folder(feed, db)


def _local_pub_date(dt, tz_name: str):
    """Convert a naive UTC datetime to the configured timezone for date formatting."""
    from datetime import timezone as _utctz
    from zoneinfo import ZoneInfo
    try:
        return dt.replace(tzinfo=_utctz.utc).astimezone(ZoneInfo(tz_name))
    except Exception:
        return dt


def build_filename_stem(
    episode: Episode,
    date_prefix: bool,
    episode_number_prefix: bool,
    total_episodes: int = 0,
    timezone: str = "UTC",
) -> str:
    """Pure name builder: ``YYYY-MM-DD - ### - title`` with each present part
    joined by " - ".  No filesystem access, no collision handling — used by the
    importer's dry-run preview as well as by _build_file_path below."""
    import math
    episode_title = sanitize_filename(episode.title or "Untitled Episode")
    parts = []
    if date_prefix and episode.published_at:
        pub = _local_pub_date(episode.published_at, timezone)
        parts.append(pub.strftime("%Y-%m-%d"))
    if episode_number_prefix and episode.seq_number is not None:
        pad = max(3, math.ceil(math.log10(total_episodes + 1))) if total_episodes > 0 else 3
        parts.append(str(episode.seq_number).zfill(pad))
    parts.append(episode_title)
    return " - ".join(parts)


def build_expected_basename(
    episode: Episode,
    date_prefix: bool,
    episode_number_prefix: bool,
    content_type: Optional[str],
    url: str,
    total_episodes: int = 0,
    timezone: str = "UTC",
) -> str:
    """Expected final filename (basename only) for *episode*.  Pure — safe to
    call from a preview that must not touch the filesystem."""
    return build_filename_stem(episode, date_prefix, episode_number_prefix,
                               total_episodes, timezone) + _guess_extension(content_type, url)


def _build_file_path(
    episode: Episode,
    folder_name: str,
    base_dir: str,
    date_prefix: bool,
    episode_number_prefix: bool,
    organize_by_year: bool,
    content_type: Optional[str],
    url: str,
    total_episodes: int = 0,
    timezone: str = "UTC",
) -> str:
    """Construct the target file path for an episode download.

    Creates the directory and resolves name collisions, so this is only for a
    real download/copy.  Previews use build_expected_basename instead.
    """
    filename_stem = build_filename_stem(episode, date_prefix, episode_number_prefix,
                                        total_episodes, timezone)
    ext = _guess_extension(content_type, url)
    filename = filename_stem + ext

    # Build directory
    dir_parts = [base_dir, folder_name]
    if organize_by_year and episode.published_at:
        pub = _local_pub_date(episode.published_at, timezone)
        dir_parts.append(str(pub.year))

    directory = os.path.join(*dir_parts)
    os.makedirs(directory, exist_ok=True)

    # Handle name collisions
    target = os.path.join(directory, filename)
    counter = 1
    while os.path.exists(target):
        target = os.path.join(directory, f"{filename_stem} ({counter}){ext}")
        counter += 1

    return target


AUDIO_EXTENSIONS = {".mp3", ".m4a", ".aac", ".ogg", ".flac", ".wav", ".mp4", ".opus", ".wma"}


COVER_FILENAME = "cover.jpg"

# Records the URL a cover.jpg was fetched from. Its ABSENCE beside an existing
# cover means a person put that file there — through upload_feed_cover, or by
# dropping it into the folder — so a refresh must leave it alone. Its presence
# means we fetched it, and may replace it when the podcast's artwork moves.
COVER_SOURCE_FILENAME = ".cover-source"


def read_cover_source(folder: str) -> Optional[str]:
    """The URL this folder's cover was fetched from, or None if user-supplied."""
    try:
        with open(os.path.join(folder, COVER_SOURCE_FILENAME), encoding="utf-8") as f:
            return f.read().strip() or None
    except Exception:
        return None


def clear_cover_source(folder: str) -> None:
    """Mark this folder's cover as user-owned, so refreshes never overwrite it."""
    try:
        os.remove(os.path.join(folder, COVER_SOURCE_FILENAME))
    except FileNotFoundError:
        pass
    except Exception as exc:
        log.warning("Could not clear cover source marker in %s: %s", folder, exc)


def ensure_feed_cover(feed, folder: str, db=None) -> bool:
    """
    Make sure this feed's artwork is on disk. Returns True if a file was written.

    Artwork used to reach the disk only as a side effect of downloading an
    episode, so a feed nobody had downloaded from served its RSS artwork URL
    straight to the browser. That made every client fetch art from the podcast
    host directly — disclosing the user's IP address and their browsing times to
    a third party on every render of the feed list, and leaving the page reliant
    on that host being reachable. Anything an http:// URL simply failed to load
    at all, because the page's CSP allows https only.
    """
    art_url = feed.custom_image_url or feed.image_url
    if not art_url:
        return False
    from app.netfetch import art_policy
    allow_private = art_policy(feed, db, custom=bool(feed.custom_image_url)) if db is not None else False

    cover_path = os.path.join(folder, COVER_FILENAME)
    if os.path.exists(cover_path):
        source = read_cover_source(folder)
        if source is None or source == art_url:
            # User-supplied, or already the artwork we would fetch.
            return False

    # Fetched to one side and moved into place only on success, so a host that
    # is down or has pulled the image leaves the existing cover untouched
    # rather than trading it for nothing.
    tmp_path = cover_path + ".tmp"
    try:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
    except Exception:
        pass

    _download_image(art_url, tmp_path, allow_private)
    if not os.path.exists(tmp_path):
        return False

    try:
        os.replace(tmp_path, cover_path)
        with open_for_writing(os.path.join(folder, COVER_SOURCE_FILENAME), "w", encoding="utf-8") as f:
            f.write(art_url)
    except Exception as exc:
        log.warning("Could not store cover for feed %s: %s", getattr(feed, "id", "?"), exc)
        return False

    log.info("Fetched cover art for '%s' from %s", getattr(feed, "title", "") or "?", art_url)
    return True


def _download_image(url: str, dest_path: str, allow_private: bool = False) -> None:
    """Download an image from *url* to *dest_path*. Skips if file already exists."""
    from urllib.parse import urlparse
    if not url or os.path.exists(dest_path):
        return
    if urlparse(url).scheme not in ("http", "https"):
        log.warning("Skipping image download with non-http(s) URL: %s", url)
        return
    # Guarded fetch (host rule, 10 MB cap) and the body must decode as an
    # image, so whatever a URL really points at, only a picture ever lands in
    # a cover file that is later served back to everyone who can see the feed.
    # The browser-shaped User-Agent is deliberate: the server is the only thing
    # that fetches artwork, and some hosts refuse "CastCharm/1.0".
    from app.netfetch import fetch_image_bytes
    data = fetch_image_bytes(url, allow_private=allow_private)
    if not data:
        return
    try:
        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
        with open_for_writing(dest_path, "wb") as f:
            f.write(data)
    except Exception as e:
        log.warning("Could not store image %s: %s", url, e)


def _normalize_title(title: str) -> str:
    """Lowercase, strip punctuation/whitespace for fuzzy filename matching."""
    import unicodedata
    title = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    title = re.sub(r"[^a-z0-9 ]", " ", title.lower())
    return re.sub(r"\s+", " ", title).strip()


def scan_existing_files(podcast_folder: str, episodes: list, db: Session) -> int:
    """Match audio files already in *podcast_folder* to undownloaded episodes.

    Walks the folder tree looking for audio files, then compares each file's
    stem against episode titles.  If a confident match is found the episode is
    marked as *downloaded* with the correct ``file_path``.  Returns the number
    of episodes matched.
    """
    if not os.path.isdir(podcast_folder):
        return 0

    # Gather every audio file under the folder
    audio_files: list[str] = []
    for root, _dirs, files in os.walk(podcast_folder):
        for fname in files:
            if os.path.splitext(fname)[1].lower() in AUDIO_EXTENSIONS:
                audio_files.append(os.path.join(root, fname))

    if not audio_files:
        return 0

    # Build index: normalised stem → full path
    file_index: dict[str, str] = {}
    for fpath in audio_files:
        stem = _normalize_title(os.path.splitext(os.path.basename(fpath))[0])
        file_index[stem] = fpath

    matched = 0
    for ep in episodes:
        if ep.status == "downloaded" and ep.file_path and os.path.exists(ep.file_path):
            continue  # already linked to a real file

        if not ep.title:
            continue

        ep_norm = _normalize_title(ep.title)
        if not ep_norm:
            continue

        best_path: Optional[str] = None
        # Exact stem match first
        if ep_norm in file_index:
            best_path = file_index[ep_norm]
        else:
            # Substring match: episode title appears inside file stem
            for stem, fpath in file_index.items():
                if ep_norm in stem and len(ep_norm) >= 8:
                    best_path = fpath
                    break

        if best_path and os.path.exists(best_path):
            ep.file_path = best_path
            ep.file_size = os.path.getsize(best_path)
            ep.status = "downloaded"
            ep.download_progress = 100
            if not ep.download_date:
                ep.download_date = datetime.utcnow()
            matched += 1
            log.info("Matched existing file for episode %d: %s", ep.id, best_path)

    if matched:
        db.flush()

    return matched


def _write_xml_sidecar(file_path: str, episode: Episode, feed: Feed) -> None:
    """Write an XML metadata sidecar file adjacent to the audio file."""
    root = ET.Element("episode")

    def _sub(parent, tag, text):
        if text is not None:
            el = ET.SubElement(parent, tag)
            el.text = str(text)

    _sub(root, "title", episode.title)
    _sub(root, "guid", episode.guid)
    _sub(root, "link", episode.link)
    _sub(root, "enclosureUrl", episode.enclosure_url)
    _sub(root, "enclosureType", episode.enclosure_type)
    _sub(root, "enclosureLength", episode.enclosure_length)
    _sub(root, "published", episode.published_at.isoformat() if episode.published_at else None)
    _sub(root, "duration", episode.duration)
    _sub(root, "episodeNumber", episode.episode_number)
    _sub(root, "seasonNumber", episode.season_number)
    _sub(root, "author", episode.author)
    _sub(root, "imageUrl", episode.episode_image_url)
    _sub(root, "description", episode.description)

    podcast_el = ET.SubElement(root, "podcast")
    _sub(podcast_el, "title", feed.title)
    _sub(podcast_el, "author", feed.author)
    _sub(podcast_el, "feedUrl", feed.url)
    _sub(podcast_el, "websiteUrl", feed.website_url)
    _sub(podcast_el, "imageUrl", feed.image_url)
    _sub(podcast_el, "category", feed.category)
    _sub(podcast_el, "language", feed.language)

    rough = ET.tostring(root, encoding="unicode")
    pretty = xml.dom.minidom.parseString(rough).toprettyxml(indent="  ")
    # Remove the redundant XML declaration added by toprettyxml
    lines = pretty.split("\n")
    if lines[0].startswith("<?xml"):
        lines = lines[1:]
    xml_content = '<?xml version="1.0" encoding="UTF-8"?>\n' + "\n".join(lines)

    xml_path = file_path + ".xml"
    with open_for_writing(xml_path, "w", encoding="utf-8") as f:
        f.write(xml_content)


def download_episode(episode_id: int, db: Session) -> None:
    """Download a single episode. Designed to run in a background thread."""
    episode = (
        db.query(Episode)
        .options(joinedload(Episode.feed))
        .filter(Episode.id == episode_id)
        .first()
    )
    if not episode:
        log.warning("Episode %d not found", episode_id)
        return

    # Check cancellation before doing anything — covers the window between
    # task submission and actual execution (e.g. cancel-all fired while this
    # task was waiting in the thread pool).
    if episode_id in _cancelled_ids:
        _cancelled_ids.discard(episode_id)
        episode.status = "pending"
        episode.download_progress = 0
        db.commit()
        return

    # Only proceed if the episode is still actively queued — if it was set back
    # to "pending" by a cancel, "pending" is intentionally excluded here so
    # already-spawned background tasks don't restart a cancelled download.
    if episode.status not in ("queued", "downloading"):
        return

    feed = episode.feed
    if not feed:
        episode.status = "failed"
        episode.error_message = "Feed not found"
        db.commit()
        return

    if not episode.enclosure_url:
        episode.status = "failed"
        episode.error_message = "No enclosure URL in feed entry"
        db.commit()
        return

    # File already on disk (e.g. matched from another feed) — no need to re-download.
    # Only a path inside the owner's own sandbox counts; a stale or foreign path
    # is treated as absent rather than adopted.
    from app.paths import file_belongs_to
    if episode.file_path and os.path.exists(episode.file_path) \
            and file_belongs_to(episode.file_path, feed, db):
        episode.status = "downloaded"
        episode.file_size = os.path.getsize(episode.file_path)
        episode.download_progress = 100
        if not episode.download_date:
            episode.download_date = datetime.utcnow()
        db.commit()
        log.info("Episode %d already on disk at %s, skipping download", episode_id, episode.file_path)
        return

    gs = _get_effective_settings(feed, db)

    date_prefix = _effective(feed.filename_date_prefix, gs.filename_date_prefix, True)
    episode_number_prefix = _effective(feed.filename_episode_number, gs.filename_episode_number, True)
    organize_by_year = _effective(feed.organize_by_year, gs.organize_by_year, True)
    save_xml = _effective(feed.save_xml, gs.save_xml, True)
    timezone = gs.timezone or "UTC"

    # Supplementary feeds share the primary feed's folder; the folder sits in
    # the owner's sandbox (app.paths).
    from app.sharing import primary_of
    primary = primary_of(db, feed)
    base_dir, folder_name = os.path.split(get_podcast_folder(feed, db))

    # Count total non-hidden episodes in the podcast group for zero-padding
    primary_id = primary.id if primary else feed.id
    all_ids = get_group_feed_ids(db, primary_id)
    from sqlalchemy import func as _func
    total_episodes = (
        db.query(_func.count(Episode.id))
        .filter(Episode.feed_id.in_(all_ids), Episode.hidden.is_(False))
        .scalar() or 0
    )

    episode.status = "downloading"
    episode.download_progress = 0
    episode.error_message = None
    db.commit()

    tmp_path = None
    try:
        # The enclosure URL came from the podcast host, so the "discovered"
        # rule applies: private addresses only when the feed itself is private.
        from app.netfetch import discovered_may_use_private, safe_client
        with safe_client(
            discovered_may_use_private(feed, db),
            timeout=httpx.Timeout(CONNECT_TIMEOUT, read=READ_TIMEOUT),
            headers={"User-Agent": "CastCharm/1.0"},
        ) as client:
            with client.stream("GET", episode.enclosure_url) as response:
                response.raise_for_status()

                content_type = response.headers.get("content-type", episode.enclosure_type)
                total = int(response.headers.get("content-length", 0)) or None

                target_path = _build_file_path(
                    episode, folder_name, base_dir, date_prefix, episode_number_prefix,
                    organize_by_year, content_type, episode.enclosure_url,
                    total_episodes=total_episodes,
                    timezone=timezone,
                )
                assert_within_owner_root(os.path.dirname(target_path), feed, db)   # a linked year folder
                tmp_path = target_path + ".part"

                import time
                started = time.monotonic()
                folder = os.path.dirname(target_path)
                _check_download_limits(0, total, folder, started)
                downloaded = 0
                _last_committed_progress = 0
                with open_for_writing(tmp_path, "wb") as f:
                    for chunk in response.iter_bytes(chunk_size=CHUNK_SIZE):
                        if episode_id in _cancelled_ids:
                            raise _CancelledError()
                        f.write(chunk)
                        downloaded += len(chunk)
                        _check_download_limits(downloaded, total, folder, started)
                        if total:
                            progress = min(int(downloaded / total * 100), 99)
                            # Always update the in-memory cache (cheap, no DB)
                            with _active_progress_lock:
                                _active_progress[episode_id] = progress
                            # Throttle DB writes to every 5% to reduce pressure
                            if progress - _last_committed_progress >= 5:
                                episode.download_progress = progress
                                db.commit()
                                _last_committed_progress = progress

        # Rename temp file to final name
        os.rename(tmp_path, target_path)
        tmp_path = None

        file_size = os.path.getsize(target_path)

        # Save cover art sidecars. Feed art goes through the same helper the
        # refresh path uses, so "when may we write cover.jpg" is answered in one
        # place and a download can no longer clobber a user's uploaded artwork.
        podcast_folder = os.path.join(base_dir, folder_name)
        if ensure_feed_cover(feed, podcast_folder, db):
            try:
                from app.routers.feeds import invalidate_cover_cache
                invalidate_cover_cache(podcast_folder)
            except Exception:
                pass
        ep_art_path = os.path.splitext(target_path)[0] + ".jpg"
        ep_art_url = episode.custom_image_url or episode.episode_image_url
        if ep_art_url:
            from app.netfetch import art_policy
            _download_image(ep_art_url, ep_art_path, art_policy(feed, db, custom=bool(episode.custom_image_url)))
        # Fall back to art embedded in the audio file's tags
        if not os.path.exists(ep_art_path):
            try:
                from app.id3_tagger import extract_embedded_cover
                extract_embedded_cover(target_path, ep_art_path)
            except Exception as emb_err:
                log.warning("Could not extract embedded cover for episode %d: %s", episode_id, emb_err)

        # Write XML sidecar
        if save_xml:
            try:
                _write_xml_sidecar(target_path, episode, feed)
            except Exception as xml_err:
                log.warning("Failed to write XML sidecar for episode %d: %s", episode_id, xml_err)

        # Write ID3 tags
        if feed.id3_enabled:
            mapping = feed.id3_field_mapping or gs.default_id3_mapping or {}
            if mapping:
                try:
                    from app.id3_tagger import write_id3_tags, build_episode_data, build_feed_data
                    from app.netfetch import discovered_may_use_private
                    feed_data = build_feed_data(feed)
                    # Cover art named in the mapping (feed.image / episode.image)
                    # is RSS-supplied, so the discovered rule applies.
                    feed_data["_allow_private"] = discovered_may_use_private(feed, db)
                    write_id3_tags(
                        target_path,
                        mapping,
                        build_episode_data(episode),
                        feed_data,
                    )
                except Exception as tag_err:
                    log.warning("ID3 tagging failed for episode %d: %s", episode_id, tag_err)

        episode.status = "downloaded"
        episode.file_path = target_path
        episode.file_size = file_size
        episode.download_progress = 100
        episode.download_date = datetime.utcnow()
        episode.error_message = None

        # Populate duration from the actual file (more reliable than feed metadata)
        try:
            from app.id3_tagger import read_audio_duration
            measured = read_audio_duration(target_path)
            if measured:
                episode.duration = measured
        except Exception:
            pass

        db.commit()
        log.info("Downloaded episode %d to %s", episode_id, target_path)

    except _CancelledError:
        _cancelled_ids.discard(episode_id)
        log.info("Download cancelled for episode %d", episode_id)
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        episode.status = "pending"
        episode.error_message = None
        episode.download_progress = 0
        db.commit()
    except Exception as e:
        log.error("Download failed for episode %d: %s", episode_id, e)
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        episode.status = "failed"
        episode.error_message = str(e)
        if isinstance(e, httpx.TooManyRedirects):
            episode.error_message += " (the server's limit is set by CASTCHARM_MAX_REDIRECTS)"
        episode.download_progress = 0
        db.commit()
