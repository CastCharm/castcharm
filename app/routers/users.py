"""Account administration: the Users page's API.

Admin-only, and session-only for everything that changes state — a leaked
admin API key must not be able to create accounts or mint keys for them.
"""
import logging
import secrets
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, text
from sqlalchemy.orm import Session

from app.auth import issue_api_key, hash_password, is_auth_required, require_session, session_key
from app.database import get_db
from app.models import ApiKey, AuthSession, Episode, Feed, User, UserSettings
from app.schemas import ApiKeyCreate, ApiKeyCreated, ApiKeyOut
from app.users import require_admin, validate_username, CurrentUser
from app.routers.stats import GlobalStatsOut, FeedStatsOut, compute_global_stats, compute_feed_stats

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/users", tags=["users"])

_MAX_PASSWORD = 1024
TEMP_PASSWORD_BYTES = 12      # 16 url-safe characters


# ── Schemas ───────────────────────────────────────────────────────────────────

class UserAdminOut(BaseModel):
    id: int
    username: str
    role: str
    is_active: bool
    storage_root: str
    is_root_admin: bool
    can_create_api_keys: bool
    can_import: bool
    must_change_password: bool
    locked_until: Optional[datetime] = None
    created_at: Optional[datetime] = None
    created_by: Optional[int] = None
    last_login_at: Optional[datetime] = None
    last_login_ip: Optional[str] = None
    last_login_user_agent: Optional[str] = None
    session_count: int = 0
    api_key_count: int = 0
    feeds_total: int = 0
    episodes_total: int = 0
    storage_bytes: int = 0


class UserCreatedOut(UserAdminOut):
    temporary_password: Optional[str] = None


class UserCreate(BaseModel):
    username: str = Field(max_length=64)
    password: Optional[str] = Field(default=None, max_length=_MAX_PASSWORD)
    role: str = "user"
    can_create_api_keys: bool = False
    can_import: bool = False

    @field_validator("role")
    @classmethod
    def _role(cls, v):
        if v not in ("admin", "user"):
            raise ValueError("role must be 'admin' or 'user'")
        return v

    @field_validator("password")
    @classmethod
    def _pw(cls, v):
        if v is not None and len(v) < 8:
            raise ValueError("Password must be at least 8 characters")
        return v


class UserPatch(BaseModel):
    role: Optional[str] = None
    is_active: Optional[bool] = None
    can_create_api_keys: Optional[bool] = None
    can_import: Optional[bool] = None
    unlock: Optional[bool] = None

    @field_validator("role")
    @classmethod
    def _role(cls, v):
        if v is not None and v not in ("admin", "user"):
            raise ValueError("role must be 'admin' or 'user'")
        return v


class ResetPassword(BaseModel):
    password: Optional[str] = Field(default=None, max_length=_MAX_PASSWORD)
    # On by default: a reset usually means the old password was exposed, and
    # a key made with it would otherwise outlive it.
    revoke_api_keys: bool = True

    @field_validator("password")
    @classmethod
    def _pw(cls, v):
        if v is not None and len(v) < 8:
            raise ValueError("Password must be at least 8 characters")
        return v


class SessionOut(BaseModel):
    id: int
    created_at: Optional[datetime]
    last_used_at: Optional[datetime]
    expires_at: Optional[datetime]
    ip: Optional[str]
    user_agent: Optional[str]
    current: bool = False



class DirectoryEntry(BaseModel):
    id: int
    username: str


class AccountOut(UserAdminOut):
    sessions: list[SessionOut] = []
    api_keys: list[ApiKeyOut] = []


class UserStatsOut(BaseModel):
    account: AccountOut
    stats: GlobalStatsOut


# ── Helpers ───────────────────────────────────────────────────────────────────

def _users_enabled(db: Session) -> None:
    if not is_auth_required(db):
        raise HTTPException(
            status_code=403,
            detail="Turn on login under Settings → Account before adding users. "
                   "With login off, everyone who reaches this server is the admin.",
        )


def _admin_session(request: Request, admin: User = Depends(require_admin), db: Session = Depends(get_db)) -> User:
    """Admin, by browser session, on an instance with login on. (A temporary
    password opens nothing outside /api/auth/: see AuthMiddleware.)"""
    require_session(request)
    _users_enabled(db)
    return admin


