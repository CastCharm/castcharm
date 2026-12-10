import logging
import os
from datetime import datetime
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, File
from app.downloader import enqueue_download
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import or_
from sqlalchemy.orm import Session, joinedload

from app.database import get_db
from app.models import Episode, EpisodeUserState, Feed, User
from app.limits import MAX_BULK_IDS, MAX_PAGE_SIZE, MAX_SEARCH_LEN
from app.utils import get_group_feed_ids
from app.schemas import EpisodeOut
from app.users import user_settings_for, CurrentUser
from app.access import accessible_feed_ids, episode_access, episodes_access, feed_access, permissions_by_feed
from app.paths import open_for_writing
from app.user_state import (
    apply_state, get_state, join_state, load_states, set_played, set_progress, user_state,
)

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/episodes", tags=["episodes"])


def _lnds_indices(values: list[int]) -> set[int]:
    """Indices of one longest non-decreasing subsequence of *values*.

    Used to decide which episode_number values are "in sequence" and may be
    honoured for gap preservation.  O(n log n) patience sort.
    """
    import bisect
    if not values:
        return set()
    tails: list[int] = []          # tails[k] = smallest tail value of a run of length k+1
    tails_idx: list[int] = []      # index into values of that tail
    prev = [-1] * len(values)
    for i, v in enumerate(values):
        k = bisect.bisect_right(tails, v)
        if k == len(tails):
            tails.append(v)
            tails_idx.append(i)
        else:
            tails[k] = v
            tails_idx[k] = i
        prev[i] = tails_idx[k - 1] if k > 0 else -1
    out: set[int] = set()
    i = tails_idx[-1]
    while i != -1:
        out.add(i)
        i = prev[i]
    return out


def episode_order_key():
    """The one ordering that means "oldest first" everywhere numbering happens:
    published date, then the feed's own episode number, then insertion order.
    Undated episodes sort last."""
    return (
        Episode.published_at.asc().nullslast(),
        Episode.episode_number.asc().nullslast(),
        Episode.id.asc(),
    )


def recalc_seq_numbers(primary_feed_id: int, db: Session) -> None:
    """Reassign sequential episode numbers across all non-hidden episodes in a podcast group.

    Oldest episode = episode_number_start, then +1 for each successive episode.
    Locked episodes keep their manually-set seq_number; nobody else may reuse
    that value.  Episodes whose own episode_number sits on the longest
    non-decreasing run of numbers keep that number (gaps preserved); numbers
    that fall outside the run — a stray ID3 track number, a year mistaken for
    an episode — are ignored and the episode is numbered positionally.
    Any episode whose seq_number changes while it has a downloaded file is
    flagged with filename_outdated = True.
    """
    primary = db.query(Feed).filter(Feed.id == primary_feed_id).first()
    start = (primary.episode_number_start or 1) if primary else 1

    all_feed_ids = get_group_feed_ids(db, primary_feed_id)

    visible = (
        db.query(Episode)
        .filter(Episode.feed_id.in_(all_feed_ids), Episode.hidden.is_(False))
        .order_by(*episode_order_key())
        .all()
    )

    # Which episode_number values are trustworthy for gap preservation?
    # Implausibly large values (a 4-digit year, an enclosure size) never are.
    n_visible = len(visible)
    plausible_max = max(1000, n_visible * 3)
    numbered = [(i, ep.episode_number) for i, ep in enumerate(visible)
                if ep.episode_number is not None and 0 < ep.episode_number <= plausible_max]
    in_seq = _lnds_indices([n for _, n in numbered])
    honour: set[int] = {numbered[k][0] for k in in_seq}

    # Numbers pinned by locks may not be handed out to anyone else.
    used: set[int] = {ep.seq_number for ep in visible if ep.seq_number_locked and ep.seq_number is not None}

    counter = start
    for i, ep in enumerate(visible):
        if ep.seq_number_locked:
            counter = max(counter, (ep.seq_number or 0) + 1)
            continue
        if i in honour:
            new_num = max(counter, ep.episode_number)
        else:
            new_num = counter
        while new_num in used:
            new_num += 1
        used.add(new_num)
        counter = new_num + 1
        if ep.seq_number != new_num:
            ep.seq_number = new_num
            if ep.file_path and os.path.exists(ep.file_path):
                ep.filename_outdated = True

    # Clear seq_number for hidden (non-locked) episodes
    hidden = (
        db.query(Episode)
        .filter(
            Episode.feed_id.in_(all_feed_ids),
            Episode.hidden.is_(True),
            Episode.seq_number_locked.is_(False),
        )
        .all()
    )
    for ep in hidden:
        ep.seq_number = None

    db.flush()


