"""Authentication and first-run setup endpoints."""
import logging
from typing import Optional

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from app.auth import (
    account_locked_for,
    record_password_failure,
    COOKIE_NAME,
    SESSION_LIFETIME,
    client_ip,
    session_key,
    check_rate_limit,
    clear_failures,
    cookie_secure_for,
    create_session,
    delete_session,
    issue_api_key,
    hash_password,
    remaining_attempts,
    verify_user_password,
    is_auth_required,
)
from app.database import get_db
from app.schemas import ApiKeyCreated

log = logging.getLogger(__name__)

router = APIRouter(tags=["auth"])

# ── Schemas ───────────────────────────────────────────────────────────────────

class AuthPermissionsOut(BaseModel):
    can_create_api_keys: bool = False
    can_import: bool = False


class AuthStatusOut(BaseModel):
    setup_complete: bool
    auth_enabled: bool
    logged_in: bool
    # Who the caller is, when logged in (null otherwise). Additive: older
    # clients read only the three fields above.
    user_id: Optional[int] = None
    username: Optional[str] = None
    role: Optional[str] = None
    # The original admin, whose library is the download root; the only
    # account that changes instance-wide settings.
    is_root_admin: bool = False
    permissions: Optional[AuthPermissionsOut] = None
    must_change_password: bool = False
    auth_method: str = "none"


# Credentials are bounded because /api/auth/login is reachable without
# authenticating. Unbounded, every attempt allocates and hashes whatever was
# sent — up to the 50 MB body cap — which is a cheap way to spend the server's
# CPU from outside. bcrypt only reads the first 72 bytes of a password, so these
# ceilings are far past anything that can affect whether a login succeeds.
_MAX_USERNAME = 200
_MAX_PASSWORD = 1024

class LoginRequest(BaseModel):
    username: str = Field(max_length=_MAX_USERNAME)
    password: str = Field(max_length=_MAX_PASSWORD)


