import logging
import os
import time
import tempfile
import uuid as _uuid
from datetime import datetime
from typing import Optional

log = logging.getLogger(__name__)
from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, Query, UploadFile, File, Form
from app.downloader import enqueue_download
from sqlalchemy import func, text, bindparam
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Feed, Episode, FeedShare, GlobalSettings, EpisodeUserState, User
from app.users import effective_settings, has_permission, CurrentUser
from app.user_state import apply_state, join_state, load_states, user_state
from app.access import (
    FeedAccess, access_for_feed, accessible_primary_feeds, accessible_primary_ids,
    feed_access, require_owner,
)
from app.limits import MAX_IDS_IN_URL, MAX_INDEX_IDS, MAX_PAGE_SIZE
from app.utils import get_group_feed_ids
from app.schemas import (
    FeedCreate, FeedUpdate, FeedOut, EpisodeOut, RSSSourceInfo,
    ImportFilesRequest, ImportPreviewRequest, ImportStageRequest,
    ManualFeedCreate,
)
from app.rss_parser import fetch_feed_metadata, sync_feed_episodes, resolve_feed_url, preview_xml_collisions
from pydantic import BaseModel as _BaseModel
from app.paths import open_for_writing

_FIELD_LABELS = {
    "episode.title": "Episode Title",
    "episode.author": "Episode Author",
    "episode.description": "Episode Description",
    "episode.published": "Episode Publication Date",
    "episode.episode_number": "Episode Number",
    "episode.season_number": "Season Number",
    "episode.duration": "Episode Duration",
    "episode.image": "Episode Cover Art",
    "feed.title": "Podcast Title",
    "feed.author": "Podcast Author",
    "feed.category": "Podcast Category",
    "feed.image": "Podcast Cover Art",
}

router = APIRouter(prefix="/api/feeds", tags=["feeds"])

# Temporary XML files staged for collision-reviewed import: temp_id → file path
# temp_id -> (tmp path, user id, feed id, created monotonic). One live preview
# per (user, feed): a new one replaces the old; anything older than the TTL is
# swept on the next preview, so an abandoned review never pins a temp file.
_pending_xml_imports: dict[str, tuple[str, int, int, float]] = {}
_PENDING_XML_TTL = 15 * 60


def _drop_pending_xml(temp_id: str) -> None:
    entry = _pending_xml_imports.pop(temp_id, None)
    if entry:
        try:
            os.unlink(entry[0])
        except Exception:
            pass


def _drop_pending_xml_path(path: str) -> None:
    try:
        os.unlink(path)
    except Exception:
        pass


def _sweep_pending_xml(user_id: int, feed_id: int) -> None:
    import time as _time
    now = _time.monotonic()
    for tid, (_path, uid, fid, created) in list(_pending_xml_imports.items()):
        if now - created > _PENDING_XML_TTL or (uid == user_id and fid == feed_id):
            _drop_pending_xml(tid)


class _CommitXmlBody(_BaseModel):
    temp_id: str
    resolutions: dict = {}


def _bulk_episode_counts(feed_ids: list[int], db: Session, user_id: int) -> dict[int, dict]:
    """Single aggregation query returning all episode counts for a set of feed IDs.

    Replaces the 9 individual COUNT queries that _feed_out previously issued per
    feed. Groups by feed_id so the caller can aggregate across primary + subs.
    The played/position columns come from the caller's own rows in
    episode_user_state (LEFT JOIN: no row means never played).
    """
    if not feed_ids:
        return {}
    stmt = text("""
        SELECT
            e.feed_id,
            COUNT(CASE WHEN e.hidden = 0                                                          THEN 1 END) AS episode_count,
            COUNT(CASE WHEN e.status = 'downloaded'           AND e.hidden = 0                    THEN 1 END) AS downloaded_count,
            COUNT(CASE WHEN e.status IN ('pending','failed')  AND e.hidden = 0 AND e.enclosure_url IS NOT NULL                    THEN 1 END) AS available_count,
            COUNT(CASE WHEN e.status IN ('pending','failed')  AND e.hidden = 0 AND e.enclosure_url IS NOT NULL
                            AND COALESCE(s.played, 0) = 0 AND COALESCE(s.play_position_seconds, 0) = 0  THEN 1 END) AS unplayed_available_count,
            COUNT(CASE WHEN e.status = 'skipped'                                                  THEN 1 END) AS skipped_count,
            COUNT(CASE WHEN e.hidden = 1                                                          THEN 1 END) AS hidden_count,
            COUNT(CASE WHEN e.status = 'downloaded'           AND e.hidden = 0 AND COALESCE(s.played, 0) = 0 THEN 1 END) AS unplayed_count,
            COUNT(CASE WHEN e.filename_outdated = 1 OR e.id3_tags_outdated = 1                    THEN 1 END) AS needs_rename_count,
            MAX  (CASE WHEN e.status = 'downloaded' THEN e.download_date END)                               AS last_download_at
        FROM episodes e
        LEFT JOIN episode_user_state s ON s.episode_id = e.id AND s.user_id = :uid
        WHERE e.feed_id IN :ids
        GROUP BY e.feed_id
    """).bindparams(bindparam("ids", expanding=True))
    rows = db.execute(stmt, {"ids": feed_ids, "uid": user_id}).fetchall()
    return {
        row.feed_id: {
            "episode_count":            row.episode_count            or 0,
            "downloaded_count":         row.downloaded_count         or 0,
            "available_count":          row.available_count          or 0,
            "unplayed_available_count": row.unplayed_available_count or 0,
            "skipped_count":            row.skipped_count            or 0,
            "hidden_count":             row.hidden_count             or 0,
            "unplayed_count":           row.unplayed_count           or 0,
            "needs_rename":             (row.needs_rename_count or 0) > 0,
            "last_download_at":         datetime.fromisoformat(row.last_download_at) if row.last_download_at else None,
        }
        for row in rows
    }


def _merge_counts(primary_id: int, sub_ids: list[int], raw: dict[int, dict]) -> dict:
    """Aggregate per-feed-id counts across a primary feed and its supplementary feeds."""
    all_ids  = [primary_id] + sub_ids
    empty    = {"episode_count": 0, "downloaded_count": 0, "available_count": 0,
                "unplayed_available_count": 0, "skipped_count": 0, "hidden_count": 0,
                "unplayed_count": 0, "needs_rename": False, "last_download_at": None}
    rows     = [raw.get(i, empty) for i in all_ids]
    primary  = raw.get(primary_id, empty)

    dates    = [r["last_download_at"] for r in rows if r["last_download_at"]]
    return {
        "episode_count":            sum(r["episode_count"]            for r in rows),
        "downloaded_count":         sum(r["downloaded_count"]         for r in rows),
        "available_count":          sum(r["available_count"]          for r in rows),
        "unplayed_available_count": sum(r["unplayed_available_count"] for r in rows),
        "skipped_count":            primary["skipped_count"],   # primary feed only (by design)
        "hidden_count":             sum(r["hidden_count"]             for r in rows),
        "unplayed_count":           sum(r["unplayed_count"]           for r in rows),
        "needs_rename":             any(r["needs_rename"]             for r in rows),
        "last_download_at":         max(dates) if dates else None,
    }


# Whether a podcast folder holds a cover.jpg, cached by folder path.
#
# This is asked once per feed every time a feed list is built — which is on
# essentially every screen — to answer a question that only changes when someone
# uploads or deletes a cover. On a normal disk that is a cheap stat; on anything
# slower it is not. Measured inside this project's container, where /downloads is
# a Windows path shared into Docker, a single os.path.exists here cost ~100 ms,
# making /api/feeds the slowest endpoint in the app by two orders of magnitude.
#
# The TTL is a backstop for covers that appear by some path that forgets to
# invalidate (a file dropped into the folder by hand, say). The explicit
# invalidation below is what keeps it correct in normal use.
_COVER_EXISTS_CACHE: dict[str, tuple[float, tuple[bool, bool]]] = {}
_COVER_CACHE_TTL = 60.0


def _local_cover_state(folder: str) -> tuple[bool, bool]:
    """
    (a cover.jpg is on disk, that cover is the user's own artwork).

    Both facts are resolved and cached together. Asking them separately would
    put a second filesystem read on the same per-feed path the cache above
    exists to keep off, undoing the measured win it was written for.
    """
    now = time.monotonic()
    cached = _COVER_EXISTS_CACHE.get(folder)
    if cached is not None and now - cached[0] < _COVER_CACHE_TTL:
        return cached[1]
    exists = os.path.exists(os.path.join(folder, "cover.jpg"))
    user_owned = False
    if exists:
        from app.downloader import read_cover_source
        user_owned = read_cover_source(folder) is None
    state = (exists, user_owned)
    _COVER_EXISTS_CACHE[folder] = (now, state)
    return state


def _has_local_cover(folder: str) -> bool:
    return _local_cover_state(folder)[0]


# Resolved artwork URL per feed id. Separate from the per-folder cache above
# because the expensive part here is get_podcast_folder(), which costs a
# settings query — and the callers include per-episode serialisation, where a
# query each would be a page-load's worth of them.
_FEED_COVER_URL_CACHE: dict[int, tuple[float, str | None]] = {}


def feed_cover_url(feed, db) -> str | None:
    """
    The artwork URL a client should be handed for this feed: this server's cover
    endpoint, the user's own custom URL, or nothing.

    Never the feed's RSS artwork URL — serving that is what had browsers fetching
    art straight from podcast hosts, disclosing the user's address and reading
    times. Returning None where we hold no cover is deliberate: the client draws
    its placeholder, which is a local, private failure. Pointing at a cover
    endpoint that would 404 is not better; it just moves the noise.
    """
    if feed.custom_image_url:
        return feed.custom_image_url
    now = time.monotonic()
    cached = _FEED_COVER_URL_CACHE.get(feed.id)
    if cached is not None and now - cached[0] < _COVER_CACHE_TTL:
        return cached[1]
    url = None
    try:
        from app.downloader import get_podcast_folder
        folder = get_podcast_folder(feed, db)
        if folder and _has_local_cover(folder):
            url = f"/api/feeds/{feed.id}/cover.jpg"
    except Exception:
        pass
    _FEED_COVER_URL_CACHE[feed.id] = (now, url)
    return url


def invalidate_cover_cache(folder: str | None = None) -> None:
    """Forget cached cover state — for one folder, or all of them."""
    if folder is None:
        _COVER_EXISTS_CACHE.clear()
    else:
        _COVER_EXISTS_CACHE.pop(folder, None)
    # The per-feed URL cache is keyed by id, so a folder-scoped invalidation
    # cannot find its entry. It is small, and a cover change is rare, so drop
    # the lot rather than leave a stale URL behind whichever way it is called.
    _FEED_COVER_URL_CACHE.clear()


