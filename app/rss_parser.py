"""RSS feed parsing using feedparser."""
import email.utils
import hashlib
import json
import logging
import re
import unicodedata
import urllib.request
from urllib.parse import urlsplit
from datetime import datetime, timedelta
from typing import Any, Optional

log = logging.getLogger(__name__)

import feedparser

from app.models import Episode, Feed
from sqlalchemy.orm import Session


def _normalize_title(title: Optional[str]) -> str:
    """Case/punctuation-insensitive normalisation for fuzzy title matching.

    Used by the sync-time dedup so that when a feed's URL points at a different
    source, slight formatting differences between the two feeds (colon vs dash,
    smart quotes, extra whitespace) don't produce phantom "pending" duplicates
    of episodes we already have downloaded.
    """
    if not title:
        return ""
    title = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    title = re.sub(r"[^a-z0-9 ]", " ", title.lower())
    return re.sub(r"\s+", " ", title).strip()


def _parse_date(val) -> Optional[datetime]:
    if val is None:
        return None
    # feedparser returns time_struct tuples
    if hasattr(val, "tm_year"):
        try:
            return datetime(*val[:6])
        except Exception:
            return None
    if isinstance(val, str):
        try:
            return datetime(*email.utils.parsedate(val)[:6])
        except Exception:
            return None
    return None


def _first(*values):
    for v in values:
        if v:
            return v
    return None


def _feed_image_url(feed) -> Optional[str]:
    """Extract image URL from a parsed feedparser feed object.

    Handles all common cases:
    - Standard RSS <image><url> (feedparser may normalise to href or keep as url)
    - Atom <logo> / feed.image.href
    - iTunes <itunes:image href="..."/> (dict with href key, or bare string)
    """
    img = getattr(feed, "image", None)
    if img:
        url = getattr(img, "href", None)
        if not url and hasattr(img, "get"):
            url = img.get("href") or img.get("url")
        if not url:
            url = getattr(img, "url", None)
        if url:
            return url

    itunes_img = getattr(feed, "itunes_image", None)
    if itunes_img:
        if isinstance(itunes_img, str):
            return itunes_img
        url = getattr(itunes_img, "href", None)
        if not url and hasattr(itunes_img, "get"):
            url = itunes_img.get("href")
        if url:
            return url

    return None


