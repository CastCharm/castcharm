"""Where a user's files live, and the checks that keep everyone inside.

Layout:
    <download root>/                     the root admin's library (unchanged
                                         from a single-user install)
    <download root>/users/<username>/    everyone else's
Inside each, the podcast/year layout is the same as it always was.
"""
import os
import shutil

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models import Feed, GlobalSettings, User

USERS_DIRNAME = "users"


def library_root(gs: GlobalSettings | None) -> str:
    return (gs.download_path if gs else None) or "/downloads"


def user_root(user: User, gs: GlobalSettings | None) -> str:
    root = library_root(gs)
    return os.path.join(root, user.storage_root) if user.storage_root else root


def users_dir(gs: GlobalSettings | None) -> str:
    return os.path.join(library_root(gs), USERS_DIRNAME)


def in_other_account(path: str, user: User, gs: GlobalSettings | None) -> bool:
    """Inside users/ but not *user*'s own folder there. The root admin's
    library is the download root itself, so for them all of users/ is other
    people's."""
    return is_within(path, users_dir(gs)) and not (user.storage_root and is_within(path, user_root(user, gs)))


def is_within(path: str, root: str) -> bool:
    """True when *path* resolves inside *root* (symlinks followed on both)."""
    try:
        real, base = os.path.realpath(path), os.path.realpath(root)
    except (OSError, ValueError):
        return False
    return real == base or real.startswith(base.rstrip(os.sep) + os.sep)


def instance_settings(db: Session) -> GlobalSettings:
    """The instance-wide settings row, read once per session (= per request)."""
    gs = getattr(db, "_cc_settings", None)
    if gs is None:
        gs = db.query(GlobalSettings).first() or GlobalSettings()
        db._cc_settings = gs
    return gs


def feed_owner(feed: Feed, db: Session) -> User:
    from app.users import effective_settings
    return effective_settings(feed, db).owner


def owner_root_for(feed: Feed, db: Session) -> str:
    """The directory a feed's podcast folder sits in, and everything the feed
    may touch must stay under: the owner's root, or an admin's per-feed
    download_path override. The override is re-checked on every use, not only
    when it was stored: moving the library root later must not turn an old
    override into a door to somebody else's folder."""
    from app.users import effective_settings
    eff = effective_settings(feed, db)
    if feed.download_path and _override_problem(os.path.realpath(feed.download_path), eff.owner, db) is None:
        return feed.download_path
    return eff.download_path



def safe_folder_name(raw: str | None) -> str:
    """One path component for a podcast folder, or '' when *raw* cannot be one.

    The name is exactly what sanitize_filename has always produced (so an
    existing library's folders keep their names, dots included); only names
    that are nothing but dots and spaces — '.', '..', '...' — are refused,
    because joining '..' onto a sandbox root walks out of it."""
    from app.utils import sanitize_filename
    name = sanitize_filename(raw or "")
    if not name.strip(". "):
        return ""
    if os.path.basename(os.path.normpath(name)) != name:
        return ""
    return name


def podcast_folder_name(primary: Feed, owner: User) -> str:
    """The folder a podcast's files go in. The root admin's library shares the
    download root with users/, so an admin podcast called "users" moves aside."""
    name = safe_folder_name(primary.podcast_group or primary.title) or "Unknown Podcast"
    if owner.storage_root == "" and name.lower() == USERS_DIRNAME:
        name = f"{name} (podcast)"
    return name


def validate_podcast_title(title: str) -> str:
    """422 unless *title* can name a folder. Used wherever a user names a
    podcast or its folder (title, title_override, podcast_group)."""
    if not safe_folder_name(title):
        raise HTTPException(status_code=422, detail="That name can't be used as a folder name")
    return title


def podcast_folder(feed: Feed, db: Session) -> str:
    """Where a podcast's files go. The folder may already exist, made by its
    owner through a network share or a sync tool; if it is a symlink out of
    their own area, the server's writes and deletes must not follow it there."""
    from app.sharing import primary_of
    primary = primary_of(db, feed)
    folder = os.path.join(owner_root_for(feed, db), podcast_folder_name(primary, feed_owner(feed, db)))
    if not file_belongs_to(folder, feed, db):
        raise PermissionError(f"Refusing {folder}: it leads outside its owner's folder")
    return folder


def file_belongs_to(path: str, feed: Feed, db: Session) -> bool:
    """True when *path* resolves inside the feed owner's own territory: their
    sandbox (or an admin feed's download_path override), and never another
    account's folder under users/. The one test every destructive file
    operation runs before touching a path a database row points at."""
    if not path or not is_within(path, owner_root_for(feed, db)):
        return False
    return not in_other_account(path, feed_owner(feed, db), instance_settings(db))


