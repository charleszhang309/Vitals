"""Local-only Deck keyboard consent and a redacted, bounded dispatch audit."""
import argparse
import ctypes
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile

DISABLED = "这台 Mac 未开启 Deck 键盘控制，请在这台 Mac 的 Vitals 中开启"
NOT_GRANTED = "Mac 尚未允许 Vitals 发送按键，请在这台 Mac 的 Vitals 中授予键盘控制权限后重试"
LOG_LIMIT = 1024 * 1024
RISK_NOTICE = (
    "macOS only allows this through System & App Protection Override. That grant lets Vitals "
    "read, change and export all your data, browse as you, see everything you type and control your Mac.",
    "Vitals presses keys sent from your hub. A compromised device on your network could use this to control this Mac.",
    "Use Tailscale Serve, never Funnel. Limit Tailscale access to your own devices and never share the pairing token.",
)


def preference_path():
    return Path.home() / "Library/Preferences/org.vitals.desktop/keyboard-control.json"


def enabled():
    try:
        return preference_path().read_bytes() == b"true\n"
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


def set_enabled(value):
    path = preference_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    pending = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
            pending = Path(temporary.name)
            os.fchmod(temporary.fileno(), 0o600)
            temporary.write(b"true\n" if value else b"false\n")
            temporary.flush()
            os.fsync(temporary.fileno())
        pending.replace(path)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


def print_status():
    print(json.dumps(status()))


def main():
    parser = argparse.ArgumentParser(description="Manage local Vitals Deck keyboard consent.")
    parser.add_argument("action", choices=("enable", "disable", "status"))
    action = parser.parse_args().action
    if action == "enable":
        print("Read this before turning it on", *RISK_NOTICE, sep="\n")
        try:
            confirmed = input("Type YES to enable Deck keyboard control: ") == "YES"
        except EOFError:
            confirmed = False
        if not confirmed:
            return 1
    if action != "status":
        try:
            set_enabled(action == "enable")
        except OSError:
            print("无法保存键盘控制设置。", file=sys.stderr)
            return 1
    print_status()
    return 0


def hub_id(origin):
    return hashlib.sha256(origin.encode()).hexdigest()[:16]


def audit(hub, device, detail):
    import fcntl

    # Called under INPUT_LOCK immediately before dispatch; an entry denotes an attempt.
    path = Path.home() / "Library/Logs/vitals-input.log"
    entry = json.dumps({"time": datetime.now(timezone.utc).isoformat(), "hub": hub,
                        "device": device, **detail}, ensure_ascii=True).encode() + b"\n"
    flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # The lock is on a separate file so that it stays valid when the log is renamed.
        with os.fdopen(os.open(path.with_suffix(".lock"), flags, 0o600), "ab") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            os.fchmod(lock.fileno(), 0o600)
            with os.fdopen(os.open(path, flags, 0o600), "ab") as log:
                os.fchmod(log.fileno(), 0o600)
                if os.fstat(log.fileno()).st_size + len(entry) <= LOG_LIMIT:
                    log.write(entry)
                    return
            path.replace(path.with_suffix(".log.old"))
            with os.fdopen(os.open(path, flags, 0o600), "ab") as log:
                os.fchmod(log.fileno(), 0o600)
                log.write(entry)
    except OSError as exc:
        raise RuntimeError("无法写入键盘审计日志") from exc


if __name__ == "__main__":
    raise SystemExit(main())
