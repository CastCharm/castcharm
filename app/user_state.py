"""Per-listener playback state: played, position, last played.

Two patterns, used everywhere:
  * Filtering: outer-join the caller's rows onto an Episode query
    (``us = user_state(uid); q = join_state(q, us).filter(us.unplayed)``).
  * Output: fetch the rows for a page of episodes in one query
    (``load_states``) and copy the three fields onto each EpisodeOut.
Absence of a row means never played.
"""
from datetime import datetime
from typing import Iterable, Optional

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session, aliased

from app.models import Episode, EpisodeUserState


class UserState:
    """An aliased join target for one user's state, with the expressions the
    callers need. `unplayed` is written in the index-friendly form
    (NULL OR 0) rather than COALESCE(...) = 0."""

    def __init__(self, user_id: int):
        self.user_id = user_id
        S = self.S = aliased(EpisodeUserState)
        self.on = and_(S.episode_id == Episode.id, S.user_id == user_id)
        self.played = func.coalesce(S.played, False)
        self.position = func.coalesce(S.play_position_seconds, 0)
        self.last_played_at = S.last_played_at
        self.unplayed = or_(S.played.is_(None), S.played.is_(False))
        self.is_played = S.played.is_(True)
        self.in_progress = and_(self.unplayed, S.play_position_seconds > 0)
        self.not_started = or_(S.play_position_seconds.is_(None), S.play_position_seconds == 0)


def user_state(user_id: int) -> UserState:
    return UserState(user_id)


def join_state(q, us: UserState):
    return q.outerjoin(us.S, us.on)


_CHUNK = 500   # keeps every IN list under SQLite's 999-variable floor on old builds


def load_states(db: Session, user_id: int, episode_ids: Iterable[int]) -> dict[int, EpisodeUserState]:
    ids = list({int(i) for i in episode_ids})
    out: dict[int, EpisodeUserState] = {}
    for i in range(0, len(ids), _CHUNK):
        chunk = ids[i:i + _CHUNK]
        for row in (db.query(EpisodeUserState)
                    .filter(EpisodeUserState.user_id == user_id, EpisodeUserState.episode_id.in_(chunk))
                    .all()):
            out[row.episode_id] = row
    return out


def apply_state(out, state: Optional[EpisodeUserState]):
    """Copy a state row (or the never-played defaults) onto an EpisodeOut."""
    if state is None:
        out.played, out.play_position_seconds, out.last_played_at = False, 0, None
    else:
        out.played = bool(state.played)
        out.play_position_seconds = state.play_position_seconds or 0
        out.last_played_at = state.last_played_at
    return out


def get_state(db: Session, user_id: int, episode_id: int) -> Optional[EpisodeUserState]:
    return db.get(EpisodeUserState, (user_id, episode_id))


def get_or_create_state(db: Session, user_id: int, episode_id: int) -> EpisodeUserState:
    st = db.get(EpisodeUserState, (user_id, episode_id))
    if st is None:
        st = EpisodeUserState(user_id=user_id, episode_id=episode_id, played=False, play_position_seconds=0)
        db.add(st)
        db.flush()
    return st


def _duration_seconds(ep: Episode) -> int:
    from app.utils import parse_duration_seconds
    return parse_duration_seconds(ep.duration) if ep.duration else 0


def set_played(db: Session, user_id: int, ep: Episode, played: bool, now: Optional[datetime] = None,
               *, keep_position: bool = False) -> EpisodeUserState:
    """Mark played/unplayed for one listener: played moves the
    position to the end (so listen time counts the whole episode) and stamps
    last_played_at; unplayed resets the position to zero. The caller commits."""
    st = get_or_create_state(db, user_id, ep.id)
    st.played = bool(played)
    if played:
        st.last_played_at = now or datetime.utcnow()
        if not keep_position and ep.duration:
            st.play_position_seconds = _duration_seconds(ep)
    else:
        st.play_position_seconds = 0
    return st


def set_progress(db: Session, user_id: int, ep: Episode, seconds: int) -> EpisodeUserState:
    st = get_or_create_state(db, user_id, ep.id)
    st.play_position_seconds = min(1_000_000, max(0, int(seconds)))
    st.last_played_at = datetime.utcnow()
    return st


def played_episode_ids(db: Session, user_id: int, episode_ids: Iterable[int]) -> set[int]:
    """Which of these episodes this user has marked played (cleanup uses the owner's)."""
    return {eid for eid, st in load_states(db, user_id, episode_ids).items() if st.played}
