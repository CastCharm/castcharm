import logging
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Episode, Feed, PlayerState, User
from app.routers.episodes import episode_outs
from app.routers.playlists import get_queue
from app.schemas import PlayerStateOut, PlayerPlayRequest
from app.users import user_settings_for, CurrentUser
from app.access import episode_access, feed_access
from app.user_state import load_states

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/player", tags=["player"])


def _get_or_create_state(db: Session, user_id: int) -> PlayerState:
    state = db.get(PlayerState, user_id)
    if not state:
        state = PlayerState(user_id=user_id)
        db.add(state)
        db.commit()
        db.refresh(state)
    return state


def _build_state_out(state: PlayerState, db: Session) -> PlayerStateOut:
    uid = state.user_id
    out = PlayerStateOut(
        current_episode_id=state.current_episode_id,
        context_type=state.context_type,
        context_id=state.context_id,
        context_filter=state.context_filter,
    )
    if state.current_episode_id:
        from app.access import accessible_feed_ids
        ep = db.get(Episode, state.current_episode_id)
        if ep and db.query(Feed.id).filter(Feed.id == ep.feed_id,
                                           Feed.id.in_(accessible_feed_ids(db, db.get(User, uid)))).first():
            out.current_episode = episode_outs([ep], db, db.get(User, uid))[0]

    if state.context_type and state.context_id:
        episodes = get_queue(state.context_type, state.context_id, state.context_filter, db, uid)
        out.queue = episode_outs(episodes, db, db.get(User, uid))
        if state.current_episode_id:
            idx = next((i for i, ep in enumerate(episodes) if ep.id == state.current_episode_id), None)
            out.queue_position = idx

    return out


def effective_play_order(feed: Feed | None, db: Session, user: User | None = None) -> str:
    """A feed's own setting, else the listener's default for new podcasts."""
    if feed is not None and feed.play_order:
        return feed.play_order
    uid = user.id if user is not None else (feed.owner_id if feed is not None else None)
    if uid is None:
        return "oldest"
    return user_settings_for(uid, db).default_play_order or "oldest"


def _feed_play_order(feed_id: int, db: Session, user: User) -> str:
    return effective_play_order(db.get(Feed, feed_id), db, user)


def _smart_start(context_type: str, context_id: int, context_filter: str, db: Session,
                 user: User) -> Episode | None:
    """Which episode "Play" should start.

    Resume the episode most recently left mid-way, if any.  Otherwise a
    listen-in-order feed starts at the oldest unplayed episode and an
    ordinary feed at the newest.  Playlists keep the newest-unplayed rule.
    All judged by the listener's own state.
    """
    episodes = get_queue(context_type, context_id, context_filter, db, user.id)
    if not episodes:
        return None
    states = load_states(db, user.id, [ep.id for ep in episodes])

    def played(ep):
        st = states.get(ep.id)
        return bool(st and st.played)

    def position(ep):
        st = states.get(ep.id)
        return (st.play_position_seconds or 0) if st else 0

    in_progress = [ep for ep in episodes if position(ep) > 0 and not played(ep)]
    if in_progress:
        return max(in_progress, key=lambda ep: states[ep.id].last_played_at or datetime.min)
    unplayed = [ep for ep in episodes if not played(ep)]
    # A playlist's own order is the order: Play starts at its first unplayed
    # item (smart lists sort themselves; manual lists are hand-ordered).
    in_order = context_type == "playlist" or (
        context_type == "feed" and _feed_play_order(context_id, db, user) == "oldest")
    if unplayed:
        return unplayed[0] if in_order else unplayed[-1]
    return episodes[0] if in_order else episodes[-1]


def next_up_for_feed(feed_id: int, db: Session, user: User) -> dict | None:
    """The "Continue" summary a feed page shows for a listen-in-order feed."""
    if _feed_play_order(feed_id, db, user) != "oldest":
        return None
    ep = _smart_start("feed", feed_id, "unplayed", db, user)
    if ep is None:
        return None
    from app.models import EpisodeUserState
    st = db.get(EpisodeUserState, (user.id, ep.id))
    if st is not None and st.played:
        return None
    pos = (st.play_position_seconds or 0) if st else 0
    return {
        "episode_id": ep.id,
        "seq_number": ep.seq_number,
        "title": ep.title,
        "position_seconds": pos,
        "resume": pos > 0,
    }


