"""Local-only Deck keyboard consent and a redacted, bounded dispatch audit."""
import ctypes
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys

DISABLED = "这台 Mac 未开启 Deck 键盘控制，请在这台 Mac 的 Vitals 中开启"
NOT_GRANTED = "Mac 尚未允许 Vitals 发送按键，请在这台 Mac 的 Vitals 中授予键盘控制权限后重试"
LOG_LIMIT = 1024 * 1024


def enabled():
    path = Path.home() / "Library/Preferences/org.vitals.desktop/keyboard-control.json"
    try:
        return path.read_bytes() == b"true\n"
    except OSError:
        return False


def post_event():
    if sys.platform != "darwin":
        return False
    try:
        probe = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics").CGPreflightPostEventAccess
        probe.argtypes = []
        probe.restype = ctypes.c_bool
        return bool(probe())
    except (OSError, AttributeError):
        return False


def require_enabled():
    if not enabled():
        raise RuntimeError(DISABLED)
    if not post_event():
        raise RuntimeError(NOT_GRANTED)


def status():
    return {"keyboard_control_enabled": enabled(), "post_event": post_event()}


def hub_id(origin):
    return hashlib.sha256(origin.encode()).hexdigest()[:16]


def audit(hub, device, detail):
    # Called under INPUT_LOCK immediately before dispatch; an entry denotes an attempt.
    path = Path.home() / "Library/Logs/vitals-input.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = json.dumps({"time": datetime.now(timezone.utc).isoformat(), "hub": hub,
                        "device": device, **detail}, ensure_ascii=True).encode() + b"\n"
    flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags, 0o600), "ab") as log:
        if os.fstat(log.fileno()).st_size + len(entry) <= LOG_LIMIT:
            log.write(entry)
            return
    path.replace(path.with_suffix(".log.old"))
    with os.fdopen(os.open(path, flags, 0o600), "ab") as log:
        log.write(entry)
