import json
import logging
from datetime import datetime, timedelta
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session, joinedload

from app.database import get_db
from app.models import Playlist, PlaylistEpisode, Episode, User
from app.users import CurrentUser
from app.access import accessible_feed_ids, episode_access, feed_access
from app.user_state import join_state, user_state
from app.schemas import (
    PlaylistOut, PlaylistCreate, PlaylistUpdate,
    PlaylistEpisodeAdd, PlaylistReorder, EpisodeOut,
    SmartRules, SmartPreviewOut,
)

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/playlists", tags=["playlists"])


def _feed_queue(feed_id: int, filter_: str, db: Session, user_id: int) -> list[Episode]:
    """Playable episodes of a podcast (primary + supplementary feeds), oldest
    first using the same ordering as episode numbering. "Unplayed" is judged
    by the listener's own state. Access is re-checked on every call: a stored
    player context outlives a revoked share, an unlinked supplementary feed,
    or a deleted feed whose id was reused for somebody else's."""
    from app.routers.episodes import episode_order_key
    from app.utils import get_group_feed_ids
    q = (
        db.query(Episode)
        .filter(
            Episode.feed_id.in_(get_group_feed_ids(db, feed_id)),
            Episode.feed_id.in_(accessible_feed_ids(db, db.get(User, user_id))),
            Episode.hidden.is_(False),
            Episode.status == "downloaded",
        )
    )
    if filter_ == "unplayed":
        us = user_state(user_id)
        q = join_state(q, us).filter(us.unplayed)
    return q.order_by(*episode_order_key()).all()


# ---------------------------------------------------------------------------
# Smart playlists: a saved query (schemas.SmartRules) evaluated live.
# ---------------------------------------------------------------------------

CATCHUP_NAME = "Get Caught Up"
CATCHUP_RULES = {"played": "unplayed", "published": {"within_days": 14}, "sort": "oldest"}


def _rules_of(pl: Playlist) -> dict:
    try:
        return json.loads(pl.rules) if pl.rules else {}
    except ValueError:
        return {}


def _dur_s(ep: Episode) -> int:
    from app.utils import parse_duration_seconds
    return parse_duration_seconds(ep.duration)


def _smart_queue(rules: dict, db: Session, user_id: int, ignore_played: bool = False) -> list[Episode]:
    """Evaluate smart-playlist rules.  Base set: downloaded, not hidden.  Every
    present condition narrows it (AND).  *ignore_played* drops the played
    condition so next/previous can anchor on an episode that was just marked
    played (the same trick the feed context uses with its "all" filter)."""
    from app.routers.episodes import episode_order_key
    from app.utils import get_group_feed_ids
    from app.models import User
    user = db.get(User, user_id)
    q = (
        db.query(Episode)
        .options(joinedload(Episode.feed))
        .filter(Episode.hidden.is_(False), Episode.status == "downloaded",
                Episode.feed_id.in_(accessible_feed_ids(db, user)))
    )
    feeds = rules.get("feeds") or {}
    if feeds.get("ids"):
        # Feed ids the listener cannot see are simply ignored (the rule JSON
        # is left as written: access can come back).
        ids: set[int] = set()
        for fid in feeds["ids"]:
            ids.update(get_group_feed_ids(db, int(fid)))
        q = q.filter(Episode.feed_id.notin_(ids) if feeds.get("mode") == "exclude" else Episode.feed_id.in_(ids))
    if not ignore_played:
        played = rules.get("played", "unplayed")
        if played in ("unplayed", "in_progress", "played"):
            us = user_state(user_id)
            q = join_state(q, us)
            if played == "unplayed":
                q = q.filter(us.unplayed)
            elif played == "in_progress":
                q = q.filter(us.in_progress)
            else:
                q = q.filter(us.is_played)
    pub = rules.get("published") or {}
    if pub.get("within_days"):
        q = q.filter(Episode.published_at >= datetime.utcnow() - timedelta(days=int(pub["within_days"])))
    if pub.get("after"):
        q = q.filter(Episode.published_at >= datetime.strptime(pub["after"], "%Y-%m-%d"))
    if pub.get("before"):
        q = q.filter(Episode.published_at < datetime.strptime(pub["before"], "%Y-%m-%d") + timedelta(days=1))
    if rules.get("title_contains"):
        # Literal text, so a typed % or _ does not turn into a wildcard.
        needle = rules["title_contains"].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        q = q.filter(Episode.title.ilike(f"%{needle}%", escape="\\"))
    eps = q.order_by(*episode_order_key()).all()

    dur = rules.get("duration") or {}
    if dur.get("min_minutes") is not None:
        eps = [e for e in eps if _dur_s(e) >= int(dur["min_minutes"]) * 60]
    if dur.get("max_minutes") is not None:
        eps = [e for e in eps if _dur_s(e) <= int(dur["max_minutes"]) * 60]
    sort = rules.get("sort", "oldest")
    if sort == "newest":
        eps.reverse()
    elif sort == "shortest":
        eps.sort(key=_dur_s)
    elif sort == "longest":
        eps.sort(key=_dur_s, reverse=True)
    if rules.get("limit"):
        eps = eps[: int(rules["limit"])]
    return eps