def _feed_out(feed: Feed, db: Session, user: User, counts: dict | None = None,
              access: FeedAccess | None = None) -> FeedOut:
    if access is None:
        access = access_for_feed(db, user, feed)
    single = counts is None          # the feed page, as opposed to a list row
    if counts is None:
        # Single-feed path: run individual queries (add_feed, get_feed, etc.)
        sub_ids = [
            row[0]
            for row in db.query(Feed.id).filter(Feed.primary_feed_id == feed.id).all()
        ]
        raw = _bulk_episode_counts([feed.id] + sub_ids, db, user.id)
        counts = _merge_counts(feed.id, sub_ids, raw)

    data = FeedOut.model_validate(feed)
    data.owner_id = access.owner_id
    data.is_owner = access.is_owner
    data.permissions = access.permissions
    owner = db.get(User, access.owner_id)
    data.owner_username = owner.username if owner else None
    if access.is_owner and single:
        # Single-feed path (the feed page): the owner sees who it is shared with.
        from app.routers.shares import shares_for_feed
        data.shared_with = [sh.model_dump() for sh in shares_for_feed(db, access.primary.id)]
    if not access.is_owner:
        # A sharee listens; they do not learn the subscription URL (paid feeds
        # carry a token in it) or where the owner keeps their files.
        from urllib.parse import urlsplit
        parts = urlsplit(feed.url or "")
        if parts.scheme in ("http", "https") and parts.hostname:
            # hostname, not netloc: netloc would carry user:password@.
            port = f":{parts.port}" if parts.port else ""
            data.url = f"{parts.scheme}://{parts.hostname}{port}/"
        else:
            data.url = "shared:"
        data.download_path = None
        data.last_error = None      # fetch errors quote the full URL
    from app.routers.player import effective_play_order
    data.play_order = effective_play_order(feed, db, user)
    data.episode_count            = counts["episode_count"]
    data.downloaded_count         = counts["downloaded_count"]
    data.available_count          = counts["available_count"]
    data.unplayed_available_count = counts["unplayed_available_count"]
    data.skipped_count            = counts["skipped_count"]
    data.hidden_count             = counts["hidden_count"]
    data.unplayed_count           = counts["unplayed_count"]
    data.needs_rename             = counts["needs_rename"]
    data.last_download_at         = counts["last_download_at"]

    # Two questions that used to share one answer:
    #   which URL should a client load?  — ours, whenever the file is on disk.
    #   is that artwork the USER's?      — only if they set a custom URL or put
    #                                      the file there themselves.
    # Covers are now fetched for every feed, so answering the second with the
    # first would have the settings panel claim custom artwork on all of them
    # and offer to "remove" art the user never chose.
    has_custom_cover = bool(feed.custom_image_url)
    try:
        from app.downloader import get_podcast_folder
        folder = get_podcast_folder(feed, db)
        data.podcast_folder = folder if access.is_owner else None
        data.image_url = feed_cover_url(feed, db)
        if not feed.custom_image_url:
            _, user_owned = _local_cover_state(folder)
            has_custom_cover = data.image_url is not None and user_owned
    except Exception:
        pass
    data.has_custom_cover = has_custom_cover

    return data


def _check_title_conflict(title: str, db: Session, owner_id: int, exclude_id: int | None = None) -> Feed | None:
    """Return an existing primary feed OF THIS OWNER whose sanitized folder name
    matches *title*, or None. Two accounts may each have a podcast by the same
    name: their folders are in different sandboxes."""
    # Compared the way the folder is actually named, so "..." and "Unknown
    # Podcast" (both of which file under the fallback name) clash too.
    from app.paths import safe_folder_name
    target = (safe_folder_name(title) or "Unknown Podcast").lower()
    feeds = db.query(Feed).filter(Feed.primary_feed_id.is_(None), Feed.owner_id == owner_id)
    if exclude_id is not None:
        feeds = feeds.filter(Feed.id != exclude_id)
    for f in feeds:
        existing = (safe_folder_name(f.podcast_group or f.title or "") or "Unknown Podcast").lower()
        if existing == target:
            return f
    return None


def _existing_folder_conflict(
    title: str, db: Session, owner: User, feed: Feed | None = None
) -> tuple[str, int] | None:
    """Return (path, file_count) when a download folder for *title* already has files.

    Podcast folders are named after the title, so a podcast that was removed while
    its audio was kept leaves a folder that a later, unrelated podcast of the same
    name would silently adopt — inheriting its files and its cover art. Detecting it
    lets the caller ask the user instead of guessing.

    Empty directories are ignored: nothing can be inherited from them, so prompting
    would be noise.
    """
    from app.paths import owner_root_for, user_root, safe_folder_name, USERS_DIRNAME

    # The same name the folder will really get; a title that cannot name a
    # folder ("..", ".") is refused elsewhere and must never be walked here.
    folder_name = safe_folder_name(title)
    if not folder_name:
        return None
    if owner.storage_root == "" and folder_name.lower() == USERS_DIRNAME:
        folder_name = f"{folder_name} (podcast)"

    # The owner's sandbox (honouring an admin feed's download_path override).
    # Without this, a feed filed under a custom directory would be checked
    # against the wrong place — reporting a phantom clash, or missing a real one.
    base_dir = owner_root_for(feed, db) if feed is not None else user_root(owner, db.query(GlobalSettings).first())
    path = os.path.join(base_dir, folder_name)
    if not os.path.isdir(path):
        return None

    try:
        count = sum(len(files) for _root, _dirs, files in os.walk(path))
    except OSError:
        return None

    return (path, count) if count > 0 else None


@router.get("", response_model=list[FeedOut])
def list_feeds(user: CurrentUser, db: Session = Depends(get_db)):
    feeds = accessible_primary_feeds(db, user)
    if not feeds:
        return []

    primary_ids = [f.id for f in feeds]

    # Query 2: all supplementary feeds for every primary in one shot
    sub_rows = db.query(Feed.id, Feed.primary_feed_id).filter(
        Feed.primary_feed_id.in_(primary_ids)
    ).all()
    subs_by_primary: dict[int, list[int]] = {pid: [] for pid in primary_ids}
    for sub_id, pid in sub_rows:
        subs_by_primary[pid].append(sub_id)

    all_feed_ids = primary_ids + [sid for subs in subs_by_primary.values() for sid in subs]

    # Query 3: all episode counts for all feeds in one aggregation query
    raw_counts = _bulk_episode_counts(all_feed_ids, db, user.id)

    return [
        _feed_out(f, db, user, counts=_merge_counts(f.id, subs_by_primary.get(f.id, []), raw_counts),
                  access=access_for_feed(db, user, f))
        for f in feeds
    ]


@router.post("", response_model=FeedOut, status_code=201)
def add_feed(body: FeedCreate, background_tasks: BackgroundTasks, user: CurrentUser, db: Session = Depends(get_db)):
    resolved_url = resolve_feed_url(body.url)

    existing = db.query(Feed).filter(Feed.url == resolved_url, Feed.owner_id == user.id).first()
    if existing:
        raise HTTPException(status_code=409, detail="Feed with this URL already exists")

    feed = Feed(owner_id=user.id, url=resolved_url, download_all_on_first_sync=body.download_all)
    db.add(feed)
    db.flush()  # get id before commit

    # Fetch metadata synchronously so we can return a useful response
    try:
        metadata = fetch_feed_metadata(resolved_url, allow_private=(user.role == "admin"))
        feed.title = metadata.get("title")
        feed.description = metadata.get("description")
        feed.image_url = metadata.get("image_url")
        feed.website_url = metadata.get("website_url")
        feed.author = metadata.get("author")
        feed.language = metadata.get("language")
        feed.category = metadata.get("category")
    except Exception as e:
        feed.last_error = str(e)

    # Check for folder-name conflict.  title_override sets podcast_group so the
    # folder uses the user-supplied name rather than the RSS-supplied title.
    folder_name = body.title_override.strip() if body.title_override else feed.title
    if body.title_override:
        from app.paths import validate_podcast_title
        validate_podcast_title(body.title_override)
    if folder_name:
        conflict = _check_title_conflict(folder_name, db, user.id, exclude_id=feed.id)
        if conflict:
            db.rollback()
            raise HTTPException(
                status_code=409,
                detail={"message": "A podcast with this name already exists.", "conflict_title": folder_name},
            )

        # No live feed owns the name, but a folder from a previously removed podcast
        # may still be sitting there. Adopting it silently would mix two podcasts'
        # files together and hand the new one the old one's cover art, so ask first.
        # conflict_title is included so existing clients route this into the same
        # "pick another name" flow they already use for the conflict above.
        if not body.allow_existing_folder:
            existing_folder = _existing_folder_conflict(folder_name, db, user)
            if existing_folder:
                path, file_count = existing_folder
                db.rollback()
                raise HTTPException(
                    status_code=409,
                    detail={
                        "message": (
                            f'A folder named "{folder_name}" already exists and contains '
                            f'{file_count} file{"" if file_count == 1 else "s"}. It is probably '
                            "left over from a podcast that was removed without deleting its "
                            "files. Choose a different folder name, or use this folder anyway."
                        ),
                        "conflict_title": folder_name,
                        "folder_conflict": True,
                        "folder_path": path,
                        "file_count": file_count,
                    },
                )

    if body.title_override:
        feed.podcast_group = body.title_override.strip()

    db.commit()
    db.refresh(feed)

    log.info("Feed added: %s (%s)", feed.title or feed.url, feed.url)
    from app.scheduler import schedule_feed
    schedule_feed(feed.id)
    # Sync episodes in background
    background_tasks.add_task(_bg_sync, feed.id)

    return _feed_out(feed, db, user)


@router.post("/manual")
def add_manual_feed(body: ManualFeedCreate, user: CurrentUser, db: Session = Depends(get_db)):
    """Create a feed entry without an RSS URL (e.g. for defunct/offline podcasts)."""
    import uuid
    from app.paths import validate_podcast_title
    title = validate_podcast_title(body.title.strip())
    # Same folder guard as add_feed: a manual podcast is filed by title too, so it can
    # land on a directory left behind by one that was removed.
    if not body.allow_existing_folder:
        existing_folder = _existing_folder_conflict(title, db, user)
        if existing_folder:
            path, file_count = existing_folder
            raise HTTPException(
                status_code=409,
                detail={
                    "message": (
                        f'A folder named "{title}" already exists and contains '
                        f'{file_count} file{"" if file_count == 1 else "s"}. Choose a different '
                        "name, or use this folder anyway."
                    ),
                    "conflict_title": title,
                    "folder_conflict": True,
                    "folder_path": path,
                    "file_count": file_count,
                },
            )
    conflict = _check_title_conflict(title, db, user.id)
    if conflict:
        raise HTTPException(
            status_code=409,
            detail={"message": "A podcast with this name already exists.", "conflict_title": title},
        )
    synthetic_url = f"manual:{uuid.uuid4().hex[:16]}"
    feed = Feed(owner_id=user.id, url=synthetic_url, title=title, active=False,
                initial_sync_complete=True)
    db.add(feed)
    db.commit()
    db.refresh(feed)
    log.info("Manual feed created: %s", title)
    return _feed_out(feed, db, user)