def _admin_read(admin: User = Depends(require_admin), db: Session = Depends(get_db)) -> User:
    """Admin reads: any admin credential, but never on an open instance (with
    login off there are no accounts to read about)."""
    _users_enabled(db)
    return admin


def _not_another_admin(target: User, admin: User, what: str) -> None:
    """Admins are peers: nobody resets, revokes or impersonates another admin."""
    if target.role == "admin" and target.id != admin.id:
        raise HTTPException(status_code=409, detail=f"Another admin's account can't be {what}. Admins manage their own credentials.")


def _only_root_touches_admins(target: User, admin: User, what: str) -> None:
    """Deleting, demoting, deactivating or re-permissioning another admin is
    the primary admin's call alone — otherwise "peers" would be a formality
    (demote, reset the password, promote again)."""
    if target.role == "admin" and target.id != admin.id and not admin.is_root_admin:
        raise HTTPException(status_code=409, detail=f"Another admin's account can only be {what} by the primary admin.")


def _get(db: Session, user_id: int) -> User:
    u = db.get(User, user_id)
    if u is None:
        raise HTTPException(status_code=404, detail="User not found")
    return u


def _counts(db: Session, user_ids: list[int]) -> dict[int, dict]:
    out = {uid: {"session_count": 0, "api_key_count": 0, "feeds_total": 0, "episodes_total": 0, "storage_bytes": 0}
           for uid in user_ids}
    if not user_ids:
        return out
    for uid, n in db.query(AuthSession.user_id, func.count()).filter(AuthSession.user_id.in_(user_ids)).group_by(AuthSession.user_id):
        out[uid]["session_count"] = n
    for uid, n in db.query(ApiKey.user_id, func.count()).filter(ApiKey.user_id.in_(user_ids)).group_by(ApiKey.user_id):
        out[uid]["api_key_count"] = n
    for uid, n in (db.query(Feed.owner_id, func.count()).filter(Feed.owner_id.in_(user_ids), Feed.primary_feed_id.is_(None))
                   .group_by(Feed.owner_id)):
        out[uid]["feeds_total"] = n
    rows = (db.query(Feed.owner_id, func.count(Episode.id),
                     func.coalesce(func.sum(func.iif(Episode.status == "downloaded", Episode.file_size, 0)), 0))
            .join(Episode, Episode.feed_id == Feed.id)
            .filter(Feed.owner_id.in_(user_ids), Episode.hidden.is_(False))
            .group_by(Feed.owner_id).all())
    for uid, n, b in rows:
        out[uid]["episodes_total"] = n
        out[uid]["storage_bytes"] = int(b or 0)
    return out


def _out(u: User, counts: dict) -> UserAdminOut:
    return UserAdminOut(
        id=u.id, username=u.username, role=u.role, is_active=bool(u.is_active), storage_root=u.storage_root,
        is_root_admin=u.is_root_admin, can_create_api_keys=bool(u.can_create_api_keys),
        can_import=bool(u.can_import), must_change_password=bool(u.must_change_password),
        locked_until=u.locked_until, created_at=u.created_at, created_by=u.created_by,
        last_login_at=u.last_login_at, last_login_ip=u.last_login_ip,
        last_login_user_agent=u.last_login_user_agent, **counts,
    )


def _one(db: Session, u: User) -> UserAdminOut:
    return _out(u, _counts(db, [u.id])[u.id])


def _other_active_admins(db: Session, user_id: int) -> int:
    return db.query(func.count(User.id)).filter(
        User.id != user_id, User.role == "admin", User.is_active.is_(True)).scalar() or 0


# ── Endpoints ─────────────────────────────────────────────────────────────────

@router.get("/directory", response_model=list[DirectoryEntry])
def directory(request: Request, user: CurrentUser, db: Session = Depends(get_db)):
    """Who a podcast can be shared with: every active account but the
    caller. Browser session only, like sharing itself (a leaked key need not
    list the accounts). Empty while login is off (nobody else to share with)."""
    if not is_auth_required(db):
        return []
    require_session(request)
    rows = (db.query(User.id, User.username).filter(User.is_active.is_(True), User.id != user.id)
            .order_by(func.lower(User.username)).all())
    return [DirectoryEntry(id=i, username=n) for i, n in rows]


