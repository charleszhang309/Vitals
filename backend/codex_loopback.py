"""Windows client-process checks for the hub's loopback listener."""
from collections import OrderedDict
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
from threading import Lock

import psutil

from . import codex_access
from .codex_client import Job


BROWSERS = {"msedge.exe", "chrome.exe", "firefox.exe", "msedgewebview2.exe", "brave.exe"}


def browser_image(path):
    if path.name.lower() not in BROWSERS:
        return False
    roots = [Path(os.environ[k]) for k in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432") if os.environ.get(k)]
    if local := os.environ.get("LOCALAPPDATA"):
        roots.extend(Path(local) / folder for folder in (
            "Programs", "Google/Chrome/Application", "Microsoft/Edge/Application",
            "Microsoft/EdgeWebView/Application", "BraveSoftware/Brave-Browser/Application", "Mozilla Firefox"))
    return any(path.is_relative_to(root) for root in roots)


def permitted(same_user, system, restricted, image):
    if restricted:
        return same_user and browser_image(image)
    return same_user or system


def check(ok):
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())


@contextmanager
def process_handle(kernel, pid):
    kernel.OpenProcess.restype = wintypes.HANDLE
    process = wintypes.HANDLE(kernel.OpenProcess(0x1000, False, pid))
    check(process)
    try:
        yield process
    finally:
        kernel.CloseHandle(process)


@contextmanager
def token_handle(kernel, security, process):
    token = wintypes.HANDLE()
    check(security.OpenProcessToken(process, 8, ctypes.byref(token)))  # TOKEN_QUERY
    try:
        yield token
    finally:
        kernel.CloseHandle(token)


def token_info(security, token, kind):
    buffer = ctypes.create_string_buffer(256)
    size = wintypes.DWORD()
    check(security.GetTokenInformation(token, kind, buffer, len(buffer), ctypes.byref(size)))
    return buffer


def restrictions(security, token):
    ctypes.set_last_error(0)
    restricted = security.IsTokenRestricted(token)
    if not restricted and ctypes.get_last_error():
        raise ctypes.WinError(ctypes.get_last_error())
    container = wintypes.DWORD.from_buffer(token_info(security, token, 29)).value  # TokenIsAppContainer
    label = token_info(security, token, 25)  # TokenIntegrityLevel
    sid = ctypes.c_void_p.from_buffer(label)
    security.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
    security.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)
    index = security.GetSidSubAuthorityCount(sid)[0] - 1
    if index < 0:
        raise ValueError
    integrity = security.GetSidSubAuthority(sid, index)[0]
    return bool(restricted), bool(container), integrity


def token_allowed(kernel, process):
    security = ctypes.WinDLL("advapi32", use_last_error=True)
    with token_handle(kernel, security, process) as token, token_handle(
            kernel, security, wintypes.HANDLE(-1)) as hub:
        # TOKEN_USER starts with a PSID. Keep both backing buffers alive.
        user = token_info(security, token, 1)
        own = token_info(security, hub, 1)
        sid = ctypes.c_void_p.from_buffer(user)
        same = bool(security.EqualSid(sid, ctypes.c_void_p.from_buffer(own)))
        system = bool(security.IsWellKnownSid(sid, 22))
        limited, container, integrity = restrictions(security, token)
        restricted = limited or container or integrity < 0x2000  # SECURITY_MANDATORY_MEDIUM_RID
        image = None
        if restricted and same:
            name = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(name))
            check(kernel.QueryFullProcessImageNameW(process, 0, name, ctypes.byref(size)))
            image = Path(name.value)
        return permitted(same, system, restricted, image)


def created(kernel, process):
    times = [ctypes.c_uint64() for _ in range(4)]
    check(kernel.GetProcessTimes(process, *(ctypes.byref(t) for t in times)))
    return times[0].value


class LoopbackPeers:
    def __init__(self):
        self.cache = OrderedDict()
        self.lock = Lock()

    def resolve(self, peer, local, proxied=False, scope=None):
        """True for ordinary clients, False for sandboxes, None for unknown owners."""
        try:
            pid = codex_access.connection_pid(peer, local)
            if proxied and codex_access.tailscale_peer(peer, local, pid):
                if scope is not None:
                    scope["vitals.serve_peer"] = True
                return True
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            with process_handle(kernel, pid) as process:
                key = (tuple(peer), tuple(local), pid, created(kernel, process))
                with self.lock:
                    if key in self.cache:
                        return self.cache[key]
                allowed = not Job.contains(process) and token_allowed(kernel, process)
                if codex_access.connection_pid(peer, local) != pid:
                    return None
                with self.lock:
                    self.cache[key] = allowed
                    if len(self.cache) > 512:
                        self.cache.popitem(last=False)
                return allowed
        except (OSError, ValueError, IndexError, TypeError, RuntimeError, psutil.Error):
            return None