def _playlist_queue(pl: Playlist, filter_: str, db: Session, user_id: int) -> list[Episode]:
    if pl.type == "smart":
        return _smart_queue(_rules_of(pl), db, user_id, ignore_played=(filter_ == "all"))
    from app.models import User
    visible = {e for (e,) in db.query(Episode.id)
               .join(PlaylistEpisode, PlaylistEpisode.episode_id == Episode.id)
               .filter(PlaylistEpisode.playlist_id == pl.id,
                       Episode.feed_id.in_(accessible_feed_ids(db, db.get(User, user_id)))).all()}
    rows = (
        db.query(PlaylistEpisode)
        .filter(PlaylistEpisode.playlist_id == pl.id)
        .order_by(PlaylistEpisode.position)
        .all()
    )
    # A row whose podcast the listener can no longer see is left out.
    return [r.episode for r in rows if r.episode_id in visible]


def get_queue(context_type: str, context_id: int, context_filter: str | None, db: Session,
              user_id: int) -> list[Episode]:
    """The listener's queue for a context. Playlists are owner-only: another
    user's playlist id yields an empty queue, exactly as a missing one does."""
    if context_type == "feed":
        return _feed_queue(context_id, context_filter or "unplayed", db, user_id)
    pl = db.get(Playlist, context_id)
    if pl is None or pl.owner_id != user_id:
        return []
    return _playlist_queue(pl, context_filter or "unplayed", db, user_id)


def _count_and_seconds(pl: Playlist, db: Session, user_id: int) -> tuple[int, int]:
    eps = _playlist_queue(pl, "unplayed", db, user_id)
    return len(eps), sum(_dur_s(e) for e in eps)


def _out(pl: Playlist, db: Session, user_id: int) -> PlaylistOut:
    o = PlaylistOut.model_validate(pl)
    o.rules = _rules_of(pl) if pl.type == "smart" else None
    o.is_system = bool(pl.is_system)
    o.episode_count, o.total_seconds = _count_and_seconds(pl, db, user_id)
    return o


def _own_playlist(playlist_id: int, db: Session, user: User) -> Playlist:
    """The caller's playlist, or 404 — someone else's does not exist for them."""
    pl = db.get(Playlist, playlist_id)
    if pl is None or pl.owner_id != user.id:
        raise HTTPException(404, "Playlist not found")
    return pl


def ensure_system_playlists(db: Session, user_id: int) -> None:
    """The built-in "Get Caught Up" list: unplayed episodes from the last 14 days,
    oldest first.  One per account, created once; its rules stay the user's to edit."""
    existing = db.query(Playlist).filter(Playlist.is_system.is_(True), Playlist.owner_id == user_id).first()
    if existing:
        if existing.name != CATCHUP_NAME:        # renamed in a later release
            existing.name = CATCHUP_NAME
            db.commit()
        return
    db.add(Playlist(owner_id=user_id, name=CATCHUP_NAME, type="smart", rules=json.dumps(CATCHUP_RULES),
                    is_system=True,
                    description="Unplayed episodes from the last two weeks, oldest first. Edit the rules to taste."))
    db.commit()
    log.info("Created the built-in '%s' smart playlist for user %d", CATCHUP_NAME, user_id)


