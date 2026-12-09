"""Who may do what with a podcast that is not theirs.

The owner can do everything. A share row grants listening plus whichever of
four flags the owner ticked. There is no admin override: an admin's library is
an ordinary library.
"""
import logging
from datetime import datetime

from sqlalchemy.orm import Session

from app.models import Episode, EpisodeUserState, Feed, FeedShare, PlayerState, Playlist, PlaylistEpisode

log = logging.getLogger(__name__)

PERM_FLAGS = ("can_download", "can_manage_files", "can_edit_metadata", "can_manage_feed")
PERM_LABELS = {
    "can_download": "download episodes",
    "can_manage_files": "manage files",
    "can_edit_metadata": "edit details",
    "can_manage_feed": "change settings",
}


def primary_of(db: Session, feed: Feed) -> Feed:
    """Shares and ownership live on the primary of a podcast group."""
    if feed.primary_feed_id:
        primary = db.get(Feed, feed.primary_feed_id)
        if primary is not None:
            return primary
    return feed


def share_for(db: Session, user_id: int, primary_id: int) -> FeedShare | None:
    return db.query(FeedShare).filter(FeedShare.feed_id == primary_id, FeedShare.user_id == user_id).first()


def effective_permissions(db: Session, user_id: int, feed: Feed) -> dict | None:
    """{flag: bool, "is_owner": bool} for *user_id* on *feed*, or None when the
    feed is neither theirs nor shared with them (it does not exist for them)."""
    primary = primary_of(db, feed)
    if primary.owner_id == user_id:
        return {**{f: True for f in PERM_FLAGS}, "is_owner": True}
    share = share_for(db, user_id, primary.id)
    if share is None:
        return None
    return {**{f: bool(getattr(share, f)) for f in PERM_FLAGS}, "is_owner": False}


def purge_user_feed_state(db: Session, user_id: int, feed_ids: list[int]) -> None:
    """Forget everything one listener had on these feeds: their manual-playlist
    rows (positions re-packed), their listening state, and a player pointing
    at them. Called when a share is withdrawn, when a sharee leaves, when the
    owner deletes the feed, and when an account goes. Caller commits."""
    if not feed_ids:
        return
    ep_ids = [e for (e,) in db.query(Episode.id).filter(Episode.feed_id.in_(feed_ids)).all()]
    if ep_ids:
        touched = set()
        for row in (db.query(PlaylistEpisode)
                    .join(Playlist, Playlist.id == PlaylistEpisode.playlist_id)
                    .filter(Playlist.owner_id == user_id, PlaylistEpisode.episode_id.in_(ep_ids))
                    .all()):
            touched.add(row.playlist_id)
            db.delete(row)
        db.flush()
        for pid in touched:
            rows = (db.query(PlaylistEpisode).filter(PlaylistEpisode.playlist_id == pid)
                    .order_by(PlaylistEpisode.position).all())
            for i, row in enumerate(rows):
                row.position = i
        (db.query(EpisodeUserState)
         .filter(EpisodeUserState.user_id == user_id, EpisodeUserState.episode_id.in_(ep_ids))
         .delete(synchronize_session=False))
    state = db.get(PlayerState, user_id)
    if state is not None:
        if state.current_episode_id in set(ep_ids):
            state.current_episode_id = None
        if state.context_type == "feed" and state.context_id in set(feed_ids):
            state.context_type = state.context_id = state.context_filter = None
        state.updated_at = datetime.utcnow()
    db.flush()