@router.get("", response_model=list[UserAdminOut])
def list_users(db: Session = Depends(get_db), admin: User = Depends(_admin_read)):
    users = db.query(User).order_by(User.id).all()
    counts = _counts(db, [u.id for u in users])
    return [_out(u, counts[u.id]) for u in users]


@router.post("", response_model=UserCreatedOut, status_code=201)
def create_user(body: UserCreate, db: Session = Depends(get_db), admin: User = Depends(_admin_session)):
    try:
        username = validate_username(body.username)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    if db.query(User.id).filter(func.lower(User.username) == username.lower()).first():
        raise HTTPException(status_code=409, detail="That username is already taken")
    # A folder already there would be the new account's library from day one
    # (and the startup scan would adopt whatever is in it). Deleted accounts'
    # folders are moved aside, so this only fires for something put there by hand.
    import os
    from app.models import GlobalSettings
    from app.paths import users_dir
    existing_dir = os.path.join(users_dir(db.query(GlobalSettings).first()), username)
    if os.path.isdir(existing_dir) and any(os.scandir(existing_dir)):
        raise HTTPException(status_code=409, detail=f"A folder named users/{username} already exists and is not empty. "
                                                    "Move or remove it first so the new account starts clean.")
    temp = None
    password = body.password
    if not password:
        temp = password = secrets.token_urlsafe(TEMP_PASSWORD_BYTES)
    if password.lower() == username.lower():
        raise HTTPException(status_code=422, detail="The password must not be the username")
    u = User(username=username, password_hash=hash_password(password), role=body.role, is_active=True,
             storage_root=f"users/{username}", can_create_api_keys=body.can_create_api_keys,
             can_import=body.can_import, must_change_password=temp is not None, created_by=admin.id)
    db.add(u)
    db.flush()
    from app.models import DEFAULT_ID3_MAPPING
    db.add(UserSettings(user_id=u.id, default_id3_mapping=dict(DEFAULT_ID3_MAPPING)))
    db.commit()
    from app.routers.playlists import ensure_system_playlists
    ensure_system_playlists(db, u.id)
    log.info("Admin '%s' created user '%s' (role=%s, keys=%s, import=%s, temporary password=%s)",
             admin.username, u.username, u.role, u.can_create_api_keys, u.can_import, temp is not None)
    return UserCreatedOut(**_one(db, u).model_dump(), temporary_password=temp)


@router.get("/{user_id}", response_model=UserAdminOut)
def get_user(user_id: int, db: Session = Depends(get_db), admin: User = Depends(_admin_read)):
    return _one(db, _get(db, user_id))


@router.patch("/{user_id}", response_model=UserAdminOut)
def patch_user(user_id: int, body: UserPatch, db: Session = Depends(get_db), admin: User = Depends(_admin_session)):
    u = _get(db, user_id)
    demote = body.role == "user" or body.is_active is False
    if demote and u.id == admin.id:
        raise HTTPException(status_code=409, detail="You can't demote or deactivate your own account.")
    if demote and u.is_root_admin:
        raise HTTPException(status_code=409, detail="The primary admin account can't be demoted or deactivated.")
    if demote and u.role == "admin" and _other_active_admins(db, u.id) == 0:
        raise HTTPException(status_code=409, detail="That would leave no active admin.")
    if body.unlock or any(v is not None for v in (body.role, body.is_active, body.can_create_api_keys, body.can_import)):
        _only_root_touches_admins(u, admin, "changed")
    if body.role == "admin" and u.role != "admin":
        # Keys an admin made for this account would become keys to another
        # admin's, which nobody may hold (see _not_another_admin).
        db.query(ApiKey).filter(ApiKey.user_id == u.id, ApiKey.created_by != u.id).delete(synchronize_session=False)
    if body.role is not None:
        u.role = body.role
    if body.is_active is not None:
        u.is_active = body.is_active
        if not body.is_active:
            # Locked out at their next request; keys resolve to nothing until re-activation.
            db.query(AuthSession).filter(AuthSession.user_id == u.id).delete(synchronize_session=False)
    if body.can_create_api_keys is not None:
        u.can_create_api_keys = body.can_create_api_keys
    if body.can_import is not None:
        u.can_import = body.can_import
    if body.unlock:
        from app.auth import clear_account_locks
        clear_account_locks(u.id)
        u.locked_until = None
        u.failed_login_count = 0
    db.commit()
    log.info("Admin '%s' updated user '%s': %s", admin.username, u.username,
             ", ".join(f"{k}={v}" for k, v in body.model_dump(exclude_none=True).items()))
    return _one(db, u)


