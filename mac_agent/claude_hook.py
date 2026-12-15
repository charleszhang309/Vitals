"""Record only the local metadata required by the Claude task collector."""

import json
import os
import re
import sys
from threading import Thread
import time

from mac_agent.ai_tasks import HOOK_EVENTS, _basename, _identifier, default_hook_events_path


_ROTATE_BYTES = 256 * 1024
_INPUT_LIMIT = 2 * 1024 * 1024
_TOKEN = re.compile(r"[A-Za-z0-9_.:-]{1,128}")


def _token(value):
    return value if isinstance(value, str) and _TOKEN.fullmatch(value) else None


def _append(path, line, deadline):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            def lock():
                msvcrt.locking(lock_fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            def lock():
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        while time.monotonic() < deadline:
            try:
                lock()
            except OSError:
                time.sleep(0.01)
            else:
                break
        else:
            return
        try:
            if path.stat().st_size + len(line) > _ROTATE_BYTES:
                os.replace(path, path.with_suffix(path.suffix + ".1"))
        except OSError:
            pass
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0)
        fd = os.open(path, flags, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    finally:
        os.close(lock_fd)


def _record(fd, deadline):
    try:
        raw = bytearray()
        # A raw descriptor cannot hold a buffered stdin lock during shutdown.
        while len(raw) <= _INPUT_LIMIT:
            chunk = os.read(fd, min(64 * 1024, _INPUT_LIMIT + 1 - len(raw)))
            if not chunk:
                break
            raw.extend(chunk)
        if len(raw) > _INPUT_LIMIT:
            return
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            return
        event = payload.get("hook_event_name")
        session = _identifier(payload.get("session_id"))
        if event not in HOOK_EVENTS or session is None:
            return
        cwd = _basename(payload.get("cwd"))
        if len(cwd) > 512 or any(ord(char) < 32 for char in cwd):
            cwd = ""
        line = json.dumps({
            "event": event,
            "session_id": session,
            "cwd": cwd,
            "notification_type": _token(payload.get("notification_type")),
            "tool_name": _token(payload.get("tool_name")),
            "ts": time.time(),
        }, separators=(",", ":")).encode("ascii") + b"\n"
        _append(default_hook_events_path(), line, deadline)
    except Exception:
        # A hook must never report errors or include input data in diagnostics.
        pass


def main() -> int:
    try:
        deadline = time.monotonic() + 0.75
        worker = Thread(target=_record, args=(sys.stdin.fileno(), deadline), daemon=True)
        worker.start()
        worker.join(max(0, deadline - time.monotonic()))
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