@router.get("/opml")
def export_opml_early(user: CurrentUser, db: Session = Depends(get_db)):
    """Export the caller's own primary feeds as an OPML file (a sharee does not
    hold the subscription, and never sees its URL)."""
    from fastapi.responses import Response
    from datetime import date
    feeds = db.query(Feed).filter(Feed.primary_feed_id.is_(None), Feed.owner_id == user.id, Feed.active.is_(True)).order_by(Feed.title).all()
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<opml version="2.0">',
        '  <head>',
        f'    <title>CastCharm Export {date.today()}</title>',
        '  </head>',
        '  <body>',
    ]
    for f in feeds:
        title = (f.title or f.url).replace('"', "&quot;")
        url = f.url.replace('"', "&quot;")
        lines.append(f'    <outline type="rss" text="{title}" title="{title}" xmlUrl="{url}"/>')
    lines += ['  </body>', '</opml>']
    return Response(
        content="\n".join(lines),
        media_type="text/x-opml; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="castcharm-{date.today()}.opml"'},
    )


@router.get("/{feed_id}", response_model=FeedOut)
def get_feed(feed_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    access = feed_access(db, user, feed_id)
    feed = access.feed
    out = _feed_out(feed, db, user, access=access)
    if out.play_order == "oldest":
        from app.routers.player import next_up_for_feed
        from app.schemas import NextUpOut
        try:
            nu = next_up_for_feed(feed.id, db, user)
            out.next_up = NextUpOut(**nu) if nu else None
        except Exception:
            out.next_up = None
    return out


@router.put("/{feed_id}", response_model=FeedOut)
def update_feed(feed_id: int, body: FeedUpdate, background_tasks: BackgroundTasks,
        user: CurrentUser, db: Session = Depends(get_db)):
    access = feed_access(db, user, feed_id)
    feed = access.feed

    updates = body.model_dump(exclude_unset=True)
    # Not a column on Feed — must come out before the setattr loop below, which would
    # otherwise try to assign it to the model.
    allow_existing_folder = bool(updates.pop("allow_existing_folder", False))

    # Which fields need which permission. Rejected as a whole, naming the
    # field, so a sharee never gets half a request applied.
    _OWNER_ONLY = {"url", "download_path"}
    _METADATA = {"title", "custom_image_url", "episode_number_start"}
    # Cleanup settings delete files, so they sit with the files flag.
    _FILES = {"autoclean_enabled", "autoclean_mode", "autoclean_exclude", "keep_latest", "keep_unplayed"}
    for field in updates:
        if field in _OWNER_ONLY:
            require_owner(access, f"change {field}")
        elif field in _METADATA:
            if not access.has("can_edit_metadata"):
                raise HTTPException(status_code=403, detail=f"You don't have permission to edit details ({field}) on this podcast")
        elif field in _FILES:
            if not access.has("can_manage_files"):
                raise HTTPException(status_code=403, detail=f"You don't have permission to manage files ({field}) on this podcast")
        elif not access.has("can_manage_feed"):
            raise HTTPException(status_code=403, detail=f"You don't have permission to change settings ({field}) on this podcast")
    from app.access import assert_url_allowed
    assert_url_allowed(updates.get("custom_image_url"), "custom_image_url")   # fetched public-only
    if "download_path" in updates and updates["download_path"]:
        # An absolute server path is a way out of the sandbox: admins only,
        # and never inside another account's folder.
        from app.paths import validate_download_path_override
        updates["download_path"] = validate_download_path_override(updates["download_path"], user, db)

    url_changed = False
    if "url" in updates and updates["url"]:
        updates["url"] = resolve_feed_url(updates["url"])
        if updates["url"] != feed.url:
            url_changed = True

    # A folder move is driven solely by podcast_group. A title rename does NOT move
    # the folder — the block below pins podcast_group to the old title precisely to
    # keep the path stable — so only an explicit podcast_group change is checked.
    #
    # Guarded exactly like creation: refuse to point this podcast at a folder another
    # live podcast owns, or at a directory left behind by one that was removed. Note
    # that renaming never moves existing files, so the podcast would simply start
    # writing into someone else's directory.
    #
    # Runs before any field is applied, so there is nothing to roll back on refusal.
    if "podcast_group" in updates:
        from app.downloader import sanitize_filename

        new_folder_name = (updates["podcast_group"] or feed.title or "").strip()
        current_folder_name = (feed.podcast_group or feed.title or "").strip()
        if updates["podcast_group"]:
            from app.paths import validate_podcast_title
            validate_podcast_title(updates["podcast_group"])
        moved = (
            sanitize_filename(new_folder_name).lower()
            != sanitize_filename(current_folder_name).lower()
        )

        if new_folder_name and moved:
            conflict = _check_title_conflict(new_folder_name, db, access.owner_id, exclude_id=feed.id)
            if conflict:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "message": "A podcast with this name already exists.",
                        "conflict_title": new_folder_name,
                    },
                )

            if not allow_existing_folder:
                existing_folder = _existing_folder_conflict(new_folder_name, db, db.get(User, access.owner_id), feed)
                if existing_folder:
                    path, file_count = existing_folder
                    detail = {
                        "message": (
                            f'A folder named "{new_folder_name}" already exists and contains '
                            f'{file_count} file{"" if file_count == 1 else "s"}. Renaming this '
                            "podcast into it would mix the two together — existing files are "
                            "not moved. Choose a different name, or use this folder anyway."
                        ),
                        "conflict_title": new_folder_name,
                        "folder_conflict": True,
                        "file_count": file_count,
                    }
                    if access.is_owner:
                        detail["folder_path"] = path      # the owner's own path; not a sharee's to see
                    raise HTTPException(status_code=409, detail=detail)

    # Handle title rename: pin podcast_group to preserve folder path
    title_changed = False
    if "title" in updates:
        new_title = (updates["title"] or "").strip() or None
        if new_title != feed.title:
            old_title = feed.title
            if not feed.podcast_group and old_title:
                feed.podcast_group = old_title
            updates["title"] = new_title
            title_changed = True
        else:
            del updates["title"]  # no actual change

    for field, value in updates.items():
        setattr(feed, field, value)

    if url_changed:
        # Treat the new URL as a fresh feed: full sync (no lookback limit), no auto-download.
        feed.initial_sync_complete = False
        feed.download_all_on_first_sync = False

    feed.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(feed)
    log.info("Feed updated: %s (id=%d) — fields: %s", feed.title or feed.url, feed_id, ", ".join(updates.keys()))

    # Reschedule if interval changed
    if body.check_interval is not None:
        from app.scheduler import reschedule_feed
        reschedule_feed(feed_id)

    # Recalculate seq numbers if start offset changed
    if body.episode_number_start is not None:
        from app.routers.episodes import recalc_seq_numbers
        primary_id = feed.primary_feed_id or feed.id
        recalc_seq_numbers(primary_id, db)
        db.commit()

    # Persist updated settings to castcharm.json so a container restart can restore them
    try:
        from app.downloader import get_podcast_folder
        from app.folder_meta import write_folder_metadata
        folder = get_podcast_folder(feed, db)
        write_folder_metadata(feed, folder)
    except Exception:
        pass

    # Regenerate RSS XML if title changed (so the feed XML reflects the new name)
    if title_changed:
        try:
            from app.downloader import get_podcast_folder
            from app.rss_generator import write_feed_xml
            folder = get_podcast_folder(feed, db)
            write_feed_xml(feed, db, folder)
        except Exception:
            pass

    # Kick off an immediate sync when the URL changed so the new feed is populated right away.
    if url_changed:
        from app.activity import mark_sync_queued
        mark_sync_queued(feed_id)
        background_tasks.add_task(_bg_sync, feed_id)

    return _feed_out(feed, db, user)