class CredentialsUpdate(BaseModel):
    current_password: str = Field(max_length=_MAX_PASSWORD)
    new_username: str = Field(max_length=_MAX_USERNAME)
    new_password: str = Field(max_length=_MAX_PASSWORD)
    # When True, delete every AuthSession row *except* the one the caller is
    # holding. Used for the "sign out other browser sessions" checkbox on the
    # Security panel — a natural expectation when changing the password because
    # of a suspected compromise.
    revoke_other_sessions: bool = False
    # When True, delete every ApiKey row so no Android/script credential
    # survives the password change. Also lets the user roll their keys wholesale
    # without visiting the External API panel.
    revoke_all_api_keys: bool = False

    @field_validator("new_password")
    @classmethod
    def password_length(cls, v: str) -> str:
        if len(v) < 8:
            raise ValueError("Password must be at least 8 characters")
        return v

    @field_validator("new_username")
    @classmethod
    def username_not_empty(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Username must not be empty")
        return v


class DisableAuthRequest(BaseModel):
    """Credentials re-entered to confirm turning login off.

    Both are optional so the endpoint can still be called on an instance where
    auth was never configured — there is nothing to prove in that case, and the
    handler only checks them when authentication is actually in force.
    """

    username: Optional[str] = Field(default=None, max_length=_MAX_USERNAME)
    password: Optional[str] = Field(default=None, max_length=_MAX_PASSWORD)


class ExchangeKeyRequest(BaseModel):
    name: str = Field(max_length=200)

    @field_validator("name")
    @classmethod
    def name_not_empty(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Name must not be empty")
        return v


class SetupCompleteRequest(BaseModel):
    # Auth. Also reachable before authentication — the setup wizard runs on a
    # fresh install — so bounded for the same reason as LoginRequest.
    enable_auth: bool = False
    username: Optional[str] = Field(default=None, max_length=_MAX_USERNAME)
    password: Optional[str] = Field(default=None, max_length=_MAX_PASSWORD)
    # Settings applied during wizard
    theme: Optional[str] = None
    download_path: Optional[str] = None
    filename_date_prefix: Optional[bool] = None
    filename_episode_number: Optional[bool] = None
    organize_by_year: Optional[bool] = None
    save_xml: Optional[bool] = None
    timezone: Optional[str] = None
    api_enabled: Optional[bool] = None
    default_play_order: Optional[str] = None   # 'newest' | 'oldest'


# ── Endpoints ─────────────────────────────────────────────────────────────────

def _set_session_cookie(response: Response, request: Request, token: str) -> None:
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=int(SESSION_LIFETIME.total_seconds()),
        httponly=True,
        samesite="strict",
        secure=cookie_secure_for(request),
        path="/",
    )


def _find_user(db: Session, username: str):
    from sqlalchemy import func
    from app.models import User
    name = (username or "").strip()
    if not name:
        return None
    # Exactly as typed first: SQLite's lower() folds ASCII only, so an
    # upgraded admin named "Émile" would otherwise never match.
    return (db.query(User).filter(User.username == name).first()
            or db.query(User).filter(func.lower(User.username) == name.lower()).first())


def _root_admin(db: Session):
    from app.models import User
    from app.users import root_admin_id
    return db.get(User, root_admin_id(db))


def _session_user(request: Request, db: Session, cc_session: Optional[str]):
    """The user behind a cookie session, or None. /api/auth/ is exempt from
    AuthMiddleware (see _AUTH_EXEMPT_PREFIXES in app/main.py), so handlers that
    need a logged-in caller check for one themselves."""
    from app.auth import validate_session
    from app.models import User
    if not cc_session:
        return None
    uid = validate_session(cc_session, db)
    return db.get(User, uid) if uid is not None else None


@router.get("/api/auth/status", response_model=AuthStatusOut)
def auth_status(request: Request, db: Session = Depends(get_db)):
    from app.models import GlobalSettings, User
    from app.users import has_permission, resolve_identity
    gs = db.query(GlobalSettings).first()
    setup_complete = bool(gs and gs.setup_complete)
    auth_enabled = is_auth_required(db)
    # A client authenticating by API key is logged in just as much as one
    # holding a cookie; with login off everyone is the root admin.
    ident = resolve_identity(request, db)
    user = db.get(User, ident.user_id) if ident.user_id is not None else None
    if user is None:
        return AuthStatusOut(setup_complete=setup_complete, auth_enabled=auth_enabled, logged_in=False)
    return AuthStatusOut(
        setup_complete=setup_complete,
        auth_enabled=auth_enabled,
        logged_in=True,
        user_id=user.id,
        username=user.username,
        role=user.role,
        is_root_admin=user.is_root_admin,
        permissions=AuthPermissionsOut(
            can_create_api_keys=has_permission(user, "can_create_api_keys"),
            can_import=has_permission(user, "can_import"),
        ),
        must_change_password=bool(user.must_change_password),
        auth_method=ident.auth_method,
    )


@router.post("/api/auth/login")
def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    from datetime import datetime as _dt
    from app.users import user_agent_of
    ip = client_ip(request)

    if not check_rate_limit(ip):
        raise HTTPException(status_code=429, detail="Too many login attempts. Please wait a few minutes.")

    if not is_auth_required(db):
        raise HTTPException(status_code=400, detail="Authentication is not configured")

    user = _find_user(db, body.username)
    # bcrypt always runs — against the account's hash or a dummy one — so the
    # response time is the same whether or not the username exists.
    password_ok = verify_user_password(user, body.password)
    locked = account_locked_for(user, ip)
    account_ok = user is not None and user.is_active and bool(user.password_hash) and not locked

    if not (account_ok and password_ok):
        # The response is the generic 401 whether the password was wrong or the
        # account is locked against this address, so a lock is not visible from
        # outside (the admin sees it).
        record_password_failure(user, ip, db)
        log.warning("Failed login attempt for username '%s' from %s", body.username, ip)
        left = remaining_attempts(ip)
        body_content: dict = {"detail": "Username and password do not match."}
        if left <= 3:
            body_content["remaining"] = left
        return JSONResponse(status_code=401, content=body_content)

    clear_failures(ip, user.id)
    ua = user_agent_of(request)
    user.last_login_at = _dt.utcnow()
    user.last_login_ip = ip
    user.last_login_user_agent = ua
    user.failed_login_count = 0
    user.locked_until = None
    db.commit()
    token = create_session(db, user.id, ip, ua)
    _set_session_cookie(response, request, token)
    log.info("Login successful for user '%s' from %s", user.username, ip)
    return {"ok": True, "must_change_password": bool(user.must_change_password)}


@router.post("/api/auth/logout")
def logout(
    response: Response,
    db: Session = Depends(get_db),
    cc_session: Optional[str] = Cookie(default=None),
):
    if cc_session:
        delete_session(cc_session, db)
    response.delete_cookie(key=COOKIE_NAME, path="/")
    log.info("User logged out")
    return {"ok": True}


@router.put("/api/auth/credentials")
def update_credentials(
    body: CredentialsUpdate,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    cc_session: Optional[str] = Cookie(default=None),
):
    """Change the caller's own username and password; requires the current
    password to confirm identity. On an instance with login off this is how
    login gets switched on: it sets credentials on the root admin.

    Two optional flags let the caller nuke ambient credentials in the same
    request — natural if they're changing password because of a suspected
    compromise. Both are scoped to the caller's own account:
      revoke_other_sessions — deletes every session of theirs except this one
      revoke_all_api_keys   — deletes every API key of theirs
    """
    from app.models import AuthSession, ApiKey, GlobalSettings
    from app.users import user_agent_of
    gs = db.query(GlobalSettings).first()
    if not gs:
        raise HTTPException(status_code=404, detail="Settings not found")

    enabling = not is_auth_required(db)
    if enabling:
        user = _root_admin(db)
    else:
        # Must be authenticated to change credentials — by a session, not a key.
        user = _session_user(request, db, cc_session)
        if user is None:
            raise HTTPException(status_code=401, detail="Authentication required")
        ip = client_ip(request)
        if not check_rate_limit(ip):
            raise HTTPException(status_code=429, detail="Too many failed attempts. Please wait a few minutes.")
        if account_locked_for(user, ip) or not verify_user_password(user, body.current_password):
            # 403, not 401. The session is valid — it is this one action that is
            # refused. Answering 401 told the client its session had lapsed, so
            # the global handler logged the user out for mistyping a password
            # they were only being asked to confirm. The miss counts like a
            # failed login, so this is not a lock-free way to guess.
            record_password_failure(user, ip, db, "password confirmation")
            raise HTTPException(status_code=403, detail="Current password is incorrect")
        clear_failures(ip, user.id)

    new_name = body.new_username   # stripped and length-checked by the model
    if new_name.lower() != (user.username or "").lower():
        # Usernames are folder names, fixed at creation. Only the root admin
        # (whose library is at the download root, not under users/) may rename.
        if user.storage_root:
            raise HTTPException(status_code=403, detail="Usernames can't be changed: they name the account's folder.")
        if _find_user(db, new_name) is not None:
            raise HTTPException(status_code=409, detail="That username is already taken")
        user.username = new_name
    if body.new_password.lower() == user.username.lower():
        raise HTTPException(status_code=422, detail="The password must not be the username")
    user.password_hash = hash_password(body.new_password)
    user.must_change_password = False
    gs.auth_enabled = True

    revoked_sessions = 0
    if body.revoke_other_sessions:
        q = db.query(AuthSession).filter(AuthSession.user_id == user.id)
        if cc_session:
            q = q.filter(AuthSession.token != session_key(cc_session))
        revoked_sessions = q.delete(synchronize_session=False)

    revoked_keys = 0
    if body.revoke_all_api_keys:
        revoked_keys = db.query(ApiKey).filter(ApiKey.user_id == user.id).delete(synchronize_session=False)

    from app.users import sync_legacy_credentials
    sync_legacy_credentials(db)
    db.commit()
    if enabling:
        # Login is now required; without a cookie the caller would be locked
        # out by their own request.
        token = create_session(db, user.id, client_ip(request), user_agent_of(request))
        _set_session_cookie(response, request, token)
    log.info(
        "Credentials updated for user '%s' (revoked_sessions=%d, revoked_keys=%d)",
        user.username, revoked_sessions, revoked_keys,
    )
    return {"ok": True, "revoked_sessions": revoked_sessions, "revoked_keys": revoked_keys}


@router.post("/api/auth/disable")
def disable_auth(
    body: DisableAuthRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    cc_session: Optional[str] = Cookie(default=None),
):
    """Disable the login requirement entirely.

    Requires the root admin's username and password to be re-entered, not
    merely a valid session. This is the most destructive action the app offers
    — it throws the instance open to anyone who can reach it AND discards the
    stored credentials, so it cannot be undone by anyone who does not already
    know them. Gating that on "a session cookie exists" meant an unattended
    logged-in browser, or a stolen cookie, was enough to permanently open the
    server.

    Refused while other accounts exist: with login off every request is the
    root admin, so their libraries would become unreachable and their keys
    would resolve to nobody.
    """
    from app.models import GlobalSettings, AuthSession, User
    gs = db.query(GlobalSettings).first()
    if not gs:
        raise HTTPException(status_code=404, detail="Settings not found")

    admin = _root_admin(db)

    # Keyed on whether credentials EXIST, not on whether login is currently
    # enforced: the question is "are there credentials to prove ownership of".
    credentials_exist = bool(admin.password_hash)

    if credentials_exist:
        # The session is only demanded when login is actually being enforced —
        # otherwise there is no way to hold one, and clearing leftover credentials
        # on an already-open instance would be impossible.
        if is_auth_required(db) and _session_user(request, db, cc_session) is None:
            raise HTTPException(status_code=401, detail="Authentication required")

        # Rate limited on the same counter as login: this endpoint verifies a
        # password, so without it the confirmation step would be a brute-force
        # oracle that happens to bypass the login screen's limiter.
        ip = client_ip(request)
        if not check_rate_limit(ip):
            raise HTTPException(
                status_code=429,
                detail="Too many failed attempts. Please wait a few minutes.",
            )

        # bcrypt runs regardless of whether the username matched, so the response
        # time does not reveal which half was wrong. Empty rather than None: a
        # missing password is an ordinary failed attempt.
        username_ok = (body.username or "").strip().lower() == admin.username.lower()
        password_ok = verify_user_password(admin, body.password or "") and not account_locked_for(admin, ip)
        if not username_ok or not password_ok:
            record_password_failure(admin, ip, db, "disable-login confirmation")
            log.warning("Failed attempt to disable authentication from %s", ip)
            # 403 rather than 401 for the same reason as update_credentials: the
            # caller is authenticated, they just failed to confirm. A 401 here
            # reads as "your session died" and bounces them to the login screen.
            raise HTTPException(
                status_code=403, detail="Username and password do not match."
            )

        clear_failures(ip, admin.id)
        log.info("Disabling authentication: credentials verified")
    else:
        # Says so out loud, because from the outside this is indistinguishable
        # from the check having been skipped by mistake.
        log.warning(
            "Disabling authentication without verification: no password is set on "
            "this instance, so there was nothing to confirm against"
        )

    # Only now, so a stranger can't learn whether other accounts exist.
    if db.query(User.id).filter(User.id != admin.id).first() is not None:
        raise HTTPException(status_code=409, detail="Login can't be turned off while other user accounts "
                                                    "exist. Delete them under Users first.")

    gs.auth_enabled = False
    admin.password_hash = None
    db.query(AuthSession).delete()
    from app.users import sync_legacy_credentials
    sync_legacy_credentials(db)
    db.commit()
    response.delete_cookie(key=COOKIE_NAME, path="/")
    log.info("Authentication disabled")
    return {"ok": True}


@router.post("/api/auth/exchange-key", response_model=ApiKeyCreated)
def exchange_session_for_key(
    body: ExchangeKeyRequest,
    request: Request,
    db: Session = Depends(get_db),
    cc_session: Optional[str] = Cookie(default=None),
):
    """Trade a valid login session for a long-lived API key.

    Lets a native client log in once with username and password, then hold a
    credential that never expires — instead of a session cookie whose client-side
    lifetime is fixed at issue time and silently lapses.

    SECURITY: /api/auth/ is exempt from AuthMiddleware (see _AUTH_EXEMPT_PREFIXES
    in app/main.py), so this endpoint has to check the session itself, the same
    way update_credentials and disable_auth do. Without that check anyone able to
    reach the port could mint a key without ever logging in.

    A caller holding only an API key has no session cookie, so it fails the check
    below — keys cannot mint further keys, matching app/routers/api_keys.py. With
    login off the caller is the root admin, so enrolling a phone still works
    and the key belongs to that account. Minting is also a per-account
    permission (admins always have it), and is refused until a temporary
    password handed over by an admin has been replaced — a one-time password
    must not quietly become a permanent credential.
    """
    from app.models import GlobalSettings
    from app.users import has_permission

    if is_auth_required(db):
        user = _session_user(request, db, cc_session)
        if user is None:
            raise HTTPException(status_code=401, detail="Authentication required")
    else:
        user = _root_admin(db)

    gs = db.query(GlobalSettings).first()
    if not gs or not gs.api_enabled:
        raise HTTPException(
            status_code=403,
            detail="External API access is disabled. Enable it under Settings → External API.",
        )
    if not has_permission(user, "can_create_api_keys"):
        raise HTTPException(
            status_code=403,
            detail="Your account isn't allowed to create API keys. Ask your admin to enable this for you.",
        )
    if user.must_change_password:
        raise HTTPException(status_code=403, detail="Change your temporary password before creating API keys.")

    created = issue_api_key(db, user, body.name, user)
    log.info("API key '%s' issued to '%s' via session exchange (%s…)", created.name, user.username, created.key_prefix)
    return created


@router.post("/api/setup/complete")
def complete_setup(
    body: SetupCompleteRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    cc_session: Optional[str] = Cookie(default=None),
):
    """Mark setup as complete, apply wizard settings, and trigger the startup scan."""
    from app.models import GlobalSettings, User
    gs = db.query(GlobalSettings).first()
    if not gs:
        raise HTTPException(status_code=404, detail="Settings not found")

    if gs.setup_complete:
        raise HTTPException(status_code=403, detail="Setup has already been completed")

    from app.users import user_agent_of, user_settings_for
    admin = _root_admin(db)
    # This route needs no login, so on its own it would hand the root admin
    # account to whoever calls it first. Login can be switched on, and
    # accounts created, from Settings before the wizard is finished; from then
    # on only the root admin's own session may complete it, and it may not
    # open an instance that has other accounts.
    others = db.query(User.id).filter(User.id != admin.id).first() is not None
    if is_auth_required(db) or others:
        caller = _session_user(request, db, cc_session)
        if caller is None or caller.id != admin.id:
            raise HTTPException(status_code=403, detail="Sign in as the admin to finish setup")
        if others and not body.enable_auth:
            raise HTTPException(status_code=409, detail="Login can't be turned off while other accounts exist")
    if body.enable_auth:
        if not body.username or not body.password:
            raise HTTPException(status_code=400, detail="Username and password are required")
        if len(body.password) < 8:
            raise HTTPException(status_code=400, detail="Password must be at least 8 characters")
        clash = _find_user(db, body.username.strip())
        if clash is not None and clash.id != admin.id:
            raise HTTPException(status_code=409, detail="That username is taken")
        gs.auth_enabled = True
        admin.username = body.username.strip()
        admin.password_hash = hash_password(body.password)
    else:
        gs.auth_enabled = False

    # The wizard's per-person choices are the admin's own settings; the
    # instance-wide ones go on GlobalSettings.
    us = user_settings_for(admin.id, db)
    if body.theme is not None:
        us.theme = body.theme
    if body.download_path is not None:
        gs.download_path = body.download_path
    if body.filename_date_prefix is not None:
        us.filename_date_prefix = body.filename_date_prefix
    if body.filename_episode_number is not None:
        us.filename_episode_number = body.filename_episode_number
    if body.organize_by_year is not None:
        us.organize_by_year = body.organize_by_year
    if body.save_xml is not None:
        us.save_xml = body.save_xml
    if body.timezone is not None:
        gs.timezone = body.timezone
    if body.api_enabled is not None:
        gs.api_enabled = body.api_enabled
    if body.default_play_order in ("newest", "oldest"):
        us.default_play_order = body.default_play_order

    gs.setup_complete = True
    from app.users import sync_legacy_credentials
    sync_legacy_credentials(db)
    db.commit()
    log.info("Setup completed. Auth: %s", "enabled" if gs.auth_enabled else "disabled")

    # Create a session cookie if auth was just configured
    if gs.auth_enabled:
        token = create_session(db, admin.id, client_ip(request), user_agent_of(request))
        _set_session_cookie(response, request, token)

    # Now that setup is complete, kick off the startup scan
    from app.startup_scan import run_in_background as _startup_scan
    _startup_scan()

    return {"ok": True}
