"""Shared utility helpers used across multiple modules."""
import os
import re
from typing import Optional
from urllib.parse import urlparse

from sqlalchemy.orm import Session

from app.models import Feed

# Directories that the app must never read from or write to on behalf of a user request.
_SENSITIVE_PATH_PREFIXES = ("/etc", "/proc", "/sys", "/root", "/boot", "/dev", "/run")


# Request ceilings live in app/limits.py so that every consumer — routers,
# schemas, settings form — reads them from one place.


def validate_http_url(url: str, public_only: bool = False) -> None:
    """Raise ValueError if url is not a plain http(s) URL (and, with
    *public_only*, if its host is loopback, private or link-local).

    Prevents SSRF via file://, gopher://, ftp://, and other schemes that
    feedparser and httpx would otherwise happily follow. public_only is the
    rule for URLs a non-admin account supplies (see app.netfetch).
    """
    scheme = urlparse(url).scheme
    if scheme not in ("http", "https"):
        raise ValueError(f"URL scheme '{scheme}' is not permitted; only http and https are allowed")
    if public_only:
        from app.netfetch import assert_allowed_host
        assert_allowed_host(url, allow_private=False)


def assert_safe_path(path: str) -> str:
    """Resolve symlinks and raise ValueError for paths inside sensitive system directories.

    Returns the resolved real path so callers can use it directly.
    """
    real = os.path.realpath(path)
    for prefix in _SENSITIVE_PATH_PREFIXES:
        if real == prefix or real.startswith(prefix + os.sep):
            raise ValueError(f"Access to '{prefix}' is not permitted")
    return real


def sanitize_filename(name: str) -> str:
    """Remove characters that are unsafe in filenames."""
    name = name.strip()
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name)
    name = re.sub(r"\s+", " ", name)
    # Filesystems count bytes (255 per name), not characters: 200 characters
    # of a non-Latin title is far more. 220 bytes leaves room for the date and
    # number prefix and ".mp3.part" / ".mp3.xml", and changes no name that fit.
    return name[:200].encode("utf-8")[:220].decode("utf-8", "ignore")


def get_group_feed_ids(db: Session, feed_id: int) -> list[int]:
    """Return [feed_id] + all supplementary feed IDs for a podcast group."""
    sub_ids = [r[0] for r in db.query(Feed.id).filter(Feed.primary_feed_id == feed_id).all()]
    return [feed_id] + sub_ids


def parse_duration_seconds(duration: Optional[str]) -> int:
    """Parse itunes:duration to integer seconds.

    Handles all common forms emitted by podcast feeds:
      - plain integer:        "3600"
      - plain float:          "3600.0"
      - HH:MM:SS:            "1:00:00"
      - HH:MM:SS.fraction:   "1:00:00.5"
      - MM:SS:               "60:00"
    """
    if not duration:
        return 0
    s = duration.strip()
    # Plain number (int or float)
    if re.fullmatch(r"[\d.]+", s):
        try:
            return int(float(s))
        except ValueError:
            return 0
    # Colon-separated (strip any trailing decimal on the seconds component)
    parts = s.split(":")
    try:
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(float(parts[2]))
        if len(parts) == 2:
            return int(parts[0]) * 60 + int(float(parts[1]))
    except (ValueError, IndexError):
        pass
    return 0