def _ep_out(ep: Episode, state: EpisodeUserState | None = None) -> EpisodeOut:
    """Serialise an episode for the caller. *state* is the caller's own
    listening row (or None = never played); the shared row carries none."""
    out = EpisodeOut.model_validate(ep)
    apply_state(out, state)
    if ep.feed:
        out.feed_title = ep.feed.title
        # Our own cover endpoint, never the feed's RSS artwork URL. Handing that
        # out made every episode row fetch art from the podcast host directly,
        # which disclosed the user's IP and reading habits to a third party — one
        # feed page here issued 305 such requests. Resolved through the shared
        # helper, which is cached per feed: the folder lookup behind it costs a
        # settings query, and this runs once per episode.
        from app.routers.feeds import feed_cover_url
        from sqlalchemy.orm import object_session
        out.feed_image_url = feed_cover_url(ep.feed, object_session(ep))
    # Our local art sidecar, or nothing — never the RSS episode image URL.
    # Passing that through is what kept episode rows fetching art from podcast
    # hosts; it is also frequently not an image at all (This American Life's
    # feed gives its own home page here, which the browser blocks as an opaque
    # response). Rows without a sidecar fall back to the feed cover, which is
    # served from here too.
    if not ep.custom_image_url:
        art_path = os.path.splitext(ep.file_path)[0] + ".jpg" if ep.file_path else None
        out.episode_image_url = (
            f"/api/episodes/{ep.id}/cover.jpg"
            if art_path and os.path.exists(art_path)
            else None
        )
    # Flag downloaded episodes whose file has gone missing from disk
    if ep.status == "downloaded" and ep.file_path and not os.path.exists(ep.file_path):
        out.file_missing = True
    return out


def episode_outs(episodes: list[Episode], db: Session, user: User,
                 states: dict | None = None) -> list[EpisodeOut]:
    """*episodes* as *user* sees them: their own listening state, what they
    may do with each, and nothing a sharee must not see. Pass *states*
    (episode id -> row) when they were loaded already."""
    from app.access import redact_for_sharee
    from app.routers.player import effective_play_order
    if states is None:
        states = load_states(db, user.id, [e.id for e in episodes])
    perms = permissions_by_feed(db, user, [e.feed_id for e in episodes])
    # The web player decides from this whether "what plays next" follows the
    # feed, so it is the same order the player itself uses: the feed's own,
    # else this listener's default.
    feeds = {e.feed_id: e.feed for e in episodes if e.feed}
    play_order = {fid: effective_play_order(f, db, user) for fid, f in feeds.items()}
    outs = []
    for ep in episodes:
        o = _ep_out(ep, states.get(ep.id))
        o.feed_play_order = play_order.get(ep.feed_id)
        o.permissions = perms.get(ep.feed_id, {})
        outs.append(redact_for_sharee(o, o.permissions))
    return outs


def _out_for(ep: Episode, db: Session, user: User, state=False) -> EpisodeOut:
    """One episode; *state* when the caller already has the listener's row."""
    return episode_outs([ep], db, user, None if state is False else {ep.id: state})[0]


def _unlink_owned_file(ep: Episode, db: Session) -> None:
    """Remove an episode's file and sidecars — but only when the path is the
    podcast owner's to remove. A row pointing elsewhere (another account's
    folder, an in-place import source) is reset without touching the disk."""
    from app.paths import file_belongs_to
    if not ep.file_path:
        return
    if not file_belongs_to(ep.file_path, ep.feed, db):
        log.warning("Not deleting %s for episode %d: outside the owner's folder", ep.file_path, ep.id)
        return
    if os.path.exists(ep.file_path):
        os.remove(ep.file_path)
    base = os.path.splitext(ep.file_path)[0]
    for sidecar in (ep.file_path + ".xml", base + ".jpg", base + ".png", base + ".webp"):
        if os.path.exists(sidecar):
            os.remove(sidecar)


def _assert_file_in_base(file_path: str, ep: Episode, db: Session) -> str:
    """Raise 403 if file_path escapes the feed OWNER's sandbox (symlinks
    resolved). Defense-in-depth: even if a stale DB row somehow contains a
    path outside the managed folder, we refuse to serve it. Returns the real path."""
    from app.paths import assert_within_owner_root
    return assert_within_owner_root(file_path, ep.feed, db)


# A downloaded file holds whatever bytes the feed's server sent, and its
# declared type comes from the RSS. Served from this origin as text/html or
# JavaScript it would run as CastCharm, with the viewer's session. So only
# audio and video types are passed through, and the page is sandboxed anyway.
_FILE_CSP = "sandbox; default-src 'none'; media-src 'self'"


def _playable_type(declared: Optional[str]) -> str:
    kind = (declared or "").split(";")[0].strip().lower()
    return kind if kind.split("/")[0] in ("audio", "video") and "/" in kind else "audio/mpeg"