@router.post("/preview", response_model=SmartPreviewOut)
def preview_smart_rules(body: SmartRules, user: CurrentUser, db: Session = Depends(get_db)):
    """What a set of rules would select right now — for the live line in the editor."""
    eps = _smart_queue(body.model_dump(exclude_none=True), db, user.id)
    return SmartPreviewOut(
        count=len(eps),
        total_seconds=sum(_dur_s(e) for e in eps),
        sample=[{"id": e.id, "title": e.title, "feed_title": e.feed.title if e.feed else None,
                 "published_at": e.published_at.isoformat() if e.published_at else None} for e in eps[:5]],
    )


@router.get("", response_model=list[PlaylistOut])
def list_playlists(user: CurrentUser, db: Session = Depends(get_db)):
    # Built-in lists first, then creation order.
    rows = (db.query(Playlist).filter(Playlist.owner_id == user.id)
            .order_by(Playlist.is_system.desc(), Playlist.created_at).all())
    return [_out(pl, db, user.id) for pl in rows]


@router.post("", response_model=PlaylistOut, status_code=201)
def create_playlist(body: PlaylistCreate, user: CurrentUser, db: Session = Depends(get_db)):
    pl = Playlist(
        owner_id=user.id,
        name=body.name,
        description=body.description,
        type=body.type,                       # fixed for the life of the playlist
        rules=json.dumps(body.rules.model_dump(exclude_none=True)) if body.rules else None,
    )
    db.add(pl)
    db.commit()
    db.refresh(pl)
    return _out(pl, db, user.id)


