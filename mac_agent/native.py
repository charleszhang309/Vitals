"""Bounded calls to the native macOS tools."""

from collections import deque
import logging
import os
import subprocess
from threading import Lock
from time import monotonic

OSASCRIPT = "/usr/bin/osascript"
_calls = deque()
_lock = Lock()
logger = logging.getLogger(__name__)


def osascript_per_minute(*, invocation=False):
    with _lock:
        now = monotonic()
        while _calls and _calls[0] <= now - 60:
            _calls.popleft()
        if invocation:
            _calls.append(now)
        return len(_calls)


class NativeCommandError(RuntimeError):
    def __init__(self, tool: str, returncode: int, stderr: str):
        self.returncode = returncode
        self.stderr = stderr.strip()
        super().__init__(f"{tool}: {self.stderr or returncode}")


def native(*args: str, input_text: str | None = None, timeout: float = 3) -> str:
    if args[0] == OSASCRIPT and logger.isEnabledFor(logging.DEBUG):
        osascript_per_minute(invocation=True)
    result = subprocess.run(args, input=input_text, capture_output=True, text=True, encoding="utf-8",
                            timeout=timeout, check=False, env={**os.environ, "LC_ALL": "en_US.UTF-8"})
    if result.returncode:
        raise NativeCommandError(args[0].rsplit("/", 1)[-1], result.returncode, result.stderr)
    return result.stdout


def apple(script: str, *args: str, timeout: float = 3) -> str:
    return native(OSASCRIPT, "-e", script, *args, timeout=timeout)


def javascript(script: str, *args: str, timeout: float = 3) -> str:
    return native(OSASCRIPT, "-l", "JavaScript", "-e", script, *args, timeout=timeout)
