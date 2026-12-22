"""Validate official plugin targets on save and again at dispatch."""

from collections import deque
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import re
import stat
import sys
from threading import Lock, Thread
import unicodedata
from urllib.parse import unquote, urlsplit


def _unsafe(value):
    return any(unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in value)


def playlist_uri(uri):
    if (not isinstance(uri, str) or not 1 <= len(uri) <= 500 or any(c.isspace() for c in uri)
            or re.search(r"%(?![0-9a-fA-F]{2})|%(?:25|2f|3a|3f|23|40)", uri, re.I)):
        raise ValueError("Invalid playlist link")
    decoded = unquote(uri, errors="strict")
    if _unsafe(decoded) or any(c in decoded for c in '<>"\'\\'):
        raise ValueError("Invalid playlist link")
    link = urlsplit(uri)
    web = link.scheme in {"http", "https"}
    host = link.netloc.lower()
    if web and host == "open.spotify.com":
        if re.fullmatch(r"/(?:intl-[a-z]{2}/)?playlist/[a-zA-Z0-9]{22}/?", link.path):
            return uri
    if link.scheme == "spotify" and re.fullmatch(r"spotify:playlist:[a-zA-Z0-9]{22}", uri):
        return uri
    apple_id = r"(?:pl|p)\.[a-zA-Z0-9_-]+"
    if link.scheme == "music" and re.fullmatch(r"music://playlist/" + apple_id, uri):
        return uri
    if (web or link.scheme == "music") and host == "music.apple.com":
        path = unquote(link.path, errors="strict")
        if (".." not in path.split("/") and "." not in path.split("/")
                and re.fullmatch(r"/(?:[a-z]{2}/)?playlist/(?:[^/]+/)?" + apple_id + "/?", path)):
            return uri
    raise ValueError("Invalid playlist link")


# A shell association can hang even across a plugin disable/re-enable.
_shell_slot = Lock()


def open_windows_playlist(uri, timeout=5):
    if not _shell_slot.acquire(blocking=False):
        raise RuntimeError("Playlist dispatch busy")
    errors = []

    def dispatch():
        try:
            os.startfile(uri)
        except Exception as error:
            errors.append(error)
        finally:
            _shell_slot.release()

    try:
        worker = Thread(target=dispatch, daemon=True)
        worker.start()
    except Exception:
        _shell_slot.release()
        raise
    worker.join(timeout)
    if worker.is_alive():
        raise TimeoutError("Playlist dispatch timed out")
    if errors:
        raise errors[0]


def _require_local_drive(directory):
    if not re.fullmatch(r"[A-Za-z]:\\", directory.anchor):
        raise ValueError("A local workspace drive is required")
    get_type = ctypes.windll.kernel32.GetDriveTypeW
    get_type.argtypes = [wintypes.LPCWSTR]
    get_type.restype = wintypes.UINT
    if get_type(directory.anchor) not in {2, 3, 5, 6}:
        raise ValueError("A local workspace drive is required")


def _require_local_volume(directory):
    from Foundation import NSURL, NSURLVolumeIsLocalKey

    url = NSURL.fileURLWithPath_isDirectory_(str(directory), True)
    values, _ = url.resourceValuesForKeys_error_([NSURLVolumeIsLocalKey], None)
    if not values or not values.get(NSURLVolumeIsLocalKey):
        raise ValueError("A local workspace volume is required")


def workspace_path(raw):
    if not isinstance(raw, str) or not 1 <= len(raw) <= 500 or _unsafe(raw):
        raise ValueError("Invalid workspace path")
    directory = Path(raw).expanduser()
    if not directory.is_absolute():
        raise ValueError("An absolute workspace path is required")

    # Inspect each link before traversing it. resolve() can follow a junction to a remote share.
    windows = os.name == "nt"
    current = Path(directory.anchor)
    if windows:
        _require_local_drive(current)
    remaining = deque(directory.parts[1:])
    redirects = 0
    while remaining:
        part = remaining.popleft()
        if part == "..":
            current = current.parent
            continue
        if windows and (part.endswith((" ", ".")) or ":" in part):
            raise ValueError("Invalid workspace component")
        candidate = current / part
        info = candidate.lstat()
        link = stat.S_ISLNK(info.st_mode)
        if windows and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            if info.st_reparse_tag not in {stat.IO_REPARSE_TAG_SYMLINK, stat.IO_REPARSE_TAG_MOUNT_POINT}:
                raise ValueError("Unknown workspace reparse point")
            link = True
        if link:
            redirects += 1
            if redirects > 40:
                raise ValueError("Too many workspace links")
            target = os.readlink(candidate)
            if windows and target.startswith(("\\\\?\\", "\\??\\")):
                target = target[4:]
                if not re.match(r"^[A-Za-z]:\\", target):
                    raise ValueError("Invalid workspace link")
            path = Path(target)
            if path.anchor:
                current = Path(path.anchor)
                if windows:
                    _require_local_drive(current)
            remaining.extendleft(reversed(path.parts[1:] if path.anchor else path.parts))
            continue
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("Workspace directory does not exist")
        if sys.platform == "darwin":
            _require_local_volume(candidate)
        current = candidate
    if sys.platform == "darwin":
        _require_local_volume(current)
    if not current.is_dir():
        raise ValueError("Workspace directory does not exist")
    return current