@router.get("/{episode_id}/file")
def serve_episode_file(episode_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    """The downloaded file, as a browser download."""
    from fastapi.responses import FileResponse
    ep, _ = episode_access(db, user, episode_id)
    if not ep.file_path or not os.path.exists(ep.file_path):
        raise HTTPException(status_code=404, detail="File not found on disk")
    return FileResponse(
        path=_assert_file_in_base(ep.file_path, ep, db),
        filename=os.path.basename(ep.file_path),
        media_type="application/octet-stream",
        headers={"Content-Security-Policy": _FILE_CSP},
    )


@router.get("/{episode_id}/stream")
def stream_episode(episode_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    """Stream the audio file inline (supports HTTP range requests for seeking).

    If the episode is downloaded, serves the local file directly.
    Otherwise redirects to the original RSS enclosure URL so the client can
    stream from the source without a round-trip through the server.
    """
    from fastapi.responses import FileResponse, RedirectResponse
    ep, access = episode_access(db, user, episode_id)
    if ep.file_path and os.path.exists(ep.file_path):
        return FileResponse(
            path=_assert_file_in_base(ep.file_path, ep, db),
            media_type=_playable_type(ep.enclosure_type),
            headers={"Content-Disposition": "inline", "Content-Security-Policy": _FILE_CSP},
        )
    if ep.enclosure_url and access.is_owner:
        # The redirect hands the client the enclosure URL, which for a paid
        # feed is a secret: only the owner gets it.
        return RedirectResponse(url=ep.enclosure_url, status_code=302)
    raise HTTPException(status_code=404, detail="No local file and no enclosure URL for this episode")


@router.get("/{episode_id}/cover.jpg")
def get_episode_cover(episode_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    """Serve the local art sidecar for an episode."""
    from fastapi.responses import FileResponse
    ep, _ = episode_access(db, user, episode_id)
    if not ep.file_path:
        raise HTTPException(status_code=404, detail="No local art found")
    art_path = os.path.splitext(ep.file_path)[0] + ".jpg"
    if os.path.exists(art_path):
        return FileResponse(_assert_file_in_base(art_path, ep, db), media_type="image/jpeg")
    raise HTTPException(status_code=404, detail="No local art found")


@router.get("", response_model=list[EpisodeOut])
def list_episodes(
    user: CurrentUser,
    status: str | None = None,
    feed_id: int | None = None,
    include_hidden: bool = False,
    search: str | None = Query(None, max_length=MAX_SEARCH_LEN),
    limit: int = Query(50, ge=1, le=MAX_PAGE_SIZE),
    offset: int = Query(0, ge=0),
    download_since: Optional[datetime] = None,
    published_since: Optional[datetime] = None,
    played: Optional[bool] = None,
    sort: str | None = None,
    db: Session = Depends(get_db),
):
    """List episodes, newest first (``sort=published_asc`` for oldest first).

    ``played``, ``published_since`` and ``sort=published_asc`` let a client ask
    for "unplayed, published in the last N days, oldest first" in one call.

    An over-large limit is rejected with a 422 rather than quietly trimmed, so a
    caller always knows how much of the collection it actually received. See
    app/limits.py for where the ceiling comes from; it sits above anything either
    front-end asks for, so only an API client walking the whole library has to
    paginate. Unbounded, a single ?limit=1000000 was a million ORM objects and up
    to two million filesystem stats inside _ep_out.
    """
    q = db.query(Episode).options(joinedload(Episode.feed))
    if status:
        q = q.filter(Episode.status == status)
    if feed_id:
        feed_access(db, user, feed_id)          # 404 when not visible
        q = q.filter(Episode.feed_id == feed_id)
    else:
        q = q.filter(Episode.feed_id.in_(accessible_feed_ids(db, user)))
    if not include_hidden:
        q = q.filter(Episode.hidden.is_(False))
    if search:
        pat = f"%{search}%"
        q = q.filter(or_(Episode.title.ilike(pat), Episode.description.ilike(pat)))
    if download_since is not None:
        q = q.filter(Episode.download_date >= download_since)
    if published_since is not None:
        q = q.filter(Episode.published_at >= published_since)
    if played is not None:
        us = user_state(user.id)
        q = join_state(q, us).filter(us.is_played if played else us.unplayed)
    if sort == "published_asc":
        episodes = q.order_by(*episode_order_key()).offset(offset).limit(limit).all()
    elif sort == "download_date":
        episodes = q.order_by(Episode.download_date.desc().nullslast(), Episode.id.desc()).offset(offset).limit(limit).all()
    elif status in ("queued", "downloading"):
        episodes = q.order_by(Episode.queued_at.asc().nullslast(), Episode.id.asc()).offset(offset).limit(limit).all()
    else:
        episodes = q.order_by(Episode.published_at.desc()).offset(offset).limit(limit).all()
    return episode_outs(episodes, db, user)


@router.post("/cancel-queued")
def cancel_queued(user: CurrentUser, db: Session = Depends(get_db)):
    episodes = db.query(Episode).filter(
        Episode.status == "queued", Episode.feed_id.in_(accessible_feed_ids(db, user, perm="can_download"))).all()
    for ep in episodes:
        ep.status = "pending"
    db.commit()
    log.info("Cancelled %d queued download(s)", len(episodes))
    return {"cancelled": len(episodes)}


@router.post("/cancel-all")
def cancel_all(user: CurrentUser, db: Session = Depends(get_db)):
    """Cancel all queued and actively downloading episodes."""
    from app.downloader import request_cancel
    mine = accessible_feed_ids(db, user, perm="can_download")
    downloading = db.query(Episode).filter(Episode.status == "downloading", Episode.feed_id.in_(mine)).all()
    for ep in downloading:
        request_cancel(ep.id)
        ep.status = "pending"
    queued = db.query(Episode).filter(Episode.status == "queued", Episode.feed_id.in_(mine)).all()
    for ep in queued:
        request_cancel(ep.id)  # stop any already-spawned background task from starting
        ep.status = "pending"
    db.commit()
    total = len(downloading) + len(queued)
    log.info("Cancelled all: %d downloading, %d queued", len(downloading), len(queued))
    return {"cancelled": total}


@router.post("/download-all")
def queue_all_downloads(user: CurrentUser, db: Session = Depends(get_db)):
    episodes = (
        db.query(Episode)
        .filter(
            Episode.status.in_(["pending", "failed"]),
            Episode.hidden.is_(False),
            Episode.enclosure_url.isnot(None),
            Episode.feed_id.in_(accessible_feed_ids(db, user, perm="can_download")),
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

    log.info("Download all: queued %d episodes", len(episodes))
    for ep in episodes:
        enqueue_download(ep.id)

    return {"queued": len(episodes)}


@router.post("/download-unplayed")
def queue_unplayed_downloads(user: CurrentUser, db: Session = Depends(get_db)):
    us = user_state(user.id)
    episodes = (
        join_state(db.query(Episode), us)
        .filter(
            Episode.status.in_(["pending", "failed"]),
            Episode.hidden.is_(False),
            Episode.enclosure_url.isnot(None),
            Episode.feed_id.in_(accessible_feed_ids(db, user, perm="can_download")),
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

    log.info("Download unplayed: queued %d episodes", len(episodes))
    for ep in episodes:
        enqueue_download(ep.id)

    return {"queued": len(episodes)}


@router.get("/active-progress")
def get_active_progress(user: CurrentUser, db: Session = Depends(get_db)):
    """Return in-memory download progress for the caller's active downloads.

    Returns a dict of {episode_id_str: progress_int} so it can be serialised
    as JSON (JSON keys must be strings).  Values are 0-100 integers.
    """
    from app.downloader import get_active_progress as _get_progress
    progress = _get_progress()
    if not progress:
        return {}
    visible = {e for (e,) in db.query(Episode.id).filter(
        Episode.id.in_(list(progress)), Episode.feed_id.in_(accessible_feed_ids(db, user))).all()}
    return {str(k): v for k, v in progress.items() if k in visible}


class SuggestionsOut(BaseModel):
    short: list[EpisodeOut] = []       # <= 15 min
    medium: list[EpisodeOut] = []      # 15–30 min
    long: list[EpisodeOut] = []        # 30–60 min
    extra_long: list[EpisodeOut] = []  # > 60 min


@router.get("/suggestions", response_model=SuggestionsOut)
def get_suggestions(user: CurrentUser, db: Session = Depends(get_db)):
    """Return up to 3 diverse downloaded, unplayed episodes per duration category."""
    import random
    from app.utils import parse_duration_seconds

    if not user_settings_for(user.id, db).show_suggested_listening:
        return SuggestionsOut()

    # Only the three columns the bucketing actually needs. This runs on every
    # dashboard load, and it has to consider the whole eligible library to pick
    # from it — so the thing to control is the per-row cost, not the row count.
    # Materialising full ORM objects here (with the feed eagerly joined, and
    # _ep_out's filesystem stats behind them) meant loading an entire library to
    # keep twelve episodes.
    us = user_state(user.id)
    candidates = (
        join_state(db.query(Episode.id, Episode.feed_id, Episode.duration), us)
        .filter(
            Episode.status == "downloaded",
            Episode.hidden.is_(False),
            Episode.duration.isnot(None),
            Episode.feed_id.in_(accessible_feed_ids(db, user)),
            us.unplayed,
        )
        .all()
    )

    short, medium, long, extra_long = [], [], [], []
    for ep_id, feed_id, duration in candidates:
        secs = parse_duration_seconds(duration)
        if secs < 60:
            continue
        mins = secs / 60
        if mins <= 15:
            short.append((ep_id, feed_id))
        elif mins <= 30:
            medium.append((ep_id, feed_id))
        elif mins <= 60:
            long.append((ep_id, feed_id))
        else:
            extra_long.append((ep_id, feed_id))

    def _pick_diverse(pool: list[tuple[int, int]], n: int = 3) -> list[int]:
        """Choose up to n episode ids, preferring one per feed."""
        if not pool:
            return []
        random.shuffle(pool)
        picked: list[int] = []
        seen_feeds: set[int] = set()
        for ep_id, feed_id in pool:
            if feed_id not in seen_feeds and len(picked) < n:
                picked.append(ep_id)
                seen_feeds.add(feed_id)
        if len(picked) < n:
            already = set(picked)
            for ep_id, _feed_id in pool:
                if ep_id not in already and len(picked) < n:
                    picked.append(ep_id)
        return picked

    buckets = {
        "short": _pick_diverse(short),
        "medium": _pick_diverse(medium),
        "long": _pick_diverse(long),
        "extra_long": _pick_diverse(extra_long),
    }

    # One query for the twelve chosen rows, rather than having loaded everything.
    chosen_ids = [ep_id for ids in buckets.values() for ep_id in ids]
    by_id = {}
    if chosen_ids:
        rows = (db.query(Episode)
                .options(joinedload(Episode.feed))
                .filter(Episode.id.in_(chosen_ids))
                .all())
        by_id = {o.id: o for o in episode_outs(rows, db, user)}

    return SuggestionsOut(
        **{name: [by_id[i] for i in ids if i in by_id] for name, ids in buckets.items()}
    )


@router.get("/continue-listening", response_model=list[EpisodeOut])
def continue_listening(
    user: CurrentUser,
    limit: int = Query(10, ge=1, le=100),
    db: Session = Depends(get_db),
):
    """Return episodes that have been started but not finished, newest activity first.

    Driven from the caller's state rows (ix_eus_user_activity) rather than a
    scan of episodes: "what have I started" is a question about my activity.
    """
    rows = (
        db.query(Episode, EpisodeUserState)
        .join(EpisodeUserState, EpisodeUserState.episode_id == Episode.id)
        .options(joinedload(Episode.feed))
        .filter(
            EpisodeUserState.user_id == user.id,
            EpisodeUserState.played.is_(False),
            EpisodeUserState.play_position_seconds > 0,
            Episode.status == "downloaded",
            Episode.hidden.is_(False),
            Episode.feed_id.in_(accessible_feed_ids(db, user)),
        )
        .order_by(EpisodeUserState.last_played_at.desc())
        .limit(limit)
        .all()
    )
    return episode_outs([ep for ep, _ in rows], db, user, {ep.id: st for ep, st in rows})


@router.get("/{episode_id}", response_model=EpisodeOut)
def get_episode(episode_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    ep, _ = episode_access(db, user, episode_id)
    return _out_for(ep, db, user)


@router.post("/{episode_id}/download", response_model=EpisodeOut)
def queue_download(episode_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    ep, _ = episode_access(db, user, episode_id, perm="can_download")
    if ep.status == "downloaded":
        raise HTTPException(status_code=409, detail="Episode already downloaded")
    if ep.status in ("queued", "downloading"):
        raise HTTPException(status_code=409, detail="Episode is already queued or downloading")

    ep.status = "queued"
    ep.queued_at = datetime.utcnow()
    ep.error_message = None
    db.commit()
    db.refresh(ep)

    log.info("Download queued: '%s' (ep %d, feed: %s)", ep.title or "Untitled", episode_id, ep.feed.title if ep.feed else "?")
    enqueue_download(episode_id)
    return _out_for(ep, db, user)


@router.post("/{episode_id}/retry", response_model=EpisodeOut)
def retry_download(episode_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    ep, _ = episode_access(db, user, episode_id, perm="can_download")
    if ep.status not in ("failed", "pending", "skipped"):
        raise HTTPException(status_code=409, detail="Episode cannot be retried in its current state")

    ep.status = "queued"
    ep.queued_at = datetime.utcnow()
    ep.error_message = None
    ep.download_progress = 0
    db.commit()
    db.refresh(ep)

    log.info("Download retry queued: '%s' (ep %d)", ep.title or "Untitled", episode_id)
    enqueue_download(episode_id)
    return _out_for(ep, db, user)


@router.post("/{episode_id}/cancel", response_model=EpisodeOut)
def cancel_episode(episode_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    """Cancel a queued or actively downloading episode, returning it to pending."""
    from app.downloader import request_cancel
    ep, _ = episode_access(db, user, episode_id, perm="can_download")
    if ep.status not in ("queued", "downloading"):
        raise HTTPException(status_code=409, detail="Episode is not queued or downloading")
    request_cancel(episode_id)  # safe for both queued and downloading
    ep.status = "pending"
    ep.error_message = None
    ep.download_progress = 0
    db.commit()
    db.refresh(ep)
    log.info("Download cancelled: '%s' (ep %d)", ep.title or "Untitled", episode_id)
    return _out_for(ep, db, user)


@router.delete("/{episode_id}/file", response_model=EpisodeOut)
def delete_file(episode_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    ep, _ = episode_access(db, user, episode_id, perm="can_manage_files")
    _unlink_owned_file(ep, db)

    ep.status = "pending"
    ep.file_path = None
    ep.file_size = None
    ep.download_date = None
    ep.download_progress = 0
    db.commit()
    db.refresh(ep)
    log.info("File deleted for episode: '%s' (ep %d)", ep.title or "Untitled", episode_id)
    return _out_for(ep, db, user)


class SetNumberBody(BaseModel):
    seq_number: int | None = None  # None = clear manual override


class SetImageBody(BaseModel):
    # Bounded because this is stored: without a limit a client can write an
    # arbitrarily large string into the database and it stays there, which on a
    # small box is a disk-space problem that outlives the request.
    url: str | None = Field(default=None, max_length=2048)  # None = clear custom image


@router.post("/{episode_id}/set-number", response_model=EpisodeOut)
def set_episode_number(episode_id: int, body: SetNumberBody, user: CurrentUser, db: Session = Depends(get_db)):
    ep, _ = episode_access(db, user, episode_id, perm="can_edit_metadata")

    if body.seq_number is None:
        # Clear the lock; let recalc assign automatically
        ep.seq_number_locked = False
    else:
        ep.seq_number = body.seq_number
        ep.seq_number_locked = True
        if ep.file_path and os.path.exists(ep.file_path):
            ep.filename_outdated = True

    db.flush()
    primary_id = ep.feed.primary_feed_id or ep.feed_id
    recalc_seq_numbers(primary_id, db)
    db.commit()
    db.refresh(ep)
    log.info("Episode number set: '%s' (ep %d) → %s", ep.title or "Untitled", episode_id, body.seq_number)
    return _out_for(ep, db, user)


@router.post("/{episode_id}/set-image", response_model=EpisodeOut)
def set_episode_image(episode_id: int, body: SetImageBody, user: CurrentUser, db: Session = Depends(get_db)):
    ep, _ = episode_access(db, user, episode_id, perm="can_edit_metadata")
    from app.access import assert_url_allowed
    assert_url_allowed(body.url, "Image URL")
    ep.custom_image_url = body.url or None
    db.commit()
    db.refresh(ep)
    return _out_for(ep, db, user)


@router.post("/{episode_id}/upload-image", response_model=EpisodeOut)
async def upload_episode_image(
    episode_id: int,
    user: CurrentUser,
    image: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    """Upload an image file to use as episode cover art."""
    ep, _ = episode_access(db, user, episode_id, perm="can_edit_metadata")
    if not ep.file_path:
        raise HTTPException(status_code=400, detail="Episode has no downloaded file")
    _assert_file_in_base(ep.file_path, ep, db)

    art_path = os.path.splitext(ep.file_path)[0] + ".jpg"
    try:
        contents = await image.read(10 * 1024 * 1024 + 1)  # read up to 10 MB + 1 byte
        if len(contents) > 10 * 1024 * 1024:
            log.warning("Episode cover upload rejected: file too large (%d bytes) for ep %d", len(contents), episode_id)
            raise HTTPException(status_code=413, detail="Image too large (max 10 MB)")
        # Validate that the upload is actually an image
        import io
        from PIL import Image as _Img
        try:
            with _Img.open(io.BytesIO(contents)) as img:
                img.verify()
        except Exception:
            log.warning("Episode cover upload rejected: not a valid image for ep %d", episode_id)
            raise HTTPException(status_code=400, detail="File is not a valid image")
        os.makedirs(os.path.dirname(art_path), exist_ok=True)
        with open_for_writing(art_path, "wb") as f:
            f.write(contents)
    except HTTPException:
        raise
    except Exception as exc:
        log.error("Failed to save episode cover for ep %d: %s", episode_id, exc)
        raise HTTPException(status_code=500, detail="Failed to save image")

    # Clear any URL-based override so the local sidecar takes effect
    ep.custom_image_url = None
    db.commit()
    db.refresh(ep)
    log.info("Episode cover art uploaded: '%s' (ep %d)", ep.title or "Untitled", episode_id)
    return _out_for(ep, db, user)


class SetID3TagsBody(BaseModel):
    # Same reasoning as SetImageBody: this dict is persisted as JSON on the episode
    # row, so its size is a lasting cost rather than a momentary one.
    tags: dict[str, str] | None = None  # None = clear all overrides

    @field_validator("tags")
    @classmethod
    def _bound_tags(cls, v: dict[str, str] | None) -> dict[str, str] | None:
        if v is None:
            return v
        if len(v) > 64:
            raise ValueError("Too many tags (max 64)")
        for key, value in v.items():
            if len(key) > 128 or len(value) > 2048:
                raise ValueError(f"Tag '{key[:32]}' is too long")
        return v


@router.post("/{episode_id}/set-id3-tags", response_model=EpisodeOut)
def set_episode_id3_tags(episode_id: int, body: SetID3TagsBody, user: CurrentUser, db: Session = Depends(get_db)):
    """Store per-episode custom ID3 tag values. Marks id3_tags_outdated=True so
    'Apply File Updates' will write them to the actual audio file."""
    ep, _ = episode_access(db, user, episode_id, perm="can_edit_metadata")
    if not ep.file_path:
        raise HTTPException(status_code=400, detail="Episode has no downloaded file")

    ep.custom_id3_tags = body.tags or None
    ep.id3_tags_outdated = bool(body.tags)
    db.commit()
    db.refresh(ep)
    log.info("Custom ID3 tags %s for ep %d", "set" if body.tags else "cleared", episode_id)
    return _out_for(ep, db, user)


@router.post("/{episode_id}/hide", response_model=EpisodeOut)
def hide_episode(episode_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    ep, _ = episode_access(db, user, episode_id, perm="can_edit_metadata")
    ep.hidden = True
    db.flush()
    primary_id = ep.feed.primary_feed_id or ep.feed_id
    recalc_seq_numbers(primary_id, db)
    db.commit()
    db.refresh(ep)
    log.info("Episode hidden: '%s' (ep %d)", ep.title or "Untitled", episode_id)
    return _out_for(ep, db, user)


@router.post("/{episode_id}/unhide", response_model=EpisodeOut)
def unhide_episode(episode_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    ep, _ = episode_access(db, user, episode_id, perm="can_edit_metadata")
    ep.hidden = False
    db.flush()
    primary_id = ep.feed.primary_feed_id or ep.feed_id
    recalc_seq_numbers(primary_id, db)
    db.commit()
    db.refresh(ep)
    log.info("Episode unhidden: '%s' (ep %d)", ep.title or "Untitled", episode_id)
    return _out_for(ep, db, user)


class PlayedBody(BaseModel):
    played: bool


@router.post("/{episode_id}/played", response_model=EpisodeOut)
def toggle_played(episode_id: int, user: CurrentUser, body: PlayedBody | None = None, db: Session = Depends(get_db)):
    """Set or toggle the played state of an episode.

    With a body ({"played": true|false}) the state is *set*, so a repeated
    call is harmless — what the players use when an episode finishes.  With
    no body it toggles, as the row buttons always have.
    """
    ep, _ = episode_access(db, user, episode_id)
    st = get_state(db, user.id, ep.id)
    current = bool(st and st.played)
    target = body.played if body is not None else (not current)
    if target == current:
        return _out_for(ep, db, user, st)
    st = set_played(db, user.id, ep, target)
    db.commit()
    log.info("Episode marked %s: '%s' (ep %d)", "played" if st.played else "unplayed", ep.title or "Untitled", episode_id)
    return _out_for(ep, db, user, st)


class ProgressBody(BaseModel):
    # Wide enough to accept anything a client could plausibly compute, including a
    # wrapped 32-bit value, and narrow enough that a body cannot make Python build
    # an arbitrary-precision integer just to parse it.
    #
    # Deliberately NOT the range that gets stored. Rejecting an out-of-range
    # position would break progress sync outright for any client that sent one —
    # and the handler has always clamped the value anyway, so validation here
    # would buy nothing while turning a harmless bad reading into a 422 that
    # repeats on every retry. Bound the parse; clamp the write.
    position_seconds: int = Field(ge=-2_147_483_648, le=2_147_483_647)


@router.post("/{episode_id}/progress", response_model=EpisodeOut)
def update_progress(episode_id: int, body: ProgressBody, user: CurrentUser, db: Session = Depends(get_db)):
    """Update playback position (called periodically by the audio player)."""
    ep, _ = episode_access(db, user, episode_id)
    # Clamped both ways in set_progress, so what lands in the row is always
    # sane regardless of what any client sends or how old it is.
    st = set_progress(db, user.id, ep, body.position_seconds)
    db.commit()
    return _out_for(ep, db, user, st)


@router.post("/{episode_id}/dismiss", response_model=EpisodeOut)
def dismiss_failed(episode_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    """Clear a failed episode back to pending (removes it from the failed list)."""
    ep, _ = episode_access(db, user, episode_id, perm="can_download")
    if ep.status != "failed":
        raise HTTPException(status_code=409, detail="Episode is not failed")
    ep.status = "pending"
    ep.error_message = None
    ep.download_progress = 0
    db.commit()
    db.refresh(ep)
    log.info("Failed episode dismissed: '%s' (ep %d)", ep.title or "Untitled", episode_id)
    return _out_for(ep, db, user)


@router.post("/dismiss-all-failed")
def dismiss_all_failed(user: CurrentUser, db: Session = Depends(get_db)):
    """Clear all failed episodes back to pending."""
    episodes = db.query(Episode).filter(
        Episode.status == "failed", Episode.hidden.is_(False),
        Episode.feed_id.in_(accessible_feed_ids(db, user, perm="can_download"))).all()
    for ep in episodes:
        ep.status = "pending"
        ep.error_message = None
        ep.download_progress = 0
    db.commit()
    log.info("Dismissed %d failed episode(s) back to pending", len(episodes))
    return {"dismissed": len(episodes)}


@router.post("/retry-all-failed")
def retry_all_failed(user: CurrentUser, db: Session = Depends(get_db)):
    """Re-queue all failed episodes for download."""
    episodes = (
        db.query(Episode)
        .filter(Episode.status == "failed", Episode.hidden.is_(False),
                Episode.feed_id.in_(accessible_feed_ids(db, user, perm="can_download")))
        .all()
    )
    now = datetime.utcnow()
    for ep in episodes:
        ep.status = "queued"
        ep.queued_at = now
        ep.error_message = None
        ep.download_progress = 0
    db.commit()
    log.info("Retry all failed: queued %d episodes", len(episodes))
    for ep in episodes:
        enqueue_download(ep.id)
    return {"queued": len(episodes)}


class BulkBody(BaseModel):
    # Capped so one request cannot build an unbounded IN () clause, materialise an
    # unbounded list of ORM objects, or — for delete_file — hand an unbounded
    # amount of filesystem work to a single request. Clients that want more do
    # more requests, which keeps each one interruptible and its cost predictable.
    episode_ids: list[int] = Field(max_length=MAX_BULK_IDS)
    action: str  # download | delete_file | hide | unhide | mark_played | mark_unplayed


@router.post("/bulk")
def bulk_action(body: BulkBody, user: CurrentUser, db: Session = Depends(get_db)):
    """Apply an action to multiple episodes at once."""
    from datetime import datetime
    action = body.action
    perm = {"download": "can_download", "delete_file": "can_manage_files",
            "hide": "can_edit_metadata", "unhide": "can_edit_metadata",
            "mark_played": None, "mark_unplayed": None}
    if action not in perm:
        raise HTTPException(status_code=400, detail="Unknown action")
    # Ids the caller cannot see are skipped (indistinguishable from ids that
    # do not exist); a visible episode without the permission
    # refuses the whole batch before anything is written.
    episodes, _access = episodes_access(db, user, body.episode_ids, perm=perm[action])
    if not episodes:
        return {"affected": 0}

    affected = 0

    if action == "download":
        now = datetime.utcnow()
        for ep in episodes:
            if ep.status not in ("downloaded", "queued", "downloading"):
                ep.status = "queued"
                ep.queued_at = now
                ep.error_message = None
                affected += 1
        db.commit()
        for ep in episodes:
            if ep.status == "queued":
                enqueue_download(ep.id)

    elif action == "delete_file":
        for ep in episodes:
            _unlink_owned_file(ep, db)
            ep.status = "pending"
            ep.file_path = None
            ep.file_size = None
            ep.download_date = None
            ep.download_progress = 0
            affected += 1
        db.commit()

    elif action == "hide":
        primary_ids: set[int] = set()
        for ep in episodes:
            ep.hidden = True
            primary_ids.add(ep.feed.primary_feed_id or ep.feed_id)
            affected += 1
        db.flush()
        for pid in primary_ids:
            recalc_seq_numbers(pid, db)
        db.commit()

    elif action == "unhide":
        primary_ids = set()
        for ep in episodes:
            ep.hidden = False
            primary_ids.add(ep.feed.primary_feed_id or ep.feed_id)
            affected += 1
        db.flush()
        for pid in primary_ids:
            recalc_seq_numbers(pid, db)
        db.commit()

    elif action == "mark_played":
        now = datetime.utcnow()
        states = load_states(db, user.id, [e.id for e in episodes])
        for ep in episodes:
            st = states.get(ep.id)
            if st is None:
                st = EpisodeUserState(user_id=user.id, episode_id=ep.id, play_position_seconds=0)
                db.add(st)
            # Bulk keeps the position as it is (the single-episode endpoint
            # moves it to the end).
            st.played = True
            st.last_played_at = now
            affected += 1
        db.commit()

    elif action == "mark_unplayed":
        states = load_states(db, user.id, [e.id for e in episodes])
        for ep in episodes:
            st = states.get(ep.id)
            if st is not None:
                st.played = False
                st.play_position_seconds = 0
            affected += 1
        db.commit()

    else:
        raise HTTPException(status_code=400, detail="Unknown action")

    log.info("Bulk %s applied to %d episode(s)", action, affected)
    return {"affected": affected}