@router.delete("/{feed_id}", status_code=204)
def delete_feed(feed_id: int,
        user: CurrentUser, delete_files: bool = False, force: bool = False, db: Session = Depends(get_db)):
    import os
    from sqlalchemy import text
    from app.sharing import purge_user_feed_state

    access = feed_access(db, user, feed_id)
    feed = access.feed
    all_ids = get_group_feed_ids(db, feed_id)

    if not access.is_owner:
        # "Remove from my library": the share goes, the owner's podcast and
        # files stay. delete_files/force mean nothing to someone who owns none.
        from app.models import FeedShare
        purge_user_feed_state(db, user.id, get_group_feed_ids(db, access.primary.id))
        db.query(FeedShare).filter(FeedShare.feed_id == access.primary.id, FeedShare.user_id == user.id).delete()
        db.commit()
        log.info("User '%s' left shared podcast %s (id=%d)", user.username, feed.title or feed.url, feed_id)
        return

    feed_label = feed.title or feed.url
    sub_feeds = db.query(Feed).filter(Feed.primary_feed_id == feed_id).all()
    # Import progress is kept by feed id, and SQLite reuses ids.
    from app.importer import _import_jobs, _preview_jobs
    _import_jobs.pop(feed_id, None)
    _preview_jobs.pop(feed_id, None)
    from app.models import FeedShare
    from app.paths import file_belongs_to, remove_podcast_folder
    sharee_ids = [uid for (uid,) in db.query(FeedShare.user_id).filter(FeedShare.feed_id == feed_id).all()]

    # Resolve podcast folder before we touch the DB (needs the feed record)
    podcast_folder = None
    if delete_files:
        try:
            from app.downloader import get_podcast_folder
            podcast_folder = get_podcast_folder(feed, db)
        except Exception:
            pass

    if delete_files:
        # Only paths that are the owner's to remove: a row pointing elsewhere
        # (a foreign sandbox, an in-place import) is reset, never unlinked.
        for ep in db.query(Episode).filter(Episode.feed_id.in_(all_ids), Episode.file_path.isnot(None)).all():
            if not file_belongs_to(ep.file_path, feed, db):
                log.warning("Not deleting %s for feed %d: outside the owner's folder", ep.file_path, feed_id)
                continue
            stem = os.path.splitext(ep.file_path)[0] if ep.file_path else None
            paths_to_remove = [ep.file_path, ep.file_path + ".xml"]
            if stem:
                paths_to_remove += [stem + ext for ext in (".jpg", ".png", ".webp")]
            for path in paths_to_remove:
                if path and os.path.exists(path):
                    try:
                        os.remove(path)
                    except OSError:
                        pass

        # The podcast folder itself goes only for a PRIMARY feed (a
        # supplementary shares its primary's folder) and only when it is
        # strictly inside the owner's root — remove_podcast_folder refuses the
        # root itself and anything a '..' name would have reached.
        # Two of the owner's podcasts can land in one folder (titles that
        # sanitise alike, an OPML import); then only this one's files go.
        from app.downloader import get_podcast_folder as _folder_of
        def _same_folder(other):
            try:
                return _folder_of(other, db) == podcast_folder
            except Exception:
                return False
        shared_folder = any(_same_folder(o) for o in db.query(Feed).filter(
            Feed.owner_id == feed.owner_id, Feed.primary_feed_id.is_(None), Feed.id != feed.id).all())
        if podcast_folder and feed.primary_feed_id is None and os.path.isdir(podcast_folder) and not shared_folder:
            invalidate_cover_cache()
            try:
                if not remove_podcast_folder(podcast_folder, feed, db):
                    log.warning("Not removing folder %s for feed %d: outside the owner's root", podcast_folder, feed_id)
            except OSError as exc:
                log.warning("Could not fully remove podcast folder %s: %s", podcast_folder, exc)
                # Best-effort: prune any directories that are now empty (e.g. year subdirs)
                for dirpath, _dirs, _files in os.walk(podcast_folder, topdown=False):
                    try:
                        if not os.listdir(dirpath):
                            os.rmdir(dirpath)
                    except OSError:
                        pass

    # Every listener forgets it: playlist rows, state, player pointers. Done
    # after the file work so a failure there leaves their state intact.
    for uid in sharee_ids:
        purge_user_feed_state(db, uid, all_ids)
    db.flush()

    if force:
        try:
            db.rollback()
            db.execute(text("DELETE FROM feed_shares WHERE feed_id = :id"), {"id": feed_id})
            for fid in all_ids:
                db.execute(text("DELETE FROM episodes WHERE feed_id = :id"), {"id": fid})
            # Null FK before deleting feed rows to avoid constraint violations
            db.execute(text("UPDATE feeds SET primary_feed_id = NULL WHERE primary_feed_id = :id"), {"id": feed_id})
            for fid in all_ids:
                db.execute(text("DELETE FROM feeds WHERE id = :id"), {"id": fid})
            db.commit()
        except Exception as exc:
            db.rollback()
            log.error("Force delete failed for feed %d: %s", feed_id, exc)
            raise HTTPException(status_code=500, detail="Delete failed")
    else:
        try:
            # Null FK first so sub feeds don't block deletion of the primary
            for sub in sub_feeds:
                sub.primary_feed_id = None
            db.flush()
            for sub in sub_feeds:
                db.delete(sub)
            db.delete(feed)
            db.commit()
        except Exception as exc:
            db.rollback()
            log.error("Delete failed for feed %d: %s", feed_id, exc)
            raise HTTPException(status_code=500, detail="Delete failed")

    log.info("Feed deleted: %s (id=%d, delete_files=%s)", feed_label, feed_id, delete_files)
    from app.scheduler import remove_feed_job
    for fid in all_ids:
        remove_feed_job(fid)


@router.post("/refresh-all", status_code=204)
def refresh_all_feeds(background_tasks: BackgroundTasks, user: CurrentUser, db: Session = Depends(get_db)):
    """Kick off a background sync for every active feed."""
    from app.activity import mark_sync_queued
    feed_ids = [
        row[0]
        for row in db.query(Feed.id).filter(
            Feed.active.is_(True), Feed.id.in_(accessible_primary_ids(db, user, perm="can_manage_feed"))
        ).all()
    ]
    log.info("Sync all triggered by '%s': %d active feeds", user.username, len(feed_ids))
    for fid in feed_ids:
        mark_sync_queued(fid)
        background_tasks.add_task(_bg_sync, fid)


@router.post("/{feed_id}/refresh", response_model=FeedOut)
def refresh_feed(feed_id: int, background_tasks: BackgroundTasks, user: CurrentUser, db: Session = Depends(get_db)):
    feed = feed_access(db, user, feed_id, perm="can_manage_feed").feed
    log.info("Manual sync triggered: %s (id=%d)", feed.title or feed.url, feed_id)
    from app.activity import mark_sync_queued
    mark_sync_queued(feed_id)
    background_tasks.add_task(_bg_sync, feed_id)
    return _feed_out(feed, db, user)