@router.get("/feed-memberships")
def feed_memberships(feed_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    """Return IDs of episodes in the given feed that belong to any of the caller's custom playlists."""
    feed_access(db, user, feed_id)
    rows = (
        db.query(PlaylistEpisode.episode_id)
        .join(Episode, Episode.id == PlaylistEpisode.episode_id)
        .join(Playlist, Playlist.id == PlaylistEpisode.playlist_id)
        .filter(Episode.feed_id == feed_id, Playlist.owner_id == user.id)
        .all()
    )
    return {"episode_ids": [r.episode_id for r in rows]}


@router.get("/episode-memberships", response_model=list[PlaylistOut])
def episode_memberships(episode_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    """Return the caller's custom playlists that contain the given episode."""
    episode_access(db, user, episode_id)
    rows = (
        db.query(PlaylistEpisode)
        .filter(PlaylistEpisode.episode_id == episode_id)
        .all()
    )
    playlist_ids = {r.playlist_id for r in rows}
    out = []
    for pl in db.query(Playlist).filter(Playlist.id.in_(playlist_ids), Playlist.owner_id == user.id).all():
        out.append(_out(pl, db, user.id))
    return out


@router.get("/{playlist_id}", response_model=PlaylistOut)
def get_playlist(playlist_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    pl = _own_playlist(playlist_id, db, user)
    return _out(pl, db, user.id)


@router.put("/{playlist_id}", response_model=PlaylistOut)
def update_playlist(playlist_id: int, body: PlaylistUpdate, user: CurrentUser, db: Session = Depends(get_db)):
    pl = _own_playlist(playlist_id, db, user)
    if body.rules is not None and pl.type != "smart":
        raise HTTPException(400, "A manual playlist cannot have rules")
    # A built-in list keeps its name so the Home page can find it; its rules
    # and description are the user's.
    if body.name is not None and not pl.is_system:
        pl.name = body.name
    if body.description is not None:
        pl.description = body.description or None     # "" clears it
    if body.rules is not None:
        pl.rules = json.dumps(body.rules.model_dump(exclude_none=True))
    db.commit()
    db.refresh(pl)
    return _out(pl, db, user.id)


@router.delete("/{playlist_id}", status_code=204)
def delete_playlist(playlist_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    pl = _own_playlist(playlist_id, db, user)
    if pl.is_system:
        raise HTTPException(400, f"'{pl.name}' is built in and cannot be deleted; edit its rules instead")
    db.delete(pl)
    db.commit()


@router.get("/{playlist_id}/episodes", response_model=list[EpisodeOut])
def get_playlist_episodes(playlist_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    pl = _own_playlist(playlist_id, db, user)
    eps = _playlist_queue(pl, "unplayed", db, user.id)
    from app.routers.episodes import episode_outs
    return episode_outs(eps, db, user)


@router.post("/{playlist_id}/episodes", status_code=204)
def add_episode(playlist_id: int, body: PlaylistEpisodeAdd, user: CurrentUser, db: Session = Depends(get_db)):
    pl = _own_playlist(playlist_id, db, user)
    if pl.type != "custom":
        raise HTTPException(400, "A smart playlist picks its own episodes; edit its rules instead")
    ep, _ = episode_access(db, user, body.episode_id)
    existing = db.query(PlaylistEpisode).filter(
        PlaylistEpisode.playlist_id == playlist_id,
        PlaylistEpisode.episode_id == body.episode_id,
    ).first()
    if existing:
        return  # already in playlist, silently ignore
    max_pos = db.query(PlaylistEpisode).filter(
        PlaylistEpisode.playlist_id == playlist_id
    ).count()
    db.add(PlaylistEpisode(playlist_id=playlist_id, episode_id=body.episode_id, position=max_pos))
    db.commit()


@router.delete("/{playlist_id}/episodes/{episode_id}", status_code=204)
def remove_episode(playlist_id: int, episode_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    pl = _own_playlist(playlist_id, db, user)
    if pl.type != "custom":
        raise HTTPException(400, "A smart playlist picks its own episodes; edit its rules instead")
    row = db.query(PlaylistEpisode).filter(
        PlaylistEpisode.playlist_id == playlist_id,
        PlaylistEpisode.episode_id == episode_id,
    ).first()
    if row:
        db.delete(row)
        db.commit()
        _repack_positions(playlist_id, db)


@router.put("/{playlist_id}/episodes/reorder", status_code=204)
def reorder_episodes(playlist_id: int, body: PlaylistReorder, user: CurrentUser, db: Session = Depends(get_db)):
    pl = _own_playlist(playlist_id, db, user)
    if pl.type != "custom":
        raise HTTPException(400, "A smart playlist orders itself; change its sort rule instead")
    rows = {
        r.episode_id: r
        for r in db.query(PlaylistEpisode).filter(PlaylistEpisode.playlist_id == playlist_id)
    }
    # An incomplete body is never a meaningful request, and silently accepting
    # one corrupts the playlist: positions are assigned 0..n-1 to the ids that
    # were sent while every omitted episode keeps its original position, so the
    # two sets collide and the resulting order is arbitrary. The schema already
    # states the contract ("a complete list, and truncating it would silently
    # reorder into the wrong shape") — this enforces it, for every client rather
    # than only the ones that remember.
    sent = set(body.episode_ids)
    if sent != set(rows) or len(body.episode_ids) != len(sent):
        raise HTTPException(
            400,
            "Reorder must list every episode in the playlist exactly once "
            f"({len(rows)} expected, {len(body.episode_ids)} received)",
        )
    for pos, ep_id in enumerate(body.episode_ids):
        rows[ep_id].position = pos
    db.commit()


def _repack_positions(playlist_id: int, db: Session):
    rows = (
        db.query(PlaylistEpisode)
        .filter(PlaylistEpisode.playlist_id == playlist_id)
        .order_by(PlaylistEpisode.position)
        .all()
    )
    for i, row in enumerate(rows):
        row.position = i
    db.commit()
