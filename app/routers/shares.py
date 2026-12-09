"""Sharing a podcast with another account.

Only the owner can share, unshare or change what a sharee may do. A sharee
may remove themselves (the same thing DELETE /api/feeds/{id} does for them).
There is no admin override.
"""
import logging
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.access import feed_access
from app.auth import is_auth_required, require_session
from app.database import get_db
from app.models import FeedShare, User
from app.sharing import PERM_FLAGS, purge_user_feed_state
from app.users import CurrentUser
from app.utils import get_group_feed_ids

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/feeds", tags=["sharing"])


class SharePerms(BaseModel):
    can_download: bool = False
    can_manage_files: bool = False
    can_edit_metadata: bool = False
    can_manage_feed: bool = False


class ShareOut(SharePerms):
    user_id: int
    username: str
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


def share_out(s: FeedShare, username: str) -> ShareOut:
    return ShareOut(user_id=s.user_id, username=username, created_at=s.created_at, updated_at=s.updated_at,
                    **{f: bool(getattr(s, f)) for f in PERM_FLAGS})


def shares_for_feed(db: Session, feed_id: int) -> list[ShareOut]:
    rows = (db.query(FeedShare, User.username).join(User, User.id == FeedShare.user_id)
            .filter(FeedShare.feed_id == feed_id).order_by(User.username).all())
    return [share_out(s, name) for s, name in rows]


@router.get("/{feed_id}/shares", response_model=list[ShareOut])
def list_shares(feed_id: int, user: CurrentUser, db: Session = Depends(get_db)):
    access = feed_access(db, user, feed_id, owner="see who it is shared with")
    return shares_for_feed(db, access.primary.id)


@router.put("/{feed_id}/shares/{user_id}", response_model=ShareOut)
def set_share(feed_id: int, user_id: int, body: SharePerms, request: Request,
        user: CurrentUser, db: Session = Depends(get_db)):
    """Share, or change what a sharee may do. Every flag off = listen only.
    Browser session only: a leaked key must not be able to hand a library to
    another account."""
    require_session(request)
    access = feed_access(db, user, feed_id, owner="share it")
    if not is_auth_required(db):
        raise HTTPException(status_code=422, detail="Turn on login before sharing podcasts: with login off there is nobody else to share with.")
    if access.feed.primary_feed_id:
        raise HTTPException(status_code=422, detail="Share the primary podcast instead; its supplementary feeds come with it.")
    if user_id == user.id:
        raise HTTPException(status_code=422, detail="You already own this podcast.")
    target = db.get(User, user_id)
    if target is None or not target.is_active:
        # One answer for both: the directory lists active accounts only, and
        # this must not tell anyone more than it does.
        raise HTTPException(status_code=404, detail="User not found")
    share = (db.query(FeedShare).filter(FeedShare.feed_id == access.primary.id, FeedShare.user_id == user_id).first())
    created = share is None
    if created:
        share = FeedShare(feed_id=access.primary.id, user_id=user_id, granted_by=user.id)
        db.add(share)
    else:
        share.updated_at = datetime.utcnow()
    for f in PERM_FLAGS:
        setattr(share, f, getattr(body, f))
    db.commit()
    db.refresh(share)
    log.info("'%s' %s podcast %s (id=%d) with '%s': %s", user.username, "shared" if created else "updated share of",
             access.primary.title or access.primary.url, access.primary.id, target.username,
             ", ".join(f for f in PERM_FLAGS if getattr(share, f)) or "listen only")
    return share_out(share, target.username)


@router.delete("/{feed_id}/shares/{user_id}", status_code=204)
def remove_share(feed_id: int, user_id: int, request: Request, user: CurrentUser, db: Session = Depends(get_db)):
    """The owner withdraws a share, or a sharee removes themselves."""
    if user_id != user.id:
        require_session(request)
    access = feed_access(db, user, feed_id)
    if not access.is_owner and user_id != user.id:
        raise HTTPException(status_code=403, detail="Only the podcast's owner can change who it is shared with")
    share = db.query(FeedShare).filter(FeedShare.feed_id == access.primary.id, FeedShare.user_id == user_id).first()
    if share is None:
        raise HTTPException(status_code=404, detail="Share not found")
    purge_user_feed_state(db, user_id, get_group_feed_ids(db, access.primary.id))
    db.delete(share)
    db.commit()
    log.info("'%s' removed the share of podcast %d with user %d", user.username, access.primary.id, user_id)
