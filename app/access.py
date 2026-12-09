"""What the caller may see and touch.

Rules, applied everywhere a route names a feed, episode or playlist:
  * not visible (neither owned nor shared)  -> 404, never 403, so nothing leaks
  * visible but the flag is missing          -> 403
  * the owner has every flag
"""
from dataclasses import dataclass

from fastapi import HTTPException
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, joinedload

from app.models import Episode, Feed, FeedShare, User
from app.sharing import PERM_FLAGS, PERM_LABELS, effective_permissions, primary_of


@dataclass(frozen=True)
class FeedAccess:
    feed: Feed            # the row that was asked for (may be supplementary)
    primary: Feed         # its group's primary (== feed when primary)
    owner_id: int
    is_owner: bool
    perms: dict           # {flag: bool}

    def has(self, perm: str) -> bool:
        return self.is_owner or bool(self.perms.get(perm))

    @property
    def permissions(self) -> dict:
        return {f: self.has(f) for f in PERM_FLAGS}


def feed_access(db: Session, user: User, feed_id: int, *, perm: str | None = None,
                owner: str | None = None) -> FeedAccess:
    """The caller's access to a feed: 404 if they can't see it, 403 if *perm*
    is given and missing, or if *owner* (what they tried to do) is given and
    they aren't the owner."""
    feed = db.get(Feed, feed_id)
    if feed is None:
        raise HTTPException(status_code=404, detail="Feed not found")
    access = access_for_feed(db, user, feed)
    if perm:
        require_perm(access, perm)
    if owner:
        require_owner(access, owner)
    return access


def access_for_feed(db: Session, user: User, feed: Feed) -> FeedAccess:
    primary = primary_of(db, feed)
    perms = effective_permissions(db, user.id, primary)
    if perms is None:
        raise HTTPException(status_code=404, detail="Feed not found")
    return FeedAccess(feed=feed, primary=primary, owner_id=primary.owner_id,
                      is_owner=perms["is_owner"], perms={f: perms[f] for f in PERM_FLAGS})


def redact_for_sharee(out, perms: dict):
    """Blank what someone who does not own the podcast must not see on an
    EpisodeOut: the enclosure URL (paid feeds carry a subscriber token in
    it), the download error (it quotes the URL) and a guid that is often the
    URL. Empty *perms* (a feed the caller can't see) count as not the owner."""
    if not (perms or {}).get("is_owner"):
        import hashlib
        out.enclosure_url = None
        out.error_message = None
        out.guid = "shared:" + hashlib.sha1((out.guid or "").encode("utf-8", "replace")).hexdigest()
    return out


def require_perm(access: FeedAccess, perm: str) -> None:
    if not access.has(perm):
        raise HTTPException(status_code=403,
                            detail=f"You don't have permission to {PERM_LABELS[perm]} on this podcast")


def require_owner(access: FeedAccess, what: str) -> None:
    if not access.is_owner:
        raise HTTPException(status_code=403, detail=f"Only the podcast's owner can {what}")


def episode_access(db: Session, user: User, episode_id: int, *, perm: str | None = None
                   ) -> tuple[Episode, FeedAccess]:
    ep = db.query(Episode).options(joinedload(Episode.feed)).filter(Episode.id == episode_id).first()
    if ep is None or ep.feed is None:
        raise HTTPException(status_code=404, detail="Episode not found")
    try:
        access = access_for_feed(db, user, ep.feed)
    except HTTPException:
        # "Episode not found" either way, so an episode id never confirms
        # that the feed behind it exists.
        raise HTTPException(status_code=404, detail="Episode not found")
    if perm:
        require_perm(access, perm)
    return ep, access


def episodes_access(db: Session, user: User, episode_ids: list[int], *, perm: str | None = None
                    ) -> tuple[list[Episode], dict[int, FeedAccess]]:
    """Bulk: the visible episodes among *episode_ids* (missing and invisible
    ids are simply absent — indistinguishable, so nothing leaks) and the access
    per feed. With *perm*, 403 if ANY visible episode lacks it, before anything
    is written."""
    episodes = (db.query(Episode).options(joinedload(Episode.feed))
                .filter(Episode.id.in_(episode_ids)).all())
    by_feed: dict[int, FeedAccess] = {}
    visible: list[Episode] = []
    for ep in episodes:
        acc = by_feed.get(ep.feed_id)
        if acc is None:
            if ep.feed is None:
                continue
            perms = effective_permissions(db, user.id, ep.feed)
            if perms is None:
                continue
            primary = primary_of(db, ep.feed)
            acc = FeedAccess(feed=ep.feed, primary=primary, owner_id=primary.owner_id,
                             is_owner=perms["is_owner"], perms={f: perms[f] for f in PERM_FLAGS})
            by_feed[ep.feed_id] = acc
        visible.append(ep)
    if perm:
        for acc in by_feed.values():
            require_perm(acc, perm)
    return visible, by_feed


def accessible_primary_ids(db: Session, user: User, *, perm: str | None = None):
    """SELECT of primary feed ids the caller may see — owned, plus shared with
    them (restricted to shares carrying *perm* when given)."""
    owned = select(Feed.id).where(Feed.owner_id == user.id, Feed.primary_feed_id.is_(None))
    shared = select(FeedShare.feed_id).where(FeedShare.user_id == user.id)
    if perm:
        shared = shared.where(getattr(FeedShare, perm).is_(True))
    return owned.union(shared)


def accessible_feed_ids(db: Session, user: User, *, perm: str | None = None):
    """Primaries plus their supplementary feeds (episodes carry the
    supplementary's feed_id)."""
    primaries = accessible_primary_ids(db, user, perm=perm)
    return select(Feed.id).where(or_(Feed.id.in_(primaries), Feed.primary_feed_id.in_(primaries)))


def accessible_primary_feeds(db: Session, user: User) -> list[Feed]:
    return (db.query(Feed).filter(Feed.id.in_(accessible_primary_ids(db, user)))
            .order_by(Feed.title).all())


def permissions_by_feed(db: Session, user: User, feed_ids) -> dict[int, dict]:
    """{feed_id: permissions} for the feeds in a page of episodes, one lookup
    per distinct feed; ids the caller cannot see are absent."""
    out: dict[int, dict] = {}
    for fid in {int(f) for f in feed_ids}:
        feed = db.get(Feed, fid)
        if feed is None:
            continue
        perms = effective_permissions(db, user.id, feed)
        if perms is not None:
            out[fid] = {**{f: perms["is_owner"] or perms[f] for f in PERM_FLAGS}, "is_owner": perms["is_owner"]}
    return out


def assert_url_allowed(url: str | None, what: str = "URL", allow_private: bool = False) -> None:
    """422 unless *url* is http(s) and, unless *allow_private*, public. The
    rule a URL is checked against here is the one it is fetched under later
    (see app.netfetch), so storing it cannot widen what it may reach."""
    if not url:
        return
    from app.netfetch import UnsafeURL, assert_allowed_host
    try:
        assert_allowed_host(url, allow_private=allow_private)
    except UnsafeURL as e:
        raise HTTPException(status_code=422, detail=f"{what}: {e}")