def open_for_writing(path: str, mode: str = "w", **kw):
    """open() for a file the server writes, refusing to follow a symlink at
    *path* itself. People may be able to put links in their own folder (a
    network share, a sync tool), and the server writes with its own rights,
    not theirs. Folders are checked by assert_within_owner_root."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o666)
    return os.fdopen(fd, mode, **kw)


def assert_within_owner_root(path: str, feed: Feed, db: Session) -> str:
    """403 unless *path* is the feed owner's to touch (see file_belongs_to).
    Returns the real path."""
    if not file_belongs_to(path, feed, db):
        raise HTTPException(status_code=403, detail="File is outside the managed download directory")
    return os.path.realpath(path)


def _override_problem(real: str, owner: User, db: Session) -> str | None:
    """Why *real* can't be *owner*'s per-feed download folder, or None. Only
    admins get one (it is an absolute server path); never the library root or
    above it, never inside another account's folder, and for an admin whose
    own library is under users/, never the primary admin's library either: on
    disk, admins are peers."""
    if owner.role != "admin":
        return "Only an admin can set a custom download folder"
    gs = instance_settings(db)
    root = os.path.realpath(library_root(gs))
    if is_within(root, real):
        return "The download folder can't be the library root or a folder above it"
    if owner.storage_root:
        foreign = is_within(real, root) and not is_within(real, user_root(owner, gs))
    else:
        foreign = is_within(real, users_dir(gs))
    return "That folder belongs to another account" if foreign else None


def validate_download_path_override(path: str, user: User, db: Session) -> str:
    """422 unless *path* may be *user*'s per-feed download folder. Returns
    the normalised path."""
    from app.utils import assert_safe_path
    if not os.path.isabs(path):
        raise HTTPException(status_code=422, detail="The download folder must be an absolute path")
    try:
        real = assert_safe_path(os.path.normpath(path))
    except ValueError:
        raise HTTPException(status_code=422, detail="That folder is not permitted")
    problem = _override_problem(real, user, db)
    if problem:
        raise HTTPException(status_code=422, detail=problem)
    return os.path.normpath(path)


def remove_podcast_folder(folder: str, feed: Feed, db: Session) -> bool:
    """rmtree a podcast folder only when it is strictly inside the owner's
    root (never the root itself, never '..' away from it). Returns whether
    anything was removed."""
    if not folder or not file_belongs_to(folder, feed, db):
        return False
    if os.path.realpath(folder) == os.path.realpath(owner_root_for(feed, db)):
        return False
    if not os.path.isdir(folder):
        return False
    shutil.rmtree(folder)
    return True


def assert_import_source(path: str, user: User, db: Session, *, browse: bool = False) -> str:
    """A directory or file a user may import FROM (or, with *browse*, list).
    Non-admins: only inside their own folder. Admins: anywhere on the server
    except other accounts' folders (for a secondary admin the primary admin's
    library is one of those). A folder above the library may be listed, on the
    way down to somewhere else, but not imported: its walk would reach into
    every account. Returns the real path."""
    from app.utils import assert_safe_path
    refused = HTTPException(status_code=403, detail="Access to this directory is not permitted")
    try:
        real = assert_safe_path(path)
    except ValueError:
        raise refused
    gs = instance_settings(db)
    mine, root = os.path.realpath(user_root(user, gs)), os.path.realpath(library_root(gs))
    if is_within(real, mine) and not in_other_account(real, user, gs):
        return real
    if user.role != "admin" or is_within(real, root) or (is_within(root, real) and not browse):
        raise refused
    return real


def retire_user_folder(user: User, db: Session) -> str | None:
    """A deleted account whose files are kept: move its folder aside so the
    next account with the same name does not inherit them. The new name has
    spaces and parentheses, which no username can, so it is never adopted.
    Returns the new path, or None when there was nothing to move."""
    gs = instance_settings(db)
    if not user.storage_root:
        return None
    src = os.path.realpath(user_root(user, gs))
    if not is_within(src, users_dir(gs)) or not os.path.isdir(src):
        return None
    from datetime import datetime
    stamp = datetime.utcnow().strftime("%Y-%m-%d %H%M%S")
    dst = os.path.join(users_dir(gs), f"{user.username} (deleted {stamp})")
    os.rename(src, dst)
    return dst


def purge_user_library_files(user: User, db: Session) -> tuple[int, int]:
    """Remove a non-root account's sandbox from disk. Refuses anything that is
    not the account's own folder under users/; returns (files, bytes) removed."""
    gs = instance_settings(db)
    if not user.storage_root:
        raise RuntimeError("Refusing to remove the library root")
    target = os.path.realpath(user_root(user, gs))
    if not is_within(target, users_dir(gs)) or target == os.path.realpath(users_dir(gs)):
        raise RuntimeError(f"Refusing to remove {target}: not this account's sandbox")
    files = size = 0
    if os.path.isdir(target):
        for root, _dirs, names in os.walk(target):
            for n in names:
                try:
                    size += os.path.getsize(os.path.join(root, n))
                except OSError:
                    pass
                files += 1
        shutil.rmtree(target)
    return files, size
