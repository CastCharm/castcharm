"""Authentication utilities for CastCharm.

Uses bcrypt (via passlib) for password hashing and server-side session tokens
stored in the database. Sessions are identified by an httpOnly cookie named
COOKIE_NAME. All sensitive comparisons go through passlib so timing is
constant and salting is automatic.
"""
import hashlib
import logging
import os
import secrets
from datetime import datetime, timedelta
from typing import Optional

from passlib.context import CryptContext
from sqlalchemy.orm import Session

log = logging.getLogger(__name__)

# bcrypt: slow by design (~100 ms per verify), auto-salted, immune to
# length-extension attacks. Industry standard for password storage.
_pwd_ctx = CryptContext(schemes=["bcrypt"], deprecated="auto")

COOKIE_NAME = "cc_session"
SESSION_LIFETIME = timedelta(days=30)


def cookie_secure_for(request) -> bool:
    """Return True when the session cookie should be marked Secure.

    Decided per request: if the client reached us over HTTPS, the cookie is
    Secure (the browser then refuses to leak it back over plain HTTP). If the
    request came in over plain HTTP — the common home-LAN case — the flag is
    off so the browser will actually store and send the cookie.

    Behind a trusted reverse proxy that terminates TLS, request.url.scheme
    already reflects X-Forwarded-Proto (see ForwardedHeadersMiddleware).
    """
    return request.url.scheme == "https"


# ── Reverse proxies ───────────────────────────────────────────────────────────
# X-Forwarded-For / -Proto are believed only from these peers. Anything else
# can forge them, and every login limiter keys on the client address, so
# trusting the world would make brute-force limits meaningless. Loopback covers
# a proxy sharing the container's network; CASTCHARM_TRUSTED_PROXIES (IPs or
# CIDR ranges) covers a proxy in another container or on the Docker host.
TRUSTED_PROXIES = ["127.0.0.1", "::1"] + [
    p.strip() for p in os.environ.get("CASTCHARM_TRUSTED_PROXIES", "").split(",") if p.strip()]


class ForwardedHeadersMiddleware:
    """uvicorn's proxy-header handling, restricted to TRUSTED_PROXIES and
    applied by the app itself so it holds however the server is launched.
    Logs once when an untrusted peer sends X-Forwarded-For, which is what a
    reverse proxy that still needs adding looks like."""

    def __init__(self, app):
        from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
        self.inner = ProxyHeadersMiddleware(app, trusted_hosts=TRUSTED_PROXIES)
        self.hinted = False

    async def __call__(self, scope, receive, send):
        if not self.hinted and scope["type"] in ("http", "websocket"):
            peer = (scope.get("client") or ("",))[0]
            if peer not in self.inner.trusted_hosts and any(k == b"x-forwarded-for" for k, _ in scope["headers"]):
                self.hinted = True
                log.warning("Ignoring X-Forwarded-For from %s. If that is your reverse proxy, add it to "
                            "CASTCHARM_TRUSTED_PROXIES so logins are rate-limited per real client.", peer)
        await self.inner(scope, receive, send)


def client_ip(request) -> str:
    return request.client.host if request.client else "unknown"

# ── Rate limiting ──────────────────────────────────────────────────────────────
# In-memory count of wrong passwords per client address, across all accounts.
# Resets on restart. Each entry remembers which account it was against, so a
# correct login clears only that account's misses: signing in to your own
# account must not reset the budget for guessing at someone else's.
_FAILURE_WINDOW = timedelta(minutes=5)
_MAX_FAILURES = 10
_failure_log: dict[str, list[tuple[datetime, Optional[int]]]] = {}

# Separate tracker for bad API-key attempts. Keys are 256-bit random so brute
# force is not the real risk — the goal here is to stop a hostile scanner from
# filling the log with a WARNING per rejected key.
API_KEY_FAILURE_LOG_THRESHOLD = 10
_api_key_failure_log: dict[str, list[datetime]] = {}


def check_rate_limit(ip: str) -> bool:
    """Return False (and prune stale entries) if this IP is over the limit."""
    now = datetime.utcnow()
    cutoff = now - _FAILURE_WINDOW
    times = [e for e in _failure_log.get(ip, []) if e[0] > cutoff]
    _failure_log[ip] = times
    if len(times) >= _MAX_FAILURES:
        log.warning("Login rate limit exceeded for IP %s (%d failures in last %dm)", ip, len(times), int(_FAILURE_WINDOW.total_seconds() / 60))
        return False
    return True