def _step(state: PlayerState, db: Session, direction: int) -> PlayerStateOut:
    """Move to the neighbouring episode in the context's order.

    The current episode is located in the *unfiltered* order of the context,
    then we walk from there to the nearest episode that is still in the
    filtered queue.  So an episode that was just marked played (and so left
    an "unplayed" queue) still anchors the step — no more jumping to the
    start of the queue, and no race with mark-played.
    """
    if not state.context_type or not state.context_id:
        raise HTTPException(400, "No active playlist context")

    uid = state.user_id
    queue = get_queue(state.context_type, state.context_id, state.context_filter, db, uid)
    if not queue:
        # Nothing left to play (everything is played, or nothing is downloaded).
        # That is the end of the queue, not an error: clear the current episode
        # and keep the context so a later "Play" can resume from here.
        if direction > 0:
            state.current_episode_id = None
            state.updated_at = datetime.utcnow()
            db.commit()
        return _build_state_out(state, db)
    full = (get_queue(state.context_type, state.context_id, "all", db, uid)
            if state.context_type in ("feed", "playlist") else queue)
    queue_ids = {ep.id for ep in queue}
    full_ids = [ep.id for ep in full]

    target = None
    if state.current_episode_id in full_ids:
        i = full_ids.index(state.current_episode_id) + direction
        while 0 <= i < len(full_ids):
            if full_ids[i] in queue_ids:
                target = full[i]
                break
            i += direction
    else:
        target = queue[0] if direction > 0 else queue[-1]

    if target is None:
        if direction > 0:
            state.current_episode_id = None          # end of queue; keep context
        else:
            target = queue[0]
    if target is not None:
        state.current_episode_id = target.id
    state.updated_at = datetime.utcnow()
    db.commit()
    return _build_state_out(state, db)


@router.get("/state", response_model=PlayerStateOut)
def get_state(user: CurrentUser, db: Session = Depends(get_db)):
    state = _get_or_create_state(db, user.id)
    return _build_state_out(state, db)


@router.post("/play", response_model=PlayerStateOut)
def play(body: PlayerPlayRequest, user: CurrentUser, db: Session = Depends(get_db)):
    state = _get_or_create_state(db, user.id)

    if body.context_type == "feed":
        feed_access(db, user, body.context_id)      # 404 when not visible
    if body.episode_id:
        ep, _ = episode_access(db, user, body.episode_id)
        start_ep = ep
    else:
        start_ep = _smart_start(body.context_type, body.context_id, body.context_filter, db, user)
        if not start_ep:
            raise HTTPException(404, "No playable episodes found")

    state.context_type = body.context_type
    state.context_id = body.context_id
    state.context_filter = body.context_filter
    state.current_episode_id = start_ep.id
    state.updated_at = datetime.utcnow()
    db.commit()

    return _build_state_out(state, db)


@router.post("/next", response_model=PlayerStateOut)
def next_episode(user: CurrentUser, db: Session = Depends(get_db)):
    return _step(_get_or_create_state(db, user.id), db, +1)


@router.post("/prev", response_model=PlayerStateOut)
def prev_episode(user: CurrentUser, db: Session = Depends(get_db)):
    return _step(_get_or_create_state(db, user.id), db, -1)


@router.put("/state", response_model=PlayerStateOut)
def update_state(body: PlayerPlayRequest, user: CurrentUser, db: Session = Depends(get_db)):
    """Direct state update — sets context and current episode without smart-start logic."""
    if body.context_type == "feed":
        feed_access(db, user, body.context_id)
    if body.episode_id:
        episode_access(db, user, body.episode_id)
    state = _get_or_create_state(db, user.id)
    state.context_type = body.context_type
    state.context_id = body.context_id
    state.context_filter = body.context_filter
    if body.episode_id:
        state.current_episode_id = body.episode_id
    state.updated_at = datetime.utcnow()
    db.commit()
    return _build_state_out(state, db)