def resolve_feed_url(url: str) -> str:
    """If *url* is an Apple Podcasts / iTunes page URL, resolve it to the actual
    RSS feed URL via the iTunes lookup API.  Returns *url* unchanged for any
    other URL, or if resolution fails for any reason.
    """
    if not re.search(r"(podcasts\.apple\.com|itunes\.apple\.com)", url, re.I):
        return url

    m = re.search(r"/id(\d+)", url)
    if not m:
        return url

    podcast_id = m.group(1)
    lookup = f"https://itunes.apple.com/lookup?id={podcast_id}&entity=podcast"
    try:
        req = urllib.request.Request(lookup, headers={"User-Agent": "CastCharm/1.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read())
        results = data.get("results", [])
        feed_url = results[0].get("feedUrl") if results else None
        if feed_url:
            return feed_url
    except Exception:
        pass

    return url


def _parse_remote(url: str, allow_private: bool = False):
    """feedparser over a body fetched by app.netfetch, so every redirect hop
    is host-checked and the response is size-capped. Returns (parsed, whether
    it came from a private address)."""
    from app.netfetch import fetch_bytes
    body, headers, private = fetch_bytes(url, allow_private=allow_private, timeout=30, user_agent="CastCharm/1.0")
    return feedparser.parse(body, response_headers={"content-type": headers.get("content-type", "")}), private


def fetch_feed_metadata(url: str, allow_private: bool = False) -> dict[str, Any]:
    """Fetch and parse a feed URL, returning top-level metadata only.
    *allow_private*: the caller is an admin (a LAN-hosted feed is theirs to follow)."""
    from app.utils import validate_http_url
    validate_http_url(url, public_only=not allow_private)
    parsed, _ = _parse_remote(url, allow_private)
    if parsed.get("bozo") and not parsed.get("entries"):
        exc = parsed.get("bozo_exception")
        raise ValueError(f"Failed to parse feed: {exc}")

    feed = parsed.feed
    image_url = _feed_image_url(feed)

    category = None
    tags = getattr(feed, "tags", []) or []
    if tags:
        category = tags[0].get("term") or tags[0].get("label")
    if not category:
        cats = getattr(feed, "itunes_category", None)
        if cats:
            if isinstance(cats, list):
                category = cats[0].get("text") if cats else None
            elif isinstance(cats, dict):
                category = cats.get("text")

    return {
        "title": getattr(feed, "title", None),
        "description": _first(
            getattr(feed, "subtitle", None),
            getattr(feed, "description", None),
            getattr(feed, "summary", None),
        ),
        "image_url": image_url,
        "website_url": getattr(feed, "link", None),
        "author": _first(
            getattr(feed, "author", None),
            getattr(feed, "itunes_author", None),
            getattr(feed, "publisher", None),
        ),
        "language": getattr(feed, "language", None),
        "category": category,
    }


def _entry_image(entry) -> Optional[str]:
    """Extract image URL from a feed entry (itunes:image or media:thumbnail)."""
    img = getattr(entry, "itunes_image", None)
    if img:
        if hasattr(img, "href"):
            return img.href
        if isinstance(img, dict):
            return img.get("href")
    media = getattr(entry, "media_thumbnail", None)
    if media and isinstance(media, list) and media:
        return media[0].get("url")
    for link in getattr(entry, "links", []):
        if link.get("rel") == "enclosure" and link.get("type", "").startswith("image/"):
            return link.get("href")
    return None


def _link_without_query(url: Optional[str]) -> Optional[str]:
    return urlsplit(url)._replace(query="", fragment="").geturl() if url else None


def _same_audio(url_a: Optional[str], len_a: Optional[int],
                url_b: Optional[str], len_b: Optional[int]) -> bool:
    """Whether two enclosures are the same audio file. The URL alone can't
    say: private feeds re-sign their links on every fetch, putting a fresh
    token in the query string or somewhere in the path. So it's the same file
    if the link minus its ?query matches, or both declare the same size."""
    base = _link_without_query(url_a)
    return (base is not None and base == _link_without_query(url_b)) or (bool(len_a) and len_a == len_b)


_EDIT_MARK = "--edit-"


def _drop_false_edits(feed: Feed, db: Session) -> int:
    """Remove "[edited]" copies that are really the same file as an earlier
    version of the episode (made before _same_audio existed, by feeds whose
    links rotate). Only copies never downloaded go; a file on disk stays."""
    versions: dict[str, list[Episode]] = {}
    for ep in (db.query(Episode).filter(Episode.feed_id == feed.id, Episode.guid.isnot(None))
               .order_by(Episode.id).all()):
        versions.setdefault(ep.guid.split(_EDIT_MARK, 1)[0], []).append(ep)
    doomed = []
    for eps in versions.values():
        for i, ep in enumerate(eps):
            if (_EDIT_MARK in ep.guid and not ep.file_path
                    and ep.status in ("pending", "skipped", "failed", "queued")
                    and any(_same_audio(ep.enclosure_url, ep.enclosure_length,
                                        e.enclosure_url, e.enclosure_length) for e in eps[:i])):
                doomed.append(ep.id)
    if doomed:
        db.query(Episode).filter(Episode.id.in_(doomed)).delete(synchronize_session=False)
        db.flush()
        log.info("Removed %d duplicate '[edited]' cop%s from '%s': the feed only changed their download links",
                 len(doomed), "y" if len(doomed) == 1 else "ies", feed.title or feed.url)
    return len(doomed)


def _entry_enclosure(entry) -> tuple[Optional[str], Optional[str], Optional[int]]:
    """Return (url, mime_type, length) for the audio enclosure."""
    for enc in getattr(entry, "enclosures", []):
        mime = enc.get("type", "")
        if mime.startswith("audio/") or mime.startswith("video/"):
            try:
                length = int(enc.get("length") or 0) or None
            except (ValueError, TypeError):
                length = None
            return enc.get("href") or enc.get("url"), mime, length
    # Fallback: any link tagged as enclosure
    for link in getattr(entry, "links", []):
        if link.get("rel") == "enclosure":
            mime = link.get("type", "")
            try:
                length = int(link.get("length") or 0) or None
            except (ValueError, TypeError):
                length = None
            return link.get("href"), mime, length
    return None, None, None


def _parse_episode_number(entry) -> Optional[int]:
    val = getattr(entry, "itunes_episode", None)
    if val is None:
        return None
    try:
        return int(val)
    except (ValueError, TypeError):
        return None


def _parse_season_number(entry) -> Optional[int]:
    val = getattr(entry, "itunes_season", None)
    if val is None:
        return None
    try:
        return int(val)
    except (ValueError, TypeError):
        return None


def preview_xml_collisions(feed: "Feed", db: "Session", xml_path: str) -> dict:
    """Parse an XML file and return episodes that collide with existing ones.

    A collision is an incoming entry that cannot be cleanly deduplicated:
      - guid_url_mismatch : same GUID already in DB, but enclosure URL differs
      - title_date_mismatch : title matches an existing episode (case-insensitive)
                              but the date differs (or is missing on one side)

    Exact matches (same GUID + same URL, or same URL alone) are counted as
    already_exists and are not shown to the user.

    Returns {"collisions": [...], "clean_new": int, "already_exists": int}.
    """
    parsed = feedparser.parse(xml_path)
    if parsed.get("bozo") and not parsed.get("entries"):
        exc = parsed.get("bozo_exception")
        raise ValueError(f"Failed to parse feed XML: {exc}")

    existing_episodes = db.query(Episode).filter(Episode.feed_id == feed.id).all()
    existing_by_guid: dict[str, Episode] = {ep.guid: ep for ep in existing_episodes if ep.guid}
    existing_by_url: dict[str, Episode] = {ep.enclosure_url: ep for ep in existing_episodes if ep.enclosure_url}
    existing_by_title: dict[str, Episode] = {}
    for ep in existing_episodes:
        if ep.title:
            existing_by_title.setdefault(ep.title.strip().lower(), ep)

    collisions: list[dict] = []
    clean_new = 0
    already_exists = 0

    for entry in parsed.entries:
        guid = getattr(entry, "id", None) or getattr(entry, "guid", None)
        enc_url, _, _ = _entry_enclosure(entry)
        title = getattr(entry, "title", None)
        pub = _parse_date(getattr(entry, "published_parsed", None))

        if not guid:
            guid = enc_url or title
        if not guid:
            continue

        # Exact GUID match
        if guid in existing_by_guid:
            existing = existing_by_guid[guid]
            if not enc_url or not existing.enclosure_url or enc_url == existing.enclosure_url:
                already_exists += 1
                continue
            # Same GUID, different URL — but if title and date both match the episode is
            # functionally identical (just a CDN/redirect change).  Auto-omit silently.
            ex_date = existing.published_at.date() if existing.published_at else None
            inc_date = pub.date() if pub else None
            title_eq = (existing.title or "").strip().lower() == (title or "").strip().lower()
            if title_eq and ex_date == inc_date:
                already_exists += 1
                continue
            # Same GUID, different URL, metadata differs → collision worth surfacing
            collisions.append(_make_collision_entry(guid, "guid_url_mismatch", existing, title, pub, enc_url, entry))
            continue

        # Exact URL match with a different GUID → already deduplicated
        if enc_url and enc_url in existing_by_url:
            already_exists += 1
            continue

        # Title-only match with date mismatch → potential same episode
        if title:
            title_key = title.strip().lower()
            existing = existing_by_title.get(title_key)
            if existing is not None:
                # If URL also matches, it's a plain duplicate (already handled above)
                if enc_url and existing.enclosure_url and enc_url == existing.enclosure_url:
                    already_exists += 1
                    continue
                incoming_date = pub.date() if pub else None
                existing_date = existing.published_at.date() if existing.published_at else None
                if incoming_date == existing_date:
                    # Same title, same date → treat as already_exists
                    already_exists += 1
                    continue
                collisions.append(_make_collision_entry(guid, "title_date_mismatch", existing, title, pub, enc_url, entry))
                continue

        clean_new += 1

    return {"collisions": collisions, "clean_new": clean_new, "already_exists": already_exists}


def _make_collision_entry(
    incoming_guid: str,
    reason: str,
    existing_ep: "Episode",
    title: Optional[str],
    pub: Optional[datetime],
    enc_url: Optional[str],
    entry,
) -> dict:
    incoming_desc = _first(
        getattr(entry, "summary", None),
        getattr(entry, "content", [{}])[0].get("value") if getattr(entry, "content", None) else None,
    )
    return {
        "key": incoming_guid,
        "reason": reason,
        "incoming": {
            "guid": incoming_guid,
            "title": title,
            "published_at": pub.isoformat() if pub else None,
            "enclosure_url": enc_url,
            "duration": getattr(entry, "itunes_duration", None),
            "description": incoming_desc,
        },
        "existing": {
            "id": existing_ep.id,
            "guid": existing_ep.guid,
            "title": existing_ep.title,
            "published_at": existing_ep.published_at.isoformat() if existing_ep.published_at else None,
            "enclosure_url": existing_ep.enclosure_url,
            "duration": existing_ep.duration,
            "status": existing_ep.status,
            "description": existing_ep.description,
        },
    }


def sync_feed_episodes(
    feed: Feed,
    db: Session,
    parse_url: Optional[str] = None,
    xml_import: bool = False,
    resolutions: Optional[dict] = None,
    lookback_limit: Optional[int] = None,
) -> tuple[list[int], int]:
    """Fetch feed, upsert episodes into DB.

    parse_url: if given, parse this URL/path instead of feed.url (e.g. a local
    complete-feed.xml). Feed metadata fields are not updated when parse_url is used.
    lookback_limit: when set (and > 0), only the first N entries from the RSS feed
    are inspected.  This prevents crawling deep backlogs on routine syncs.  Has no
    effect during initial syncs or XML imports (callers should not pass it then).
    Returns IDs of newly added episodes whose status is 'pending'.
    """
    source = parse_url or feed.url
    if not parse_url:
        # source is a live network URL supplied by a user — enforce http(s),
        # public hosts only unless the podcast belongs to an admin, and fetch
        # it through the guarded client
        from app.netfetch import owner_may_use_private
        from app.utils import validate_http_url
        allow_private = owner_may_use_private(feed, db)
        validate_http_url(source, public_only=not allow_private)
        parsed, feed.on_private_network = _parse_remote(source, allow_private)
    else:
        parsed = feedparser.parse(source)
    if parsed.get("bozo") and not parsed.get("entries"):
        exc = parsed.get("bozo_exception")
        raise ValueError(f"Failed to parse feed: {exc}")

    raw = parsed.feed

    # Update feed metadata from live RSS only — skip when reading a local archive
    # file so we never overwrite current data with potentially stale cached values.
    if not parse_url:
        image_url = _feed_image_url(raw)
        feed.title = feed.title or getattr(raw, "title", None)
        feed.description = feed.description or _first(
            getattr(raw, "subtitle", None),
            getattr(raw, "description", None),
        )
        feed.image_url = feed.image_url or image_url
        feed.website_url = feed.website_url or getattr(raw, "link", None)
        feed.author = feed.author or _first(
            getattr(raw, "author", None),
            getattr(raw, "itunes_author", None),
        )
        feed.language = feed.language or getattr(raw, "language", None)
        # A serial (itunes:type=serial) is meant to be heard in order.  Only
        # ever fill an unset preference; the user's own choice stays put.
        if feed.play_order is None and str(getattr(raw, "itunes_type", "") or "").strip().lower() == "serial":
            feed.play_order = "oldest"
    else:
        # Still populate completely empty feeds (e.g. first-time restore with no live sync yet)
        raw_image = _feed_image_url(raw)
        if not feed.title:
            feed.title = getattr(raw, "title", None)
        if not feed.description:
            feed.description = _first(getattr(raw, "subtitle", None), getattr(raw, "description", None))
        if not feed.image_url:
            feed.image_url = raw_image
        if not feed.author:
            feed.author = _first(getattr(raw, "author", None), getattr(raw, "itunes_author", None))
        if not feed.language:
            feed.language = getattr(raw, "language", None)

    if not xml_import:
        _drop_false_edits(feed, db)

    # Maps guid → current enclosure_url for every episode already in this feed.
    # Storing the URL alongside the guid lets us detect when a podcast re-publishes
    # an episode with the same GUID but a different audio file (an "edit"), without
    # any additional DB queries.
    existing_guid_url: dict[str, Optional[str]] = {
        row[0]: row[1]
        for row in db.query(Episode.guid, Episode.enclosure_url)
                      .filter(Episode.feed_id == feed.id).all()
    }

    # Determine sibling feed IDs within the same podcast group for cross-feed dedup
    group_primary_id = feed.primary_feed_id or feed.id
    sibling_ids = [
        row[0]
        for row in db.query(Feed.id).filter(
            Feed.id != feed.id,
            (Feed.id == group_primary_id) | (Feed.primary_feed_id == group_primary_id),
        ).all()
    ]

    # Build enclosure URL map and title+date map from sibling feeds in the same group.
    # Title keys go through _normalize_title so fuzzy variations ("Ep 1: Foo" vs
    # "Ep. 1 - Foo") match.  Date keys are looked up with ±1 day tolerance further
    # down to absorb timezone-parse slop between sources.
    existing_url_map: dict[str, Episode] = {}
    existing_title_date_map: dict[tuple, Episode] = {}
    if sibling_ids:
        for ep in db.query(Episode).filter(
            Episode.feed_id.in_(sibling_ids),
        ).all():
            if ep.enclosure_url:
                existing_url_map[ep.enclosure_url] = ep
            norm = _normalize_title(ep.title)
            if norm and ep.published_at:
                key = (norm, ep.published_at.date())
                existing_title_date_map.setdefault(key, ep)

    # Build same-feed maps for dedup and xml_import collision resolution.
    same_feed_url_map: dict[str, "Episode"] = {}
    same_feed_title_date_map: dict[tuple, "Episode"] = {}
    same_feed_guid_map: dict[str, "Episode"] = {}   # for xml_import in-place updates
    same_feed_title_map: dict[str, "Episode"] = {}  # title-only, for [dupe] tagging
    versions_by_guid: dict[str, list["Episode"]] = {}  # original guid -> it and its edits, oldest first
    for ep in db.query(Episode).filter(Episode.feed_id == feed.id).order_by(Episode.id).all():
        if ep.guid:
            versions_by_guid.setdefault(ep.guid.split(_EDIT_MARK, 1)[0], []).append(ep)
        if ep.enclosure_url:
            same_feed_url_map[ep.enclosure_url] = ep
        norm = _normalize_title(ep.title)
        if norm and ep.published_at:
            key = (norm, ep.published_at.date())
            same_feed_title_date_map.setdefault(key, ep)
        if ep.guid:
            same_feed_guid_map[ep.guid] = ep
        if norm:
            same_feed_title_map.setdefault(norm, ep)

    def _lookup_by_title_date(
        tmap: dict[tuple, "Episode"],
        t: Optional[str],
        p: Optional[datetime],
    ) -> Optional["Episode"]:
        """Fuzzy title+date lookup: normalised title must match; date within ±1 day.

        The ±1 day window lets us dedup when two sources of the same feed disagree
        on publish date by a few hours across a midnight boundary.
        """
        norm = _normalize_title(t)
        if not norm or p is None:
            return None
        d = p.date()
        for delta in (0, -1, 1):
            match = tmap.get((norm, d + timedelta(days=delta)))
            if match is not None:
                return match
        return None

    new_pending_episodes: list[Episode] = []
    skipped_count = 0

    entries = parsed.entries
    if lookback_limit and lookback_limit > 0:
        entries = entries[:lookback_limit]

    for entry in entries:
        guid = getattr(entry, "id", None) or getattr(entry, "guid", None)
        enc_url, enc_type, enc_len = _entry_enclosure(entry)
        pub = _parse_date(getattr(entry, "published_parsed", None))
        title = getattr(entry, "title", None)
        if not guid:
            guid = enc_url or title
        if not guid:
            continue

        original_guid = guid  # preserved for resolution lookups

        # For xml imports: honour "keep_existing" early before any GUID logic runs.
        if xml_import and resolutions and resolutions.get(original_guid) == "keep_existing":
            skipped_count += 1
            continue

        is_edit = False
        if guid in existing_guid_url:
            existing_url = existing_guid_url[guid]
            if enc_url and existing_url and enc_url != existing_url:
                if xml_import:
                    # Resolution controls what happens — default to keep_existing.
                    res = (resolutions or {}).get(original_guid, "keep_existing")
                    if res == "use_imported":
                        # Update the existing episode record in-place with the new URL.
                        existing_ep = same_feed_guid_map.get(original_guid)
                        if existing_ep:
                            existing_ep.enclosure_url = enc_url
                            existing_ep.enclosure_type = enc_type
                            existing_ep.enclosure_length = enc_len
                            if title:
                                existing_ep.title = title
                            if pub:
                                existing_ep.published_at = pub
                            existing_guid_url[original_guid] = enc_url
                        skipped_count += 1
                        continue
                    elif res == "keep_both":
                        url_hash = hashlib.sha256(enc_url.encode()).hexdigest()[:8]
                        guid = f"{original_guid}--dupe-{url_hash}"
                        if guid in existing_guid_url:
                            skipped_count += 1
                            continue
                        # Always tag the imported (incoming) episode as the dupe.
                        title = f"{title} [import-dupe]" if title else "[import-dupe]"
                    else:
                        # keep_existing (default)
                        skipped_count += 1
                        continue
                else:
                    same = next((v for v in versions_by_guid.get(guid, [])
                                 if _same_audio(v.enclosure_url, v.enclosure_length, enc_url, enc_len)), None)
                    if same is not None:
                        # Only the link changed (a re-signed private link): keep
                        # the stored one fresh so a later download isn't refused.
                        same.enclosure_url = enc_url
                        same.enclosure_type = enc_type or same.enclosure_type
                        same.enclosure_length = enc_len or same.enclosure_length
                        skipped_count += 1
                        continue
                    # A different audio file under the same GUID: the podcast
                    # re-uploaded an edited version. Its synthetic GUID comes from
                    # the link minus any token, so it stays the same across fetches.
                    url_hash = hashlib.sha256(_link_without_query(enc_url).encode()).hexdigest()[:8]
                    synthetic_guid = f"{guid}{_EDIT_MARK}{url_hash}"
                    if synthetic_guid in existing_guid_url:
                        skipped_count += 1
                        continue  # already imported this edited version
                    guid = synthetic_guid
                    is_edit = True
            else:
                skipped_count += 1
                continue

        if is_edit:
            title = f"{title} [edited]" if title else "[edited]"

        # For xml imports: "keep_both" on a title_date_mismatch collision — tag the
        # newer episode with [dupe].  guid == original_guid here (no GUID collision),
        # and the incoming GUID is in resolutions with "keep_both".
        if (xml_import and resolutions and not is_edit
                and guid == original_guid
                and (resolutions or {}).get(original_guid) == "keep_both"):
            # Always tag the imported (incoming) episode as the dupe.
            title = f"{title} [import-dupe]" if title else "[import-dupe]"

        if is_edit:
            # Edited episodes bypass same-feed and cross-feed dedup — they are a
            # genuinely new audio file even though the metadata looks identical.
            status = "pending"
            file_path = file_size = download_date = None
        else:
            # Same-feed dedup: if an imported episode with a synthetic guid matches
            # this RSS entry by enclosure URL or title+date, promote it to the real
            # guid instead of creating a duplicate.
            same_match = same_feed_url_map.get(enc_url) if enc_url else None
            if same_match is None:
                same_match = _lookup_by_title_date(same_feed_title_date_map, title, pub)
            if same_match is not None and same_match.guid != guid:
                old_guid = same_match.guid
                same_match.guid = guid
                existing_guid_url[guid] = same_match.enclosure_url
                existing_guid_url.pop(old_guid, None)
                if not same_match.enclosure_url and enc_url:
                    same_match.enclosure_url = enc_url
                    same_feed_url_map[enc_url] = same_match
                skipped_count += 1
                continue

            # Cross-feed dedup: URL match takes priority, then title+date match
            duplicate = existing_url_map.get(enc_url) if enc_url else None
            if duplicate is None:
                duplicate = _lookup_by_title_date(existing_title_date_map, title, pub)

            if duplicate is not None:
                if duplicate.status == "downloaded" and duplicate.file_path:
                    status = "downloaded"
                    file_path = duplicate.file_path
                    file_size = duplicate.file_size
                    download_date = duplicate.download_date
                else:
                    status = "skipped"
                    file_path = file_size = download_date = None
            else:
                status = "pending"
                file_path = file_size = download_date = None

        episode = Episode(
            feed_id=feed.id,
            guid=guid,
            title=title,
            enclosure_url=enc_url,
            enclosure_type=enc_type,
            enclosure_length=enc_len,
            published_at=pub,
            description=_first(
                getattr(entry, "summary", None),
                getattr(entry, "content", [{}])[0].get("value") if getattr(entry, "content", None) else None,
            ),
            duration=getattr(entry, "itunes_duration", None),
            episode_number=_parse_episode_number(entry),
            season_number=_parse_season_number(entry),
            episode_image_url=_entry_image(entry),
            author=_first(
                getattr(entry, "author", None),
                getattr(entry, "itunes_author", None),
            ),
            link=getattr(entry, "link", None),
            status=status,
            file_path=file_path,
            file_size=file_size,
            download_date=download_date,
        )
        db.add(episode)
        existing_guid_url[guid] = enc_url
        if status == "pending":
            new_pending_episodes.append(episode)

    db.flush()

    # Pull the feed's artwork down while we are here. Every refresh path — the
    # scheduler, a manual sync, an XML import, the startup scan — funnels through
    # this function, so hooking it here is what makes "the server holds the art,
    # not the browser" true everywhere rather than only where someone remembered.
    # Best-effort: artwork must never be the reason a sync reports failure.
    try:
        from app.downloader import get_podcast_folder, ensure_feed_cover
        from app.routers.feeds import invalidate_cover_cache
        folder = get_podcast_folder(feed, db)
        if ensure_feed_cover(feed, folder, db):
            invalidate_cover_cache(folder)
    except Exception as exc:
        log.warning("Could not refresh cover art for feed %d: %s", feed.id, exc)

    new_ids = [ep.id for ep in new_pending_episodes]
    if new_ids:
        log.info(
            "Feed sync: %d new episode(s) found for '%s' (id=%d)",
            len(new_ids), feed.title or feed.url, feed.id,
        )
    return new_ids, skipped_count