@router.post("/{user_id}/reset-password")
def reset_password(user_id: int, body: ResetPassword, db: Session = Depends(get_db),
                   admin: User = Depends(_admin_session)):
    u = _get(db, user_id)
    if u.id == admin.id:
        raise HTTPException(status_code=409, detail="Change your own password under Settings → Account.")
    _not_another_admin(u, admin, "reset")
    temp = None
    password = body.password
    if not password:
        temp = password = secrets.token_urlsafe(TEMP_PASSWORD_BYTES)
    u.password_hash = hash_password(password)
    u.must_change_password = True
    u.failed_login_count = 0
    u.locked_until = None
    db.query(AuthSession).filter(AuthSession.user_id == u.id).delete(synchronize_session=False)
    revoked = 0
    if body.revoke_api_keys:
        revoked = db.query(ApiKey).filter(ApiKey.user_id == u.id).delete(synchronize_session=False)
    db.commit()
    log.info("Admin '%s' reset the password of '%s' (keys revoked: %d)", admin.username, u.username, revoked)
    return {"ok": True, "temporary_password": temp, "revoked_keys": revoked}


@router.delete("/{user_id}")
def delete_user(user_id: int, delete_files: bool = False, db: Session = Depends(get_db),
                admin: User = Depends(_admin_session)):
    u = _get(db, user_id)
    if u.id == admin.id:
        raise HTTPException(status_code=409, detail="You can't delete your own account.")
    if u.is_root_admin:
        raise HTTPException(status_code=409, detail="The primary admin account can't be deleted.")
    _only_root_touches_admins(u, admin, "deleted")
    from app.paths import purge_user_library_files, retire_user_folder
    from app.scheduler import remove_feed_job
    from types import SimpleNamespace
    gone = SimpleNamespace(id=u.id, username=u.username, storage_root=u.storage_root)
    feed_ids = [f for (f,) in db.query(Feed.id).filter(Feed.owner_id == u.id).all()]
    feeds_deleted = len(feed_ids)
    files = size = 0
    db.expunge(u)
    # Rows first (every FK on the way cascades: episodes, shares, playlist
    # rows, listening state, sessions, keys, settings, player state, playlists).
    db.execute(text("DELETE FROM feeds WHERE owner_id = :id"), {"id": gone.id})
    db.execute(text("DELETE FROM users WHERE id = :id"), {"id": gone.id})
    db.commit()
    for fid in feed_ids:
        remove_feed_job(fid)
    retired = None
    if delete_files:
        # Only ever the account's own sandbox; the helper refuses anything else.
        files, size = purge_user_library_files(gone, db)
    else:
        # Kept files move aside so a later account with this name starts clean.
        retired = retire_user_folder(gone, db)
    log.info("Admin '%s' deleted user '%s' (feeds=%d, files=%d, bytes=%d, delete_files=%s%s)",
             admin.username, gone.username, feeds_deleted, files, size, delete_files,
             f", folder kept as {retired}" if retired else "")
    return {"ok": True, "feeds_deleted": feeds_deleted, "files_deleted": files, "bytes_freed": size,
            "kept_folder": retired}


@router.get("/{user_id}/sessions", response_model=list[SessionOut])
def list_sessions(user_id: int, request: Request, db: Session = Depends(get_db), admin: User = Depends(_admin_read)):
    u = _get(db, user_id)
    mine = getattr(request.state, "session_token", None)
    rows = db.query(AuthSession).filter(AuthSession.user_id == u.id).order_by(AuthSession.last_used_at.desc().nullslast()).all()
    return [SessionOut(id=s.id, created_at=s.created_at, last_used_at=s.last_used_at, expires_at=s.expires_at,
                       ip=s.ip, user_agent=s.user_agent, current=(mine is not None and s.token == session_key(mine))) for s in rows]