def record_failure(ip: str, user_id: Optional[int] = None) -> None:
    _failure_log.setdefault(ip, []).append((datetime.utcnow(), user_id))


def remaining_attempts(ip: str) -> int:
    """Return how many attempts remain for this IP in the current window."""
    now = datetime.utcnow()
    cutoff = now - _FAILURE_WINDOW
    times = [e for e in _failure_log.get(ip, []) if e[0] > cutoff]
    return max(0, _MAX_FAILURES - len(times))


def clear_failures(ip: str, user_id: int) -> None:
    """After a correct password: forget this address's misses against that account."""
    _failure_log[ip] = [e for e in _failure_log.get(ip, []) if e[1] != user_id]
    _account_failures.pop((user_id, ip), None)


def record_api_key_failure(ip: str) -> int:
    """Record a bad API-key attempt and return the current count in the window.

    Prunes stale entries in the same call so the map cannot grow forever from
    a scanner cycling through source IPs.
    """
    now = datetime.utcnow()
    cutoff = now - _FAILURE_WINDOW
    times = [t for t in _api_key_failure_log.get(ip, []) if t > cutoff]
    times.append(now)
    _api_key_failure_log[ip] = times
    return len(times)


# ── Password helpers ───────────────────────────────────────────────────────────

# Failures that lock an account against one address, and for how long. A
# correct password from an address that has not failed still gets in, so an
# attacker hammering a username locks themselves out, not its owner. Guessing
# from many addresses is bounded by the per-address limiter above.
ACCOUNT_LOCK_THRESHOLD = 10
ACCOUNT_LOCK_FOR = timedelta(minutes=15)


# Wrong passwords per (account, address), kept for ACCOUNT_LOCK_FOR. In memory,
# like the per-IP limiter: it resets on restart, which only ever helps the
# legitimate owner.
_account_failures: dict[tuple[int, str], list] = {}


def _prune_account_failures(user_id: int, ip: str):
    cutoff = datetime.utcnow() - ACCOUNT_LOCK_FOR
    key = (user_id, ip)
    times = [t for t in _account_failures.get(key, []) if t > cutoff]
    if times:
        _account_failures[key] = times
    else:
        _account_failures.pop(key, None)
    return times


def clear_account_locks(user_id: int) -> None:
    """An admin's "unlock": forget every address's failures for this account."""
    for key in [k for k in _account_failures if k[0] == user_id]:
        _account_failures.pop(key, None)


