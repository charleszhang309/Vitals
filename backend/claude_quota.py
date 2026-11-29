"""Optional Claude Code status-line bridge. Only quota counters ever reach disk."""

import json
from math import isfinite
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
from threading import Lock
import time


def snapshot_path():
    config = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(config) if config else Path.home() / ".claude") / "vitals-quota.json"


def quota_windows(raw, now):
    if not isinstance(raw, dict):
        return None
    result = {"five_hour": None, "seven_day": None}
    for key in result:
        window = raw.get(key)
        if not isinstance(window, dict):
            continue
        used, reset = window.get("used_percentage"), window.get("resets_at")
        if (type(used) not in (float, int) or not 0 <= used <= 100 or not isfinite(used)
                or type(reset) is not int or not now < reset <= 253402300799):
            continue
        result[key] = {"remaining_percent": round(100 - used), "resets_at": reset}
    return result if any(result.values()) else None


def write_status(payload, path):
    # Status-line stdin also contains session and workspace information.
    # Project only these four numeric fields before creating even a temporary file.
    raw = payload.get("rate_limits") if isinstance(payload, dict) else None
    valid = quota_windows(raw, time.time()) or {}
    windows = {key: {"used_percentage": raw[key]["used_percentage"], "resets_at": raw[key]["resets_at"]}
               for key, value in valid.items() if value}
    tmp = None
    try:
        with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            tmp = Path(stream.name)
            json.dump(windows, stream, allow_nan=False)
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
    return valid


class ClaudeQuota:
    def __init__(self, path=None):
        self.path = path or snapshot_path()
        self.lock = Lock()
        self.next_read = 0
        self.raw = None

    def read(self):
        with self.lock:
            if time.monotonic() >= self.next_read:
                try:
                    with self.path.open("rb") as stream:
                        body = stream.read(2049)
                    self.raw = json.loads(body) if len(body) <= 2048 else None
                except (OSError, ValueError, RecursionError):
                    self.raw = None
                self.next_read = time.monotonic() + (600 if quota_windows(self.raw, time.time()) else 86400)
            return quota_windows(self.raw, time.time())


if __name__ == "__main__":
    try:
        body = sys.stdin.buffer.read(1024 * 1024 + 1)
        if len(body) <= 1024 * 1024:
            quota = write_status(json.loads(body), snapshot_path())
            print(" · ".join(f"{label} {quota[key]['remaining_percent']}%" for key, label in
                             (("five_hour", "5h"), ("seven_day", "7d")) if quota.get(key)) or "Claude Code")
    except (OSError, ValueError, RecursionError):
        pass  # A missing or malformed status update must not interrupt Claude Code.