@router.delete("/{user_id}/sessions")
def revoke_sessions(user_id: int, db: Session = Depends(get_db), admin: User = Depends(_admin_session)):
    u = _get(db, user_id)
    _not_another_admin(u, admin, "signed out")
    n = db.query(AuthSession).filter(AuthSession.user_id == u.id).delete(synchronize_session=False)
    db.commit()
    log.info("Admin '%s' signed '%s' out everywhere (%d session(s))", admin.username, u.username, n)
    return {"revoked": n}


@router.delete("/{user_id}/sessions/{session_id}", status_code=204)
def revoke_session(user_id: int, session_id: int, db: Session = Depends(get_db), admin: User = Depends(_admin_session)):
    u = _get(db, user_id)
    _not_another_admin(u, admin, "signed out")
    s = db.query(AuthSession).filter(AuthSession.id == session_id, AuthSession.user_id == u.id).first()
    if s is None:
        raise HTTPException(status_code=404, detail="Session not found")
    db.delete(s)
    db.commit()


@router.get("/{user_id}/api-keys", response_model=list[ApiKeyOut])
def list_keys(user_id: int, db: Session = Depends(get_db), admin: User = Depends(_admin_read)):
    u = _get(db, user_id)
    return db.query(ApiKey).filter(ApiKey.user_id == u.id).order_by(ApiKey.created_at.desc()).all()


@router.post("/{user_id}/api-keys", response_model=ApiKeyCreated)
def create_key(user_id: int, body: ApiKeyCreate, db: Session = Depends(get_db), admin: User = Depends(_admin_session)):
    """A key the admin hands to a device on the user's behalf. Bypasses the
    account's own key permission (this IS the admin granting it)."""
    from app.models import GlobalSettings
    u = _get(db, user_id)
    _not_another_admin(u, admin, "given a key")
    if not u.is_active:
        raise HTTPException(status_code=409, detail="That account is disabled")
    gs = db.query(GlobalSettings).first()
    if not gs or not gs.api_enabled:
        raise HTTPException(status_code=403, detail="External API access is disabled. Enable it under Settings → External API.")
    created = issue_api_key(db, u, body.name, admin)
    log.info("Admin '%s' created API key '%s' for '%s' (%s…)", admin.username, created.name, u.username, created.key_prefix)
    return created


@router.delete("/{user_id}/api-keys/{key_id}", status_code=204)
def revoke_key(user_id: int, key_id: int, db: Session = Depends(get_db), admin: User = Depends(_admin_session)):
    u = _get(db, user_id)
    _not_another_admin(u, admin, "stripped of keys")
    key = db.query(ApiKey).filter(ApiKey.id == key_id, ApiKey.user_id == u.id).first()
    if key is None:
        raise HTTPException(status_code=404, detail="API key not found")
    name, prefix = key.name, key.key_prefix
    db.delete(key)
    db.commit()
    log.info("Admin '%s' revoked API key '%s' of '%s' (%s…)", admin.username, name, u.username, prefix)


@router.get("/{user_id}/stats", response_model=UserStatsOut)
def user_stats(user_id: int, request: Request, db: Session = Depends(get_db), admin: User = Depends(_admin_read)):
    """What the Users page shows for one account: exactly the numbers that
    account sees on its own Stats page, plus the account's logins, sessions
    and keys."""
    u = _get(db, user_id)
    base = _one(db, u)
    sessions = list_sessions(user_id, request, db, admin)
    keys = list_keys(user_id, db, admin)
    return UserStatsOut(
        account=AccountOut(**base.model_dump(), sessions=sessions,
                           api_keys=[ApiKeyOut.model_validate(k) for k in keys]),
        stats=compute_global_stats(db, u),
    )


@router.get("/{user_id}/stats/feeds/{feed_id}", response_model=FeedStatsOut)
def user_feed_stats(user_id: int, feed_id: int, db: Session = Depends(get_db), admin: User = Depends(_admin_read)):
    u = _get(db, user_id)
    return compute_feed_stats(db, u, feed_id)
