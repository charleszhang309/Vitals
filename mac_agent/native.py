"""Bounded calls to the native macOS tools."""

import os
import subprocess

OSASCRIPT = "/usr/bin/osascript"


class NativeCommandError(RuntimeError):
    def __init__(self, tool: str, returncode: int, stderr: str):
        self.returncode = returncode
        self.stderr = stderr.strip()
        super().__init__(f"{tool}: {self.stderr or returncode}")


def native(*args: str, input_text: str | None = None, timeout: float = 3) -> str:
    result = subprocess.run(args, input=input_text, capture_output=True, text=True, encoding="utf-8",
                            timeout=timeout, check=False, env={**os.environ, "LC_ALL": "en_US.UTF-8"})
    if result.returncode:
        raise NativeCommandError(args[0].rsplit("/", 1)[-1], result.returncode, result.stderr)
    return result.stdout


def apple(script: str, *args: str, timeout: float = 3) -> str:
    return native(OSASCRIPT, "-e", script, *args, timeout=timeout)


def javascript(script: str, *args: str, timeout: float = 3) -> str:
    return native(OSASCRIPT, "-l", "JavaScript", "-e", script, *args, timeout=timeout)