@router.post("/{feed_id}/clear-error")
def clear_feed_error(feed_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    """Dismiss the last sync error for a feed without triggering a sync."""
    feed = feed_access(db, user, feed_id, perm="can_manage_feed").feed
    feed.last_error = None
    db.commit()
    return _feed_out(feed, db, user)


@router.get("/{feed_id}/episodes", response_model=list[EpisodeOut])
def get_feed_episodes(
    feed_id: int,
    user: CurrentUser,
    include_hidden: bool = False,
    limit: int = Query(200, ge=1, le=MAX_PAGE_SIZE),
    offset: int = Query(0, ge=0),
    order: str = "desc",
    ids: str | None = None,
    db: Session = Depends(get_db),
):
    """Episodes for a feed, either a slice by offset or a specific set by id.

    `ids` (comma-separated) is what a windowed client should use. Addressing rows
    by offset requires the caller's idea of the ordering to match this endpoint's
    exactly, which stops being true the moment the caller is working from a
    filtered index — offset 50 of "unplayed" is not offset 50 of everything. Ids
    say what is actually wanted, so the two can never drift.
    """
    access = feed_access(db, user, feed_id)
    feed = access.feed

    wanted_ids: list[int] | None = None
    if ids is not None:
        # Count before parsing. Checking the length of the parsed list would mean
        # having already converted every element of whatever was sent, which makes
        # the rejection cost scale with the size of the thing being rejected.
        parts = [x for x in ids.split(",") if x.strip()]
        if not parts:
            return []
        if len(parts) > MAX_IDS_IN_URL:
            raise HTTPException(
                status_code=400, detail=f"Too many ids (max {MAX_IDS_IN_URL})"
            )
        try:
            wanted_ids = [int(x) for x in parts]
        except ValueError:
            raise HTTPException(status_code=400, detail="ids must be comma-separated integers")

    # Include episodes from supplementary feeds linked to this one
    all_feed_ids = get_group_feed_ids(db, feed_id)
    sub_ids = all_feed_ids[1:]

    # Build a lookup so we can annotate each episode with its source feed info
    feed_map = {feed_id: feed}
    if sub_ids:
        for sf in db.query(Feed).filter(Feed.id.in_(sub_ids)).all():
            feed_map[sf.id] = sf

    q = (
        db.query(Episode)
        .filter(Episode.feed_id.in_(all_feed_ids), Episode.status != "skipped")
    )
    if not include_hidden:
        q = q.filter(Episode.hidden.is_(False))

    if order == "asc":
        # Same key numbering uses, so "oldest first" here and "#1" agree.
        from app.routers.episodes import episode_order_key
        q = q.order_by(*episode_order_key())
    else:
        q = q.order_by(Episode.published_at.desc().nullslast(), Episode.id.desc())

    if wanted_ids is not None:
        # An explicit set — no window to slice. The feed/hidden filters above still
        # apply, so this cannot be used to read episodes from another feed or to
        # see hidden ones without asking for them.
        episodes = q.filter(Episode.id.in_(wanted_ids)).all()
    else:
        episodes = q.offset(offset).limit(limit).all()

    # Pre-resolve effective image URL for each feed in the group: cover.jpg, or
    # the user's own custom URL, and otherwise nothing.
    #
    # The RSS artwork URL is deliberately NOT a fallback here. This endpoint
    # builds a whole page of episode rows, so passing it through had every row
    # fetch art from the podcast host — measured at 305 requests to one third
    # party from a single feed page, each one disclosing the user's address and
    # the moment they opened it. A missing cover is a placeholder now; the sync
    # that fetches artwork will fill it in.
    feed_art: dict[int, str | None] = {
        fid: feed_cover_url(src, db) for fid, src in feed_map.items()
    }

    states = load_states(db, user.id, [ep.id for ep in episodes])
    perms = {**access.permissions, "is_owner": access.is_owner}
    from app.access import redact_for_sharee
    result = []
    for ep in episodes:
        out = EpisodeOut.model_validate(ep)
        apply_state(out, states.get(ep.id))
        out.permissions = perms
        redact_for_sharee(out, perms)
        src = feed_map.get(ep.feed_id, feed)
        out.feed_title = src.title
        out.feed_image_url = feed_art.get(ep.feed_id)
        # Local art sidecar or nothing, never the RSS URL — same rule as
        # _ep_out in episodes.py, and for the same reason: this endpoint builds
        # a whole page of rows, so a remote value here is a page-load's worth of
        # requests to a podcast host.
        if not ep.custom_image_url:
            art_path = os.path.splitext(ep.file_path)[0] + ".jpg" if ep.file_path else None
            out.episode_image_url = (
                f"/api/episodes/{ep.id}/cover.jpg"
                if art_path and os.path.exists(art_path)
                else None
            )
        if ep.status == "downloaded" and ep.file_path and not os.path.exists(ep.file_path):
            out.file_missing = True
        result.append(out)
    return result


@router.get("/{feed_id}/episode-index")
def get_feed_episode_index(
    feed_id: int,
    user: CurrentUser,
    include_hidden: bool = False,
    filter: str = "all",
    order: str = "desc",
    db: Session = Depends(get_db),
):
    """Return this feed's episode ids, in display order, and nothing else.

    A client that only has /episodes cannot answer "where does episode 12345 sit
    in this feed?" without pulling every episode above it. That is why jumping to
    something a few hundred back used to mean fetching thousands of full episode
    records: the app had to walk the list until the target appeared.

    This is the walk, done as one indexed query. The response is just ids, so a
    2,000-episode feed costs ~12 KB instead of several megabytes, and the caller
    can then find any position with a local lookup and fetch only the one page it
    actually needs to draw via /episodes?offset=.

    The filter, the group expansion and the ORDER BY are kept identical to
    get_feed_episodes above — if the two ever disagree, offsets computed from this
    index address the wrong rows.
    """
    feed_access(db, user, feed_id)

    all_feed_ids = get_group_feed_ids(db, feed_id)

    q = db.query(Episode.id).filter(
        Episode.feed_id.in_(all_feed_ids), Episode.status != "skipped"
    )
    if not include_hidden:
        q = q.filter(Episode.hidden.is_(False))

    # "downloaded" is deliberately absent: on the phone that filter means "the
    # file is on this device", which is local state the server cannot know.
    if filter in ("unplayed", "in_progress"):
        us = user_state(user.id)
        q = join_state(q, us).filter(us.unplayed if filter == "unplayed" else us.in_progress)
    elif filter not in ("all", ""):
        raise HTTPException(status_code=400, detail=f"Unknown filter: {filter}")

    if order == "asc":
        q = q.order_by(Episode.published_at.asc().nullsfirst(), Episode.id.asc())
    else:
        q = q.order_by(Episode.published_at.desc().nullslast(), Episode.id.desc())

    # Scalar id query, so the cost per episode is a single integer rather than a
    # hydrated ORM object — which is what makes describing a whole feed in one
    # response affordable at all. The ceiling is a backstop against a pathological
    # feed, not a page size: a client that hits it sees a shortened feed, which is
    # a far better failure than the server running out of memory.
    ids = [row[0] for row in q.limit(MAX_INDEX_IDS + 1).all()]
    truncated = len(ids) > MAX_INDEX_IDS
    if truncated:
        ids = ids[:MAX_INDEX_IDS]
        log.warning(
            "Feed %d has more than %d visible episodes; episode index truncated",
            feed_id,
            MAX_INDEX_IDS,
        )
    # total is the length of what was returned, not the feed's real size — when
    # truncated is set, the feed has more. Named for what a caller can rely on:
    # ids[i] is position i, and there are total of them.
    return {"total": len(ids), "ids": ids, "truncated": truncated}


@router.get("/{feed_id}/rss-sources", response_model=list[RSSSourceInfo])
def get_feed_rss_sources(feed_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    from app.id3_tagger import build_episode_data, build_feed_data

    feed = feed_access(db, user, feed_id).feed

    episode = (
        db.query(Episode)
        .filter(Episode.feed_id == feed_id)
        .order_by(Episode.published_at.desc().nullslast())
        .first()
    )

    feed_data = build_feed_data(feed)
    episode_data = build_episode_data(episode) if episode else {}

    result = []
    for field, human in _FIELD_LABELS.items():
        prefix, key = field.split(".", 1)
        val = feed_data.get(key) if prefix == "feed" else episode_data.get(key)
        if not val:
            continue
        snippet = str(val)[:50] + ("…" if len(str(val)) > 50 else "")
        result.append(RSSSourceInfo(field=field, label=f"{human}: {snippet}"))

    return result


@router.post("/{feed_id}/download-all")
def download_all_feed(feed_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    feed = feed_access(db, user, feed_id, perm="can_download").feed

    all_ids = get_group_feed_ids(db, feed_id)

    episodes = (
        db.query(Episode)
        .filter(
            Episode.feed_id.in_(all_ids),
            Episode.status.in_(["pending", "failed"]),
            Episode.hidden.is_(False),
            Episode.enclosure_url.isnot(None),
        )
        .order_by(Episode.published_at.desc().nullslast(), Episode.id.desc())
        .all()
    )
    now = datetime.utcnow()
    for ep in episodes:
        ep.status = "queued"
        ep.queued_at = now
        ep.error_message = None
    db.commit()

    log.info("Download all queued for: %s (id=%d) — %d episodes", feed.title or feed.url, feed_id, len(episodes))
    for ep in episodes:
        enqueue_download(ep.id)

    return {"queued": len(episodes)}


@router.post("/{feed_id}/download-unplayed")
def download_unplayed_feed(feed_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    feed = feed_access(db, user, feed_id, perm="can_download").feed

    all_ids = get_group_feed_ids(db, feed_id)

    us = user_state(user.id)
    episodes = (
        join_state(db.query(Episode), us)
        .filter(
            Episode.feed_id.in_(all_ids),
            Episode.status.in_(["pending", "failed"]),
            Episode.hidden.is_(False),
            Episode.enclosure_url.isnot(None),
            us.unplayed,
            us.not_started,
        )
        .order_by(Episode.published_at.desc().nullslast(), Episode.id.desc())
        .all()
    )
    now = datetime.utcnow()
    for ep in episodes:
        ep.status = "queued"
        ep.queued_at = now
        ep.error_message = None
    db.commit()

    log.info("Download unplayed queued for: %s (id=%d) — %d episodes", feed.title or feed.url, feed_id, len(episodes))
    for ep in episodes:
        enqueue_download(ep.id)

    return {"queued": len(episodes)}


@router.get("/{feed_id}/queue-count")
def feed_queue_count(feed_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    """Return count of queued+downloading episodes for the podcast group (primary + supplementary feeds)."""
    feed_access(db, user, feed_id)
    all_ids = get_group_feed_ids(db, feed_id)
    count = db.query(func.count(Episode.id)).filter(
        Episode.feed_id.in_(all_ids),
        Episode.status.in_(["queued", "downloading"]),
    ).scalar() or 0
    return {"count": int(count)}


@router.post("/{feed_id}/cancel-queued")
def cancel_feed_queued(feed_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    """Cancel all queued and downloading episodes for this podcast group, returning them to pending."""
    from app.downloader import request_cancel
    feed_access(db, user, feed_id, perm="can_download")
    all_ids = get_group_feed_ids(db, feed_id)
    episodes = db.query(Episode).filter(
        Episode.feed_id.in_(all_ids),
        Episode.status.in_(["queued", "downloading"]),
    ).all()
    for ep in episodes:
        request_cancel(ep.id)
        ep.status = "pending"
        ep.error_message = None
        ep.download_progress = 0
    db.commit()
    return {"cancelled": len(episodes)}


@router.post("/{feed_id}/renumber")
def renumber_feed(feed_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    """Clear all manual seq_number locks and recalculate episode numbers from scratch."""
    from app.routers.episodes import recalc_seq_numbers
    feed = feed_access(db, user, feed_id, perm="can_edit_metadata").feed
    primary_id = feed.primary_feed_id or feed.id
    all_ids = get_group_feed_ids(db, primary_id)
    db.query(Episode).filter(
        Episode.feed_id.in_(all_ids),
        Episode.seq_number_locked.is_(True),
    ).update({"seq_number_locked": False}, synchronize_session=False)
    db.flush()
    recalc_seq_numbers(primary_id, db)
    db.commit()
    log.info("Episodes renumbered for feed id=%d", feed_id)
    return {"status": "ok"}


@router.post("/{feed_id}/mark-all-played")
def mark_all_played(feed_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    from datetime import datetime
    feed = feed_access(db, user, feed_id).feed
    all_ids = get_group_feed_ids(db, feed_id)
    us = user_state(user.id)
    episodes = (
        join_state(db.query(Episode), us)
        .filter(Episode.feed_id.in_(all_ids), us.unplayed)
        .all()
    )
    now = datetime.utcnow()
    states = load_states(db, user.id, [e.id for e in episodes])
    for ep in episodes:
        st = states.get(ep.id)
        if st is None:
            st = EpisodeUserState(user_id=user.id, episode_id=ep.id, play_position_seconds=0)
            db.add(st)
        st.played = True
        st.last_played_at = now
    db.commit()
    log.info("Marked all played for: %s (id=%d) — %d episodes", feed.title or feed.url, feed_id, len(episodes))
    return {"updated": len(episodes)}


@router.post("/{feed_id}/update-filenames")
@router.post("/{feed_id}/apply-file-updates")
def apply_file_updates(feed_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    """Rename files with outdated filenames and write pending custom ID3 tags."""
    from sqlalchemy import or_
    feed = feed_access(db, user, feed_id, perm="can_manage_files").feed

    all_ids = get_group_feed_ids(db, feed_id)

    pending = (
        db.query(Episode)
        .filter(
            Episode.feed_id.in_(all_ids),
            Episode.file_path.isnot(None),
            or_(Episode.filename_outdated.is_(True), Episode.id3_tags_outdated.is_(True)),
        )
        .all()
    )

    gs = effective_settings(feed, db)      # the owner's naming settings
    renamed = 0
    tagged = 0
    errors = []

    for ep in pending:
        if not ep.file_path or not os.path.exists(ep.file_path):
            ep.filename_outdated = False
            ep.id3_tags_outdated = False
            continue

        # Rename file if needed — only a file that is the owner's, to a path
        # inside the owner's folder.
        if ep.filename_outdated:
            try:
                from app.paths import file_belongs_to
                if not file_belongs_to(ep.file_path, feed, db):
                    raise ValueError("file is outside the owner's folder")
                new_path = _compute_new_filepath(ep, feed, gs, db)
                if new_path and not file_belongs_to(new_path, feed, db):
                    raise ValueError("target is outside the owner's folder")
                if new_path and new_path != ep.file_path:
                    # Two episodes that compute the same name (duplicates, a
                    # renumber) must not rename over each other.
                    if os.path.exists(new_path) and os.path.realpath(new_path) != os.path.realpath(ep.file_path):
                        raise ValueError(f"target already exists: {os.path.basename(new_path)}")
                    os.makedirs(os.path.dirname(new_path), exist_ok=True)
                    os.rename(ep.file_path, new_path)
                    # Rename sidecars if present: the XML sidecar is written as
                    # <audio file>.xml, art as <stem>.jpg/.png/.webp
                    old_stem = os.path.splitext(ep.file_path)[0]
                    new_stem = os.path.splitext(new_path)[0]
                    pairs = [(ep.file_path + ".xml", new_path + ".xml")]
                    pairs += [(old_stem + e, new_stem + e) for e in (".jpg", ".png", ".webp")]
                    for old_side, new_side in pairs:
                        if os.path.exists(old_side):
                            os.rename(old_side, new_side)
                    ep.file_path = new_path
                    renamed += 1
            except Exception as exc:
                errors.append(f"Rename episode {ep.id}: {exc}")
            ep.filename_outdated = False

        # Write custom ID3 tags if needed
        if ep.id3_tags_outdated and ep.custom_id3_tags:
            file_to_tag = ep.file_path  # may have been updated by rename above
            from app.paths import file_belongs_to
            if file_to_tag and os.path.exists(file_to_tag) and file_belongs_to(file_to_tag, feed, db):
                try:
                    from app.id3_tagger import write_id3_tags_direct
                    write_id3_tags_direct(file_to_tag, ep.custom_id3_tags)
                    tagged += 1
                except Exception as exc:
                    errors.append(f"ID3 tag episode {ep.id}: {exc}")
            ep.id3_tags_outdated = False

    db.commit()
    log.info("File updates applied for feed id=%d: %d renamed, %d tagged%s", feed_id, renamed, tagged, f", {len(errors)} error(s)" if errors else "")
    return {"renamed": renamed, "tagged": tagged, "errors": errors}


def _compute_new_filepath(ep: Episode, primary_feed: Feed, gs, db: Session) -> str | None:
    """What the filepath *should* be given current settings and seq_number:
    the folder app.paths chose for the podcast, the year folder if the owner
    organises by year (in the instance timezone, as downloads do), and the
    same filename stem the downloader builds. No collision suffix: a rename
    onto an existing different file is refused by the caller."""
    from app.downloader import _effective, _local_pub_date, build_filename_stem, get_podcast_folder
    from sqlalchemy import func as _func

    ep_feed = db.query(Feed).filter(Feed.id == ep.feed_id).first() or primary_feed
    date_prefix = _effective(ep_feed.filename_date_prefix, gs.filename_date_prefix, True)
    ep_num_prefix = _effective(ep_feed.filename_episode_number, gs.filename_episode_number, True)
    organize_by_year = _effective(ep_feed.organize_by_year, gs.organize_by_year, True)
    timezone = gs.timezone or "UTC"

    grp_ids = get_group_feed_ids(db, primary_feed.id)
    total_eps = (
        db.query(_func.count(Episode.id))
        .filter(Episode.feed_id.in_(grp_ids), Episode.hidden.is_(False))
        .scalar() or 1
    )
    stem = build_filename_stem(ep, date_prefix, ep_num_prefix, total_eps, timezone)
    _, ext = os.path.splitext(ep.file_path)
    if not ext:
        ext = ".mp3"

    dir_parts = [get_podcast_folder(primary_feed, db)]
    if organize_by_year and ep.published_at:
        dir_parts.append(str(_local_pub_date(ep.published_at, timezone).year))
    return os.path.join(*dir_parts, stem + ext)


@router.post("/{feed_id}/import-files")
def import_files(
    feed_id: int,
    body: ImportFilesRequest,
    background_tasks: BackgroundTasks,
    user: CurrentUser,
    db: Session = Depends(get_db),
):
    from app.importer import import_directory, get_import_status, _import_jobs

    access = feed_access(db, user, feed_id, owner="import files into it")   # files enter the owner's library
    if not has_permission(user, "can_import"):
        raise HTTPException(status_code=403, detail="Your account isn't allowed to import from server folders. Ask your admin to enable this for you.")
    feed = access.feed

    existing = get_import_status(feed_id)
    if existing and existing.get("status") == "running":
        raise HTTPException(status_code=409, detail="Import already running for this feed")

    from app.paths import assert_import_source
    directory = body.directory.strip()
    # Permission first: whether a path exists is not told to someone who may
    # not look there.
    directory = assert_import_source(directory, user, db)
    if not os.path.isdir(directory):
        raise HTTPException(status_code=400, detail="Directory not found")

    # Save settings as feed defaults before the background task reads them
    if body.save_as_defaults:
        if body.organize_by_year is not None:
            feed.organize_by_year = body.organize_by_year
        if body.date_prefix is not None:
            feed.filename_date_prefix = body.date_prefix
        if body.ep_num_prefix is not None:
            feed.filename_episode_number = body.ep_num_prefix
        db.commit()

    overrides = {}
    if body.organize_by_year is not None:
        overrides["organize_by_year"] = body.organize_by_year
    if body.date_prefix is not None:
        overrides["date_prefix"] = body.date_prefix
    if body.ep_num_prefix is not None:
        overrides["ep_num_prefix"] = body.ep_num_prefix

    _import_jobs[feed_id] = {"status": "running", "total": 0, "processed": 0,
                              "matched": 0, "created": 0, "renamed": 0, "errors": 0,
                              "message": "Starting…"}

    log.info("File import started for: %s (id=%d) from %s", feed.title or feed.url, feed_id, directory)

    from app.database import SessionLocal

    def _run():
        bg_db = SessionLocal()
        try:
            import_directory(feed_id, directory, body.rename_files, bg_db,
                             overrides=overrides or None)
        finally:
            bg_db.close()

    background_tasks.add_task(_run)
    return {"status": "started"}


@router.get("/{feed_id}/import-status")
def import_status(feed_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    from app.importer import get_import_status
    # The job dict names server paths, so it is for whoever may start an import.
    feed_access(db, user, feed_id, owner="see its imports")
    status = get_import_status(feed_id)
    if status is None:
        # "Nothing is importing" is an answer, not a missing resource — the
        # import status of this feed exists, and its value is idle. Raising 404
        # for it put a failed request and a console error on every feed page
        # load, which is noise in the one place you go looking when something is
        # actually wrong. Shape matches import_preview_status below, which has
        # always answered the same question this way.
        return {"status": "idle"}
    return status


@router.get("/{feed_id}/import-preview-status")
def import_preview_status(feed_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    from app.importer import get_preview_status
    feed_access(db, user, feed_id, owner="see its imports")
    status = get_preview_status(feed_id)
    if status is None:
        return {"phase": "idle", "current": 0, "total": 0, "message": ""}
    return status


@router.post("/{feed_id}/import-preview")
def import_preview(feed_id: int, body: ImportPreviewRequest, user: CurrentUser, db: Session = Depends(get_db)):
    """Scan a directory and return per-file match results without writing anything to DB."""
    from app.importer import preview_import_directory

    feed_access(db, user, feed_id, owner="import files into it")   # files enter the owner's library
    if not has_permission(user, "can_import"):
        raise HTTPException(status_code=403, detail="Your account isn't allowed to import from server folders. Ask your admin to enable this for you.")

    from app.paths import assert_import_source
    directory = body.directory.strip()
    # Permission first: whether a path exists is not told to someone who may
    # not look there.
    directory = assert_import_source(directory, user, db)
    if not os.path.isdir(directory):
        raise HTTPException(status_code=400, detail="Directory not found on server")

    return preview_import_directory(feed_id, directory, db,
                                    filename_format=body.filename_format)


@router.post("/{feed_id}/import-stage")
def import_stage(
    feed_id: int,
    body: ImportStageRequest,
    background_tasks: BackgroundTasks,
    user: CurrentUser,
    db: Session = Depends(get_db),
):
    """Execute a staged import with explicit per-file episode assignments."""
    from app.importer import get_import_status, _import_jobs

    access = feed_access(db, user, feed_id, owner="import files into it")   # files enter the owner's library
    if not has_permission(user, "can_import"):
        raise HTTPException(status_code=403, detail="Your account isn't allowed to import from server folders. Ask your admin to enable this for you.")
    feed = access.feed

    existing = get_import_status(feed_id)
    if existing and existing.get("status") == "running":
        raise HTTPException(status_code=409, detail="Import already running for this feed")

    items = [item.model_dump() for item in body.items]
    # Every source path is checked here, in the request, before the
    # background job (which has no caller) touches anything.
    from app.paths import assert_import_source
    for item in items:
        if not item.get("skip", False):
            item["path"] = assert_import_source(item["path"], user, db)
    to_process_count = sum(1 for i in items if not i.get("skip", False))
    _import_jobs[feed_id] = {
        "status": "running", "total": to_process_count, "processed": 0,
        "matched": 0, "created": 0, "renamed": 0, "errors": 0, "file_errors": [],
        "message": "Starting…",
    }

    fn_fmt = body.filename_format
    log.info("Staged import started for: %s (id=%d) — %d file(s)", feed.title or feed.url, feed_id, to_process_count)

    from app.database import SessionLocal

    def _run():
        bg_db = SessionLocal()
        try:
            from app.importer import import_staged
            import_staged(feed_id, items, bg_db, filename_format=fn_fmt)
        finally:
            bg_db.close()

    background_tasks.add_task(_run)
    return {"status": "started"}



@router.get("/{feed_id}/cover.jpg")
def get_feed_cover(feed_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    """Serve the local cover.jpg for a podcast folder."""
    from fastapi.responses import FileResponse
    from app.downloader import get_podcast_folder
    feed = feed_access(db, user, feed_id).feed
    try:
        from app.paths import assert_within_owner_root
        folder = get_podcast_folder(feed, db)
        cover = os.path.join(folder, "cover.jpg")
        if os.path.exists(cover):
            return FileResponse(assert_within_owner_root(cover, feed, db), media_type="image/jpeg")
    except HTTPException:
        raise
    except Exception:
        pass
    raise HTTPException(status_code=404, detail="No local cover art found")


@router.post("/{feed_id}/upload-cover", response_model=FeedOut)
async def upload_feed_cover(
    feed_id: int,
    user: CurrentUser,
    image: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    """Upload a local image file to use as the podcast cover art."""
    feed = feed_access(db, user, feed_id, perm="can_edit_metadata").feed
    try:
        from app.downloader import get_podcast_folder
        folder = get_podcast_folder(feed, db)
        os.makedirs(folder, exist_ok=True)
        cover_path = os.path.join(folder, "cover.jpg")
        contents = await image.read(10 * 1024 * 1024 + 1)
        if len(contents) > 10 * 1024 * 1024:
            log.warning("Cover upload rejected: file too large (%d bytes) for feed %d", len(contents), feed_id)
            raise HTTPException(status_code=413, detail="Image too large (max 10 MB)")
        import io
        from PIL import Image as _Img
        try:
            with _Img.open(io.BytesIO(contents)) as img:
                img.verify()
        except Exception:
            log.warning("Cover upload rejected: not a valid image for feed %d", feed_id)
            raise HTTPException(status_code=400, detail="File is not a valid image")
        with open_for_writing(cover_path, "wb") as f:
            f.write(contents)
        # Hand ownership of this file to the user: dropping the source marker is
        # what stops the next feed refresh from fetching the RSS artwork back
        # over the top of what they just uploaded.
        from app.downloader import clear_cover_source
        clear_cover_source(folder)
        # The folder now has a cover that _feed_out would otherwise not notice
        # until the TTL lapsed.
        invalidate_cover_cache(folder)
    except HTTPException:
        raise
    except Exception as exc:
        log.error("Failed to save cover for feed %d: %s", feed_id, exc)
        raise HTTPException(status_code=500, detail="Failed to save cover")
    feed.custom_image_url = None
    db.commit()
    db.refresh(feed)
    log.info("Cover art uploaded for: %s (id=%d)", feed.title or feed.url, feed_id)
    return _feed_out(feed, db, user)


@router.delete("/{feed_id}/cover", response_model=FeedOut)
def delete_feed_cover(feed_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    """Remove the custom cover art (local file and/or custom URL)."""
    feed = feed_access(db, user, feed_id, perm="can_edit_metadata").feed
    try:
        from app.downloader import get_podcast_folder
        folder = get_podcast_folder(feed, db)
        cover_path = os.path.join(folder, "cover.jpg")
        if os.path.exists(cover_path):
            os.remove(cover_path)
        # Drop the marker too, so the folder is left in a clean state rather
        # than one claiming a cover that is no longer there. The next refresh
        # re-fetches the RSS artwork, which is the art the user is asking to
        # fall back to — served by us, so removing a custom cover does not
        # quietly put the browser back in touch with the podcast host.
        from app.downloader import clear_cover_source
        clear_cover_source(folder)
        invalidate_cover_cache(folder)
    except Exception:
        pass
    feed.custom_image_url = None
    db.commit()
    db.refresh(feed)
    log.info("Cover art removed for: %s (id=%d)", feed.title or feed.url, feed_id)
    return _feed_out(feed, db, user)


@router.get("/{feed_id}/clean-rss")
def download_clean_rss(feed_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    """Return a clean RSS/XML file as a browser download."""
    from fastapi.responses import Response
    from datetime import date
    feed = feed_access(db, user, feed_id, owner="export its RSS archive").feed
    try:
        from app.rss_generator import build_clean_feed_xml, _sanitize_filename
        xml_content = build_clean_feed_xml(feed_id, db)
        today = date.today().strftime("%Y-%m-%d")
        safe_title = _sanitize_filename(feed.title or f"feed_{feed_id}")
        filename = f"{today} - {safe_title}.xml"
        return Response(
            content=xml_content,
            media_type="application/rss+xml; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


def _bg_sync(feed_id: int):
    from app.database import SessionLocal
    from app.routers.episodes import recalc_seq_numbers
    from app.activity import mark_syncing, mark_sync_done
    mark_syncing(feed_id)
    db = SessionLocal()
    try:
        feed = db.query(Feed).filter(Feed.id == feed_id).first()
        if not feed:
            return
        was_initial = not feed.initial_sync_complete
        log.info("Syncing: %s (id=%d)", feed.title or feed.url, feed_id)
        new_ids = []
        try:
            lookback = None
            if not was_initial:
                settings = db.query(GlobalSettings).first()
                limit = settings.sync_lookback_limit if settings else 50
                lookback = limit if limit and limit > 0 else None
            new_ids, _skipped = sync_feed_episodes(feed, db, lookback_limit=lookback)
            feed.last_error = None
        except Exception as e:
            feed.last_error = str(e)
            log.error("Sync failed for %s (id=%d): %s", feed.title or feed.url, feed_id, e)

        if not was_initial and new_ids:
            try:
                from app.downloader import auto_download_new_episodes
                auto_download_new_episodes(feed, new_ids, db)
            except Exception as e:
                log.warning("auto_download_new failed for feed %d: %s", feed_id, e)
            from app import notifications
            notifications.queue_new_episodes(new_ids)

        if was_initial and feed.download_all_on_first_sync:
            try:
                primary_id_dl = feed.primary_feed_id or feed.id
                all_ids_dl = get_group_feed_ids(db, primary_id_dl)
                eps_to_queue = (
                    db.query(Episode)
                    .filter(
                        Episode.feed_id.in_(all_ids_dl),
                        Episode.status.in_(["pending", "failed"]),
                        Episode.hidden.is_(False),
                    )
                    .all()
                )
                now = datetime.utcnow()
                for ep in eps_to_queue:
                    ep.status = "queued"
                    ep.queued_at = now
                    ep.error_message = None
                db.commit()
                from app.downloader import enqueue_download
                for ep in eps_to_queue:
                    enqueue_download(ep.id)
            except Exception as e:
                log.warning("download_all_on_first_sync failed: %s", e)

        # Recalculate sequential episode numbers after every sync
        primary_id = feed.primary_feed_id or feed.id
        recalc_seq_numbers(primary_id, db)
        # Mark initial sync done so the scheduler knows future episodes are "new"
        feed.initial_sync_complete = True
        feed.last_checked = datetime.utcnow()
        db.commit()
        # Auto-write complete-feed.xml and castcharm.json into the podcast folder
        try:
            from app.rss_generator import write_feed_xml
            from app.downloader import get_podcast_folder
            from app.folder_meta import write_folder_metadata
            primary = db.query(Feed).filter(Feed.id == primary_id).first()
            if primary:
                folder = get_podcast_folder(primary, db)
                write_feed_xml(primary_id, db, folder)
                write_folder_metadata(primary, folder)
        except Exception:
            pass  # best-effort
        log.info("Sync complete: %s (id=%d)", feed.title or feed.url, feed_id)
    finally:
        mark_sync_done(feed_id)
        db.close()


# ---------------------------------------------------------------------------
# Supplementary feeds
# ---------------------------------------------------------------------------

@router.get("/{feed_id}/supplementary", response_model=list[FeedOut])
def list_supplementary(feed_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    feed_access(db, user, feed_id)
    subs = db.query(Feed).filter(Feed.primary_feed_id == feed_id).all()
    return [_feed_out(f, db, user) for f in subs]


@router.post("/{feed_id}/supplementary", response_model=FeedOut, status_code=201)
def add_supplementary(feed_id: int, body: FeedCreate, background_tasks: BackgroundTasks,
        user: CurrentUser, db: Session = Depends(get_db)):
    # Owner only, like the subscription URL: a source the podcast is fetched
    # from is fetched under the owner's network rule, so only the owner may
    # name one. (It also keeps the owner's other subscriptions out of a
    # sharee's sight: the 409 below would reveal them.)
    access = feed_access(db, user, feed_id, owner="add a supplementary feed")
    primary = access.feed

    url = resolve_feed_url(body.url)
    from app.access import assert_url_allowed
    assert_url_allowed(url, "Feed URL", allow_private=(user.role == "admin"))
    body = type(body)(url=url)

    if body.url == primary.url:
        raise HTTPException(status_code=400, detail="Cannot link a feed to itself")

    # The owner may already follow this URL. If it is already linked here,
    # that is a no-op; anything else is refused — turning one of the owner's
    # standalone podcasts into a supplementary would hand its episodes to
    # everyone this feed is shared with.
    sub = db.query(Feed).filter(Feed.url == body.url, Feed.owner_id == primary.owner_id).first()
    if sub:
        if sub.primary_feed_id == feed_id:
            return _feed_out(sub, db, user)
        shared = db.query(FeedShare.id).filter(FeedShare.feed_id == primary.id).first() is not None
        if sub.primary_feed_id is None and not shared:
            # The owner folds one of their own standalone podcasts into this
            # one. Only while nobody else can
            # see this podcast: otherwise the move would hand the standalone's
            # episodes to every sharee.
            sub.primary_feed_id = feed_id
            db.commit()
            db.refresh(sub)
            log.info("Standalone feed %d folded into %d as a supplementary", sub.id, feed_id)
            return _feed_out(sub, db, user)
        raise HTTPException(status_code=409, detail="That feed is already followed on its own. Delete it first if you want it as a supplementary feed.")

    # Fetched BEFORE the row exists: a URL that cannot be read now is refused
    # outright rather than stored and retried by the scheduler forever.
    try:
        metadata = fetch_feed_metadata(body.url, allow_private=(user.role == "admin"))
    except Exception as e:
        raise HTTPException(status_code=422, detail=f"Could not read that feed: {e}")

    sub = Feed(owner_id=primary.owner_id, url=body.url, primary_feed_id=feed_id)
    sub.title = metadata.get("title")
    sub.description = metadata.get("description")
    sub.image_url = metadata.get("image_url")
    sub.website_url = metadata.get("website_url")
    sub.author = metadata.get("author")
    sub.language = metadata.get("language")
    sub.category = metadata.get("category")
    db.add(sub)
    db.commit()
    db.refresh(sub)
    log.info("Supplementary feed linked to %s (id=%d): %s", primary.title or primary.url, feed_id, body.url)
    from app.scheduler import schedule_feed
    schedule_feed(sub.id)
    background_tasks.add_task(_bg_sync, sub.id)
    return _feed_out(sub, db, user)


@router.post("/{feed_id}/import-feed-xml")
async def import_feed_xml(
    feed_id: int,
    user: CurrentUser,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    """Upload an RSS/XML archive file to backfill missing episodes for an existing feed.

    Only episode records are added/updated — no metadata overwrites happen to the feed itself.
    """
    import tempfile
    feed = feed_access(db, user, feed_id, owner="import episodes from a feed file").feed

    _XML_MAX_BYTES = 50 * 1024 * 1024
    content = await file.read(_XML_MAX_BYTES + 1)
    if len(content) > _XML_MAX_BYTES:
        raise HTTPException(status_code=413, detail="XML file too large (limit: 50 MB)")
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".xml", delete=False) as tmp:
            tmp.write(content)
            tmp_path = tmp.name
        added, skipped = sync_feed_episodes(feed, db, parse_url=tmp_path, xml_import=True)
        db.commit()
        count = len(added) if added else 0

        # Recalculate seq numbers and check if any downloaded files need renaming
        from app.routers.episodes import recalc_seq_numbers
        primary_id = feed.primary_feed_id or feed.id
        recalc_seq_numbers(primary_id, db)
        db.commit()

        files_to_rename = db.query(Episode).filter(
            Episode.feed_id == primary_id,
            Episode.filename_outdated == True,
            Episode.file_path != None,
        ).count()

        log.info("Feed XML uploaded for %s (id=%d): %d episode(s) added, %d duplicate(s) excluded, %d file(s) need renaming", feed.title or feed.url, feed_id, count, skipped, files_to_rename)
        return {"added": count, "skipped": skipped, "files_to_rename": files_to_rename}
    except Exception as exc:
        db.rollback()
        log.warning("Failed to parse feed XML for feed %d: %s", feed_id, exc)
        raise HTTPException(status_code=400, detail="Failed to parse feed XML")
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass


@router.post("/{feed_id}/preview-feed-xml")
async def preview_feed_xml(
    feed_id: int,
    user: CurrentUser,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    """Parse an XML file and return collision info without committing anything.

    The file is saved to a temp path and a temp_id is returned so the client
    can follow up with commit-feed-xml once the user resolves each collision.
    """
    feed = feed_access(db, user, feed_id, owner="import episodes from a feed file").feed

    _XML_MAX_BYTES = 50 * 1024 * 1024
    content = await file.read(_XML_MAX_BYTES + 1)
    if not content:
        raise HTTPException(status_code=400, detail="Empty file")
    if len(content) > _XML_MAX_BYTES:
        raise HTTPException(status_code=413, detail="XML file too large (limit: 50 MB)")

    tmp = tempfile.NamedTemporaryFile(suffix=".xml", delete=False)
    try:
        tmp.write(content)
        tmp.close()
        result = preview_xml_collisions(feed, db, tmp.name)
    except Exception as exc:
        try:
            os.unlink(tmp.name)
        except Exception:
            pass
        log.warning("Failed to preview feed XML for feed %d: %s", feed_id, exc)
        raise HTTPException(status_code=400, detail=f"Failed to parse feed XML: {exc}")

    import time as _time
    _sweep_pending_xml(user.id, feed_id)
    temp_id = str(_uuid.uuid4())
    _pending_xml_imports[temp_id] = (tmp.name, user.id, feed_id, _time.monotonic())
    return {"temp_id": temp_id, **result}


@router.post("/{feed_id}/commit-feed-xml")
async def commit_feed_xml(
    feed_id: int,
    body: _CommitXmlBody,
    user: CurrentUser,
    db: Session = Depends(get_db),
):
    """Apply a collision-reviewed XML import.

    resolutions maps each collision key (incoming GUID) to one of:
      "keep_existing" — skip the incoming episode
      "use_imported"  — update the existing episode in-place with the imported data
      "keep_both"     — add both; tag the newer one with [dupe]
    """
    feed = feed_access(db, user, feed_id, owner="import episodes from a feed file").feed

    entry = _pending_xml_imports.pop(body.temp_id, None)
    # Bound to the account and feed that previewed it.
    if not entry or entry[1] != user.id or entry[2] != feed_id or not os.path.exists(entry[0]):
        if entry:
            _drop_pending_xml_path(entry[0])
        raise HTTPException(status_code=400, detail="Import session expired or not found")
    tmp_path = entry[0]

    try:
        added, skipped = sync_feed_episodes(
            feed, db, parse_url=tmp_path, xml_import=True, resolutions=body.resolutions
        )
        db.commit()
        count = len(added) if added else 0

        from app.routers.episodes import recalc_seq_numbers
        primary_id = feed.primary_feed_id or feed.id
        recalc_seq_numbers(primary_id, db)
        db.commit()

        files_to_rename = db.query(Episode).filter(
            Episode.feed_id == primary_id,
            Episode.filename_outdated == True,
            Episode.file_path != None,
        ).count()

        log.info(
            "Feed XML committed for %s (id=%d): %d added, %d skipped, %d file(s) need renaming",
            feed.title or feed.url, feed_id, count, skipped, files_to_rename,
        )
        return {"added": count, "skipped": skipped, "files_to_rename": files_to_rename}
    except Exception as exc:
        db.rollback()
        log.warning("Failed to commit feed XML for feed %d: %s", feed_id, exc)
        raise HTTPException(status_code=400, detail="Failed to import feed XML")
    finally:
        try:
            os.unlink(tmp_path)
        except Exception:
            pass


@router.get("/{feed_id}/cleanup-preview")
def cleanup_preview(feed_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    """Return how many files would be deleted by cleanup without deleting them."""
    from app.cleanup import preview_keep_latest_cleanup
    feed_access(db, user, feed_id, perm="can_manage_files")
    return preview_keep_latest_cleanup(feed_id, db)


@router.post("/{feed_id}/autoclean/run")
def run_feed_autoclean(feed_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    """Immediately run auto-cleanup for a specific feed."""
    from app.cleanup import run_keep_latest_cleanup
    from app.activity import mark_autoclean_start, mark_autoclean_done
    feed_access(db, user, feed_id, perm="can_manage_files")
    mark_autoclean_start()
    try:
        deleted = run_keep_latest_cleanup(feed_id, db)
    finally:
        mark_autoclean_done()
    return {"deleted": len(deleted)}


@router.post("/from-xml", response_model=FeedOut, status_code=201)
async def create_feed_from_xml(
    user: CurrentUser,
    file: UploadFile = File(...),
    title_override: Optional[str] = Form(None),
    allow_existing_folder: bool = Form(False),
    db: Session = Depends(get_db),
):
    """Create a new podcast feed by uploading a local RSS/XML file.

    Parses feed-level metadata and all episodes from the file.  A synthetic
    ``local:<uuid>`` URL is assigned so the feed never tries to sync from a
    network address.
    """
    import tempfile
    import uuid as _uuid
    import feedparser

    _XML_MAX_BYTES = 50 * 1024 * 1024
    content = await file.read(_XML_MAX_BYTES + 1)
    if not content:
        raise HTTPException(status_code=400, detail="Empty file")
    if len(content) > _XML_MAX_BYTES:
        raise HTTPException(status_code=413, detail="XML file too large (limit: 50 MB)")

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".xml", delete=False) as tmp:
            tmp.write(content)
            tmp_path = tmp.name

        # Parse feed-level metadata
        parsed = feedparser.parse(tmp_path)
        if parsed.get("bozo") and not parsed.entries:
            exc = parsed.get("bozo_exception")
            raise HTTPException(status_code=400, detail=f"Invalid RSS/XML file: {exc}")

        fi = parsed.feed
        feed_title = (title_override.strip() if title_override else None) or getattr(fi, "title", None) or "Imported Podcast"
        description = getattr(fi, "description", None) or getattr(fi, "subtitle", None)
        author = (getattr(fi, "author", None) or getattr(fi, "itunes_author", None) or "").strip() or None
        website_url = getattr(fi, "link", None)
        language = getattr(fi, "language", None)

        # Image URL (handles RSS <image>, Atom <logo>, iTunes <itunes:image>)
        image_url = None
        img = getattr(fi, "image", None)
        if img:
            image_url = getattr(img, "href", None) or getattr(img, "url", None)
        if not image_url:
            itunes_img = getattr(fi, "itunes_image", None)
            if itunes_img:
                image_url = (getattr(itunes_img, "href", None)
                             or (itunes_img if isinstance(itunes_img, str) else None))

        # Check for folder-name conflict before committing anything
        if not allow_existing_folder:
            existing_folder = _existing_folder_conflict(feed_title, db, user)
            if existing_folder:
                path, file_count = existing_folder
                raise HTTPException(
                    status_code=409,
                    detail={
                        "message": (
                            f'A folder named "{feed_title}" already exists and contains '
                            f'{file_count} file{"" if file_count == 1 else "s"}. Choose a '
                            "different name, or use this folder anyway."
                        ),
                        "conflict_title": feed_title,
                        "folder_conflict": True,
                        "folder_path": path,
                        "file_count": file_count,
                    },
                )
        conflict = _check_title_conflict(feed_title, db, user.id)
        if conflict:
            raise HTTPException(
                status_code=409,
                detail={"message": "A podcast with this name already exists.", "conflict_title": feed_title},
            )

        # Unique local URL — retry on collision (astronomically unlikely)
        local_url = f"local:{_uuid.uuid4().hex[:16]}"
        while db.query(Feed).filter(Feed.url == local_url).first():
            local_url = f"local:{_uuid.uuid4().hex[:16]}"

        feed = Feed(
            owner_id=user.id,
            url=local_url,
            title=feed_title,
            description=description,
            image_url=image_url,
            website_url=website_url,
            author=author,
            language=language,
        )
        db.add(feed)
        db.flush()

        # Parse and insert all episodes from the XML
        added, skipped = sync_feed_episodes(feed, db, parse_url=tmp_path)
        feed.initial_sync_complete = True
        db.commit()

        from app.routers.episodes import recalc_seq_numbers
        recalc_seq_numbers(feed.id, db)
        db.commit()
        db.refresh(feed)

        log.info(
            "Feed created from XML: '%s' (id=%d) — %d episode(s) added, %d skipped",
            feed.title, feed.id, len(added or []), skipped,
        )
        return _feed_out(feed, db, user)

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        log.error("create_feed_from_xml failed: %s", e)
        raise HTTPException(status_code=400, detail=f"Failed to parse RSS/XML: {e}")
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass


@router.post("/opml", status_code=200)
async def import_opml(
    background_tasks: BackgroundTasks,
    user: CurrentUser,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    """Import feeds from an OPML file. Returns counts of added/skipped/failed feeds."""
    import xml.etree.ElementTree as ET

    # The other XML upload routes all cap their read; this one did not, so an
    # upload of any size went straight into memory and then into the parser. An
    # OPML file is a list of feed URLs — 5 MB is already an implausibly large one.
    _OPML_MAX_BYTES = 5 * 1024 * 1024
    content = await file.read(_OPML_MAX_BYTES + 1)
    if len(content) > _OPML_MAX_BYTES:
        log.warning("OPML upload rejected: file too large (>%d bytes)", _OPML_MAX_BYTES)
        raise HTTPException(status_code=413, detail="OPML file too large (max 5 MB)")
    try:
        root = ET.fromstring(content)
    except ET.ParseError as exc:
        log.warning("Invalid OPML/XML upload: %s", exc)
        raise HTTPException(status_code=400, detail="Invalid OPML/XML file")

    # {*} matches any namespace including none, so concatenating both patterns
    # would double-count standard (no-namespace) outlines — deduplicate by identity.
    _seen: set[int] = set()
    outlines = []
    for el in root.findall(".//{*}outline") + root.findall(".//outline"):
        if id(el) not in _seen:
            _seen.add(id(el))
            outlines.append(el)
    added = skipped = failed = 0
    results: list[dict] = []
    for outline in outlines:
        xml_url = outline.get("xmlUrl") or outline.get("xmlurl")
        if not xml_url:
            continue
        xml_url = xml_url.strip()
        if not xml_url:
            continue
        opml_title = (outline.get("text") or outline.get("title") or "").strip() or None
        existing = db.query(Feed).filter(Feed.url == xml_url, Feed.owner_id == user.id).first()
        if existing:
            skipped += 1
            results.append({"status": "skipped", "title": existing.title or opml_title or xml_url})
            continue
        try:
            resolved = resolve_feed_url(xml_url)
            # Check again with resolved URL
            existing2 = db.query(Feed).filter(Feed.url == resolved, Feed.owner_id == user.id).first()
            if existing2:
                skipped += 1
                results.append({"status": "skipped", "title": existing2.title or opml_title or resolved})
                continue
            # Add feed without blocking on metadata fetch — the background sync will
            # populate title, description, image, and episodes.
            feed = Feed(owner_id=user.id, url=resolved, title=opml_title)
            db.add(feed)
            db.commit()
            db.refresh(feed)
            from app.scheduler import schedule_feed
            from app.activity import mark_sync_queued
            schedule_feed(feed.id)
            mark_sync_queued(feed.id)
            background_tasks.add_task(_bg_sync, feed.id)
            added += 1
            results.append({"status": "added", "title": opml_title or resolved})
        except Exception as e:
            db.rollback()
            failed += 1
            results.append({"status": "failed", "title": opml_title or xml_url, "error": str(e)})
    log.info("OPML import complete: %d added, %d skipped, %d failed", added, skipped, failed)
    return {"added": added, "skipped": skipped, "failed": failed, "results": results}


@router.delete("/{feed_id}/supplementary/{sub_id}", status_code=204)
def remove_supplementary(feed_id: int, sub_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    feed_access(db, user, feed_id, perm="can_manage_feed")
    sub = db.query(Feed).filter(Feed.id == sub_id, Feed.primary_feed_id == feed_id).first()
    if not sub:
        raise HTTPException(status_code=404, detail="Supplementary feed not found")
    sub.primary_feed_id = None  # unlink; keep the feed and its episodes
    db.commit()
    log.info("Supplementary feed unlinked: id=%d from primary id=%d", sub_id, feed_id)