def record_password_failure(user, ip: str, db: Session, what: str = "login") -> None:
    """One wrong password for *user* from *ip*: counts toward the IP limiter
    and toward the (account, address) lock. Shared by login and the two
    endpoints that re-confirm a password, so none of them is a lock-free
    guessing oracle. The user row's locked_until is for the admin's eyes."""
    record_failure(ip, user.id if user is not None else None)
    if user is None or not user.is_active or not user.password_hash:
        return
    now = datetime.utcnow()
    times = _prune_account_failures(user.id, ip)
    times.append(now)
    _account_failures[(user.id, ip)] = times
    user.failed_login_count = len(times)
    if len(times) >= ACCOUNT_LOCK_THRESHOLD:
        user.locked_until = now + ACCOUNT_LOCK_FOR
        log.warning("Account '%s' locked for %d minutes against %s after %d failed %s attempts",
                    user.username, int(ACCOUNT_LOCK_FOR.total_seconds() // 60), ip, ACCOUNT_LOCK_THRESHOLD, what)
    db.commit()


def account_locked_for(user, ip: str) -> bool:
    """Locked for *ip* when that address alone has reached the threshold
    against this account within the lock window. Other addresses are
    unaffected, so the owner always gets in from their own device."""
    if user is None:
        return False
    return len(_prune_account_failures(user.id, ip)) >= ACCOUNT_LOCK_THRESHOLD


def hash_password(plain: str) -> str:
    return _pwd_ctx.hash(plain)


def verify_password(plain: str, hashed: str) -> bool:
    return _pwd_ctx.verify(plain, hashed)


# ── Session helpers ────────────────────────────────────────────────────────────
# A session is stored as a digest of its cookie value, never the value itself:
# a copy of the database holds no live logins. It also matters on a rollback.
# CastCharm 1.17 and earlier compare the raw value and ignore whose session it
# is, so to them every stored session would be a full-access login; digests
# match nothing there, and everyone simply signs in again.

def session_key(token: str) -> str:
    return "s1:" + hashlib.sha256(token.encode()).hexdigest()


def create_session(db: Session, user_id: int, ip: Optional[str] = None,
                   user_agent: Optional[str] = None) -> str:
    """Create a new auth session for *user_id* and return the opaque token."""
    from app.models import AuthSession
    token = secrets.token_urlsafe(32)
    expires = datetime.utcnow() + SESSION_LIFETIME
    db.add(AuthSession(token=session_key(token), user_id=user_id, expires_at=expires,
                       ip=(ip or None), user_agent=(user_agent[:256] if user_agent else None)))
    db.commit()
    return token


# How often a session's rolling expiry is actually rewritten.
#
# Extending it on literally every request meant an UPDATE plus a COMMIT on
# auth_sessions for each one — and since the web UI authenticates by session,
# that is every page load, every API call behind it, and every cover image it
# pulls. On SQLite each of those takes the single writer lock, so loading one
# feed page serialised a hundred one-row writes behind each other. It is the same
# fault as API_KEY_LAST_USED_RESOLUTION below, on the path that carries far more
# traffic.
#
# Hourly keeps rolling expiry working exactly as intended: SESSION_LIFETIME is 30
# days, so an active user's session is extended long before it could lapse, and
# the common request becomes read-only.
SESSION_TOUCH_RESOLUTION = timedelta(hours=1)


def validate_session(token: str, db: Session) -> Optional[int]:
    """Return the owning user's id if the token is valid, else None.

    Valid means: exists, not expired, and its user still exists and is active.
    A session whose user was deactivated or deleted is removed on sight, so a
    disabled account is locked out at its very next request. Extends expiry on
    use, written at most once per SESSION_TOUCH_RESOLUTION, so expires_at and
    last_used_at can lag reality by up to that long.
    """
    from app.models import AuthSession, User
    session = db.query(AuthSession).filter(AuthSession.token == session_key(token)).first()
    if not session:
        return None
    now = datetime.utcnow()
    user = db.get(User, session.user_id) if session.user_id is not None else None
    if session.expires_at < now or user is None or not user.is_active:
        db.delete(session)
        db.commit()
        log.info("Session removed (%s)", "expired" if session.expires_at < now else "account unavailable")
        return None
    # Rolling expiry: extend on use so active users stay logged in, but only when
    # the stored value has actually gone stale.
    if session.last_used_at is None or now - session.last_used_at >= SESSION_TOUCH_RESOLUTION:
        session.expires_at = now + SESSION_LIFETIME
        session.last_used_at = now
        db.commit()
    return int(user.id)


def delete_session(token: str, db: Session) -> None:
    from app.models import AuthSession
    session = db.query(AuthSession).filter(AuthSession.token == session_key(token)).first()
    if session:
        db.delete(session)
        db.commit()


def cleanup_expired_sessions(db: Session) -> None:
    from app.models import AuthSession
    db.query(AuthSession).filter(AuthSession.expires_at < datetime.utcnow()).delete()
    db.commit()


# ── API key helpers ────────────────────────────────────────────────────────────
# API keys are 256-bit random tokens, so unlike passwords there is nothing to
# guess and no need for a slow KDF. Plain SHA-256 keeps verification cheap —
# bcrypt's ~100 ms would be crippling when it runs on every single API request.
#
# Keys made since multi-user are stored with a "k2:" mark. CastCharm 1.17 and
# earlier treat any key they can match as a full-access key, whoever it
# belongs to, so after a rollback they must match only the keys that existed
# before the upgrade (all the original admin's, stored as the bare digest).

API_KEY_PREFIX = "cc_"
# "cc_" plus 8 characters — enough to tell keys apart in the settings list
_API_KEY_DISPLAY_CHARS = 11


def hash_api_key(plain: str) -> str:
    return "k2:" + hashlib.sha256(plain.encode()).hexdigest()


def generate_api_key() -> tuple[str, str, str]:
    """Return (plaintext, hash, display_prefix) for a brand-new key."""
    plain = API_KEY_PREFIX + secrets.token_urlsafe(32)
    return plain, hash_api_key(plain), plain[:_API_KEY_DISPLAY_CHARS]


def issue_api_key(db: Session, owner, name: str, created_by):
    """Create a key for *owner* and return it with its secret, shown once."""
    from app.models import ApiKey
    from app.schemas import ApiKeyCreated, ApiKeyOut
    plain, key_hash, prefix = generate_api_key()
    key = ApiKey(name=name, key_hash=key_hash, key_prefix=prefix, user_id=owner.id, created_by=created_by.id)
    db.add(key)
    db.commit()
    db.refresh(key)
    return ApiKeyCreated(**ApiKeyOut.model_validate(key).model_dump(), key=plain)


def extract_api_key(request) -> Optional[str]:
    """Pull a key from either 'Authorization: Bearer <key>' or 'X-API-Key: <key>'."""
    header = request.headers.get("Authorization", "")
    if header[:7].lower() == "bearer ":
        return header[7:].strip() or None
    return request.headers.get("X-API-Key", "").strip() or None


# last_used_at exists to answer "is this key still in use, and roughly when
# last?" — a question that does not need per-request precision. Writing it on
# every request made every authenticated call, including each cover-art fetch,
# take SQLite's single writer lock, so a burst of image requests serialised
# behind a queue of one-row UPDATEs. Coarsening it to once per window keeps the
# settings screen just as useful and makes the common path read-only.
API_KEY_LAST_USED_RESOLUTION = timedelta(minutes=5)


def validate_api_key(plain: str, db: Session, ip: Optional[str] = None,
                     user_agent: Optional[str] = None) -> Optional[tuple[int, int]]:
    """Return (key_id, user_id) if the key exists and its user is active, else None.

    The key id lets a client revoke its own key on logout; the user id is who
    the request acts as — a key can never do more than its owner. A key whose
    owner is deactivated is rejected (not deleted: re-activating the account
    brings every device back without re-enrolling).

    last_used_* are only rewritten once per API_KEY_LAST_USED_RESOLUTION, so the
    values can lag reality by up to that long.
    """
    from app.models import ApiKey, User
    digest = hash_api_key(plain)
    key = db.query(ApiKey).filter(ApiKey.key_hash.in_((digest, digest[3:]))).first()
    if not key or key.user_id is None:
        return None
    user = db.get(User, key.user_id)
    if user is None or not user.is_active:
        return None
    now = datetime.utcnow()
    if key.last_used_at is None or now - key.last_used_at >= API_KEY_LAST_USED_RESOLUTION:
        key.last_used_at = now
        key.last_used_ip = ip or None
        key.last_used_user_agent = (user_agent[:256] if user_agent else None)
        db.commit()
    return key.id, int(user.id)


def is_api_enabled(db: Session) -> bool:
    """True when external API access has been switched on in settings."""
    from app.models import GlobalSettings
    gs = db.query(GlobalSettings).first()
    return bool(gs and gs.api_enabled)


# ── Auth state helpers ─────────────────────────────────────────────────────────

def require_session(request) -> None:
    """Reject callers authenticated by an API key; browser sessions only.

    Used for settings that could be abused if a leaked key could change them
    (where the server sends notifications, for instance). auth_method is set
    by AuthMiddleware; it is absent only when auth is off entirely.
    """
    from fastapi import HTTPException
    if getattr(request.state, "auth_method", None) == "api_key":
        raise HTTPException(status_code=403, detail="This setting can only be changed from the web UI, not with an API key.")


def require_login_enabled(db: Session) -> None:
    """Refuse an action that must not be available on an open instance."""
    from fastapi import HTTPException
    if not is_auth_required(db):
        raise HTTPException(
            status_code=403,
            detail="Turn on login under Settings → Security first. Notifications make this server send "
                   "requests to an address you choose, so that choice has to be yours alone.",
        )


def is_auth_required(db: Session) -> bool:
    """True when login is switched on AND an active admin with a password exists.

    The second half keeps an instance whose flag is on with no credentials
    behind it from locking everyone out.
    """
    from app.models import GlobalSettings, User
    gs = db.query(GlobalSettings).first()
    if not (gs and gs.auth_enabled):
        return False
    return db.query(User.id).filter(
        User.role == "admin", User.is_active.is_(True), User.password_hash.isnot(None)
    ).first() is not None


# Verified against when a login names an account that does not exist, so the
# response takes the same time either way and the username list cannot be
# enumerated by timing.
_DUMMY_HASH = _pwd_ctx.hash(secrets.token_urlsafe(24))


def verify_user_password(user, plain: str) -> bool:
    """bcrypt always runs — against the user's hash, or a throwaway one."""
    if user is not None and user.password_hash:
        return verify_password(plain, user.password_hash)
    verify_password(plain, _DUMMY_HASH)
    return False
