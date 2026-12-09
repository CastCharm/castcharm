"""Who is making this request, and what may they do.

One account per person. The root admin (storage_root == '') is the account a
single-user install always had; with login switched off every request runs as
that account, which is what keeps an open instance behaving exactly as before.
"""
import logging
import re
from dataclasses import dataclass
from typing import Annotated, Callable, Optional

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import GlobalSettings, User, UserSettings, USER_SETTING_FIELDS

log = logging.getLogger(__name__)


# ── Identity ──────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Identity:
    user_id: Optional[int]          # None = not authenticated
    auth_method: str                # "none" (open instance) | "session" | "api_key"
    api_key_id: Optional[int] = None
    session_token: Optional[str] = None
    # Signed in with a password an admin issued: everything but choosing a
    # new one is refused (app.main.AuthMiddleware).
    must_change_password: bool = False


_root_admin_id: Optional[int] = None


def root_admin_id(db: Session) -> int:
    """The root admin's id. It never changes once the database is bootstrapped,
    so it is looked up once per process."""
    global _root_admin_id
    if _root_admin_id is None:
        row = (db.query(User.id).filter(User.storage_root == "", User.role == "admin")
               .order_by(User.id).first())
        if row is None:
            raise RuntimeError("No root admin account; the database was not bootstrapped")
        _root_admin_id = int(row[0])
    return _root_admin_id


def reset_root_admin_cache() -> None:
    """Tests swap databases under the app; the cached id must follow."""
    global _root_admin_id
    _root_admin_id = None


def user_agent_of(request: Request) -> Optional[str]:
    ua = request.headers.get("User-Agent", "").strip()
    return ua[:256] or None


def resolve_identity(request: Request, db: Session) -> Identity:
    """The one place that decides who a request is from.

    Order matters: an API key
    wins over a cookie (so last_used_at is recorded even when login is off), a
    bad key counts as no key, an open instance is the root admin, and only then
    is the session cookie consulted.
    """
    from app.auth import (
        API_KEY_FAILURE_LOG_THRESHOLD, COOKIE_NAME, client_ip, extract_api_key,
        is_api_enabled, is_auth_required, record_api_key_failure,
        validate_api_key, validate_session,
    )
    api_key = extract_api_key(request)
    if api_key:
        hit = validate_api_key(api_key, db, ip=client_ip(request), user_agent=user_agent_of(request)) \
            if is_api_enabled(db) else None
        if hit is not None:
            key_id, user_id = hit
            return Identity(user_id=user_id, auth_method="api_key", api_key_id=key_id)
        client_host = request.client.host if request.client else "unknown"
        count = record_api_key_failure(client_host)
        path = request.url.path
        if count <= API_KEY_FAILURE_LOG_THRESHOLD:
            log.warning("Rejected API key for %s from %s", path, client_host)
        elif count == API_KEY_FAILURE_LOG_THRESHOLD + 1:
            log.warning("Suppressing further bad-key warnings for %s (>%d in window)",
                        client_host, API_KEY_FAILURE_LOG_THRESHOLD)
        else:
            log.debug("Rejected API key for %s from %s (throttled)", path, client_host)

    if not is_auth_required(db):
        return Identity(user_id=root_admin_id(db), auth_method="none")

    token = request.cookies.get(COOKIE_NAME)
    if token:
        user_id = validate_session(token, db)
        if user_id is not None:
            return Identity(user_id=user_id, auth_method="session", session_token=token,
                            must_change_password=bool(db.get(User, user_id).must_change_password))
    return Identity(user_id=None, auth_method="none")


# ── FastAPI dependencies ──────────────────────────────────────────────────────

def get_current_user(request: Request, db: Session = Depends(get_db)) -> User:
    """The account behind the request. 401 when there is none.

    AuthMiddleware has already resolved the identity for /api/ routes and left
    user_id on request.state; the auth-exempt routes (/api/auth/*, /api/status)
    resolve it here instead.
    """
    user_id = getattr(request.state, "user_id", None)
    if user_id is None:
        ident = resolve_identity(request, db)
        request.state.user_id = ident.user_id
        request.state.auth_method = ident.auth_method
        request.state.api_key_id = ident.api_key_id
        request.state.session_token = ident.session_token
        user_id = ident.user_id
    if user_id is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    user = db.get(User, user_id)
    if user is None or not user.is_active:
        raise HTTPException(status_code=401, detail="Authentication required")
    request.state.user = user
    return user


# The usual route parameter: `user: CurrentUser`.
CurrentUser = Annotated[User, Depends(get_current_user)]


def require_admin(user: User = Depends(get_current_user)) -> User:
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    return user


_PERMISSION_DENIED = {
    "can_create_api_keys": "Your account isn't allowed to create API keys. Ask your admin to enable this for you.",
    "can_import": "Your account isn't allowed to import from server folders. Ask your admin to enable this for you.",
}


def has_permission(user: User, flag: str) -> bool:
    """Admins hold every permission; others only what the admin granted."""
    return user.role == "admin" or bool(getattr(user, flag, False))


def require_permission(flag: str) -> Callable:
    if flag not in _PERMISSION_DENIED:
        raise ValueError(f"Unknown permission {flag!r}")

    def _dep(user: User = Depends(get_current_user)) -> User:
        if not has_permission(user, flag):
            raise HTTPException(status_code=403, detail=_PERMISSION_DENIED[flag])
        return user
    return _dep


# ── Usernames ─────────────────────────────────────────────────────────────────
# A username is also a folder name (users/<username>/), so the charset is the
# conservative intersection of what every filesystem accepts.
_USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,30}[A-Za-z0-9]$")
_WINDOWS_DEVICES = {"con", "prn", "aux", "nul"} | {f"com{i}" for i in range(1, 10)} | {f"lpt{i}" for i in range(1, 10)}
# "users" is the accounts folder; the rest are files this app writes beside a
# podcast, which the startup check uses to tell a podcast folder from the
# accounts folder.
RESERVED_USERNAMES = {"users", "castcharm.json", "complete-feed.xml", "cover.jpg", ".cover-source"}


def validate_username(name: str) -> str:
    name = (name or "").strip()
    if not _USERNAME_RE.match(name):
        raise ValueError("Username must be 3–32 characters: letters, digits, dot, underscore or hyphen, "
                         "starting and ending with a letter or digit")
    if ".." in name:
        raise ValueError("Username must not contain '..'")
    if name.lower() in RESERVED_USERNAMES or name.split(".")[0].lower() in _WINDOWS_DEVICES:
        raise ValueError("That username is reserved")
    return name


# ── Per-user settings ─────────────────────────────────────────────────────────

def user_settings_for(user_id: int, db: Session) -> UserSettings:
    """The user's settings row, created with defaults if missing. Memoised on
    the session so per-episode work does not re-query it."""
    cache = getattr(db, "_cc_user_settings", None)
    if cache is None:
        cache = db._cc_user_settings = {}
    us = cache.get(user_id)
    if us is None:
        us = db.get(UserSettings, user_id)
        if us is None:
            from app.models import DEFAULT_ID3_MAPPING
            us = UserSettings(user_id=user_id, default_id3_mapping=dict(DEFAULT_ID3_MAPPING))
            db.add(us)
            db.commit()
        cache[user_id] = us
    return us


class EffectiveSettings:
    """What a feed's files and downloads are governed by: the instance-wide
    settings plus the OWNER's per-user settings, with download_path already
    pointing into the owner's sandbox. Exposes the same attribute names the
    GlobalSettings row used to, so existing call sites read it unchanged."""

    def __init__(self, gs: GlobalSettings, us: UserSettings, owner: User):
        import os
        self._gs, self._us = gs, us
        root = gs.download_path or "/downloads"
        self.download_path = os.path.join(root, owner.storage_root) if owner.storage_root else root
        self.owner = owner

    def __getattr__(self, name):
        if name in USER_SETTING_FIELDS:
            return getattr(self._us, name)
        return getattr(self._gs, name)


def effective_settings(feed, db: Session) -> EffectiveSettings:
    """Merged settings for *feed*'s owner, memoised per session and owner."""
    cache = getattr(db, "_cc_effective", None)
    if cache is None:
        cache = db._cc_effective = {}
    owner_id = feed.owner_id
    eff = cache.get(owner_id)
    if eff is None:
        from app.paths import instance_settings
        gs = instance_settings(db)
        owner = db.get(User, owner_id)
        if owner is None:
            raise RuntimeError(f"Feed {feed.id} has no owner (owner_id={owner_id})")
        eff = EffectiveSettings(gs, user_settings_for(owner_id, db), owner)
        cache[owner_id] = eff
    return eff


def sync_legacy_credentials(db) -> None:
    """Mirror the root admin's username and password hash into the two
    legacy credential columns on global_settings. New code never reads them; a
    rollback to an older release does, and without the mirror it would start
    with login off."""
    from app.models import GlobalSettings, User
    gs = db.query(GlobalSettings).first()
    admin = db.query(User).filter(User.storage_root == "", User.role == "admin").order_by(User.id).first()
    if gs is None:
        return
    gs.auth_username = admin.username if admin and admin.password_hash else None
    gs.auth_password_hash = admin.password_hash if admin else None

