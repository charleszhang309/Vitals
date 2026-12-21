"""Host-only project selection and per-request Tailscale identity."""
import asyncio
import ctypes
from collections import Counter, OrderedDict
from threading import Event
import time

import psutil
from dataclasses import dataclass
import ipaddress
import os
from pathlib import Path
import re
import sys

from fastapi import HTTPException

from .config import ROOT
from .host_session import is_host
from . import setup_api


def local_drive(path):
    return (os.name == "nt" and re.fullmatch(r"[a-zA-Z]:", path.drive) and path.is_absolute()
            and ctypes.windll.kernel32.GetDriveTypeW(path.anchor) in (2, 3, 6))


def project_directory(value, data_dir, config_path):
    try:
        path = Path(value)
        if not local_drive(path) or ":" in str(path)[2:]:
            raise ValueError
        path = path.resolve(strict=True)
        home = Path.home().resolve()
        if (not local_drive(path) or not path.is_dir() or path == path.parent
                or home.is_relative_to(path)):
            raise ValueError
        protected = [ROOT, home / ".codex", home / ".claude", data_dir,
                     *(Path(path.anchor) / name for name in ("Windows", "Program Files", "Program Files (x86)"))]
        if config_path:
            protected.append(config_path.parent)
        if getattr(sys, "frozen", False):
            protected.append(Path(sys.executable).parent)
        for key in ("SystemRoot", "WINDIR", "ProgramFiles", "ProgramW6432", "ProgramFiles(x86)", "CODEX_HOME"):
            if os.environ.get(key):
                protected.append(Path(os.environ[key]))
        for target in protected:
            for folder in (target.absolute(), target.resolve()):
                if path.is_relative_to(folder) or folder.is_relative_to(path):
                    raise ValueError
        return path
    except (TypeError, ValueError, OSError, RuntimeError):
        raise HTTPException(422, "请选择有效的本机项目目录，不能使用系统、个人配置或 Vitals 目录。") from None


def personal(node):
    return not any(node.get(key) for key in ("Tags", "ShareeNode", "Shared", "Sharer", "IsTagged"))


def peers():
    candidates = setup_api.tailscale_candidates()
    if not candidates:
        raise OSError
    exe = candidates[0]
    status = setup_api.tailscale_json(exe, "status", "--json", timeout=3)
    own = status["Self"]
    user = own["UserID"]
    if not user or not own["ID"] or not personal(own) or status.get("BackendState") != "Running":
        raise ValueError
    devices, labels = {}, {}
    for node in status["Peer"].values():
        stable = node.get("ID")
        if (stable and stable != own["ID"] and node.get("UserID") == user and personal(node)
                and isinstance(stable, str)):
            host = (node.get("HostName") or "").strip()
            labels[stable] = (node.get("DNSName") or "").partition(".")[0] or stable
            name = labels[stable] if host.casefold() in ("", "localhost") else host
            devices[stable] = {"node_id": stable, "name": name,
                               "os": node.get("OS") or "", "online": bool(node.get("Online"))}
    counts = Counter(device["name"].casefold() for device in devices.values())
    for stable, device in devices.items():
        if counts[device["name"].casefold()] > 1:
            device["name"] += f" ({labels[stable]})"
    return exe, user, devices


IDENTITY_ERRORS = (*setup_api.TAILSCALE_ERRORS, KeyError, TypeError, AttributeError)


def list_devices():
    try:
        devices = sorted(peers()[2].values(), key=lambda d: (not d["online"], d["name"].casefold()))
        return {"devices": devices, "error": None}
    except IDENTITY_ERRORS:
        return {"devices": [], "error": "identity_unavailable"}


def whois(ip, stopped=None):
    deadline = time.monotonic() + 3
    exe, user, devices = peers()
    remaining = deadline - time.monotonic()
    if remaining <= 0 or (stopped and stopped.is_set()):
        raise OSError
    result = setup_api.tailscale_json(exe, "whois", "--json", ip, timeout=remaining)
    node = result["Node"]
    if (not personal(node) or node.get("User") != user or result["UserProfile"]["ID"] != user
            or node.get("StableID") not in devices):
        return None
    return node["StableID"]


@dataclass(frozen=True)
class Actor:
    name: str
    node: str | None = None


def connection_pid(peer, local):
    if not all(ipaddress.ip_address(addr[0]).is_loopback for addr in (peer, local)):
        raise ValueError
    owners = [row.pid for row in psutil.net_connections(kind="tcp")
              if row.status == psutil.CONN_ESTABLISHED and row.laddr == peer and row.raddr == local]
    if len(owners) != 1 or not owners[0]:
        raise ValueError
    return owners[0]


def tailscale_peer(peer, local, pid):
    """Prove the TCP owner belongs to the running service without requiring a process handle."""
    try:
        service = psutil.win_service_get("Tailscale")
        if service.status() != "running" or service.username().casefold() != "localsystem":
            return False
        parent = service.pid()
        if not parent:
            return False
        client = Path(setup_api.tailscale_candidates()[0]).resolve(strict=True)
        if client.name.lower() != "tailscale.exe" or not any(
                client.is_relative_to(Path(root).resolve(strict=True))
                for key in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432") if (root := os.getenv(key))):
            return False
        image = client.with_name("tailscaled.exe")
        command = service.binpath().strip()
        quoted = re.fullmatch(r'"([^"]+)"(?:\s+.*)?', command)
        if Path(quoted[1] if quoted else command) != image:
            return False

        daemon = psutil.Process(parent)
        started = daemon.create_time()
        if Path(daemon.exe()) != image:
            return False
        created = started
        if pid != parent:
            child = psutil.Process(pid)
            created = child.create_time()
            if child.ppid() != parent or Path(child.exe()) != image or created < started:
                return False

        # Process.create_time() is cached on each instance. Read fresh instances
        # after checking the stream again to reject socket churn and PID reuse.
        return (service.pid() == parent and service.status() == "running"
                and connection_pid(peer, local) == pid
                and psutil.Process(pid).create_time() == created
                and (pid == parent or psutil.Process(parent).create_time() == started))
    except (OSError, ValueError, TypeError, IndexError, AttributeError, RuntimeError, psutil.Error):
        return False


def serve_peer(peer, local):
    """Authenticate the client end of this exact loopback stream. Never cache it."""
    if os.name != "nt":
        return False
    try:
        return tailscale_peer(peer, local, connection_pid(peer, local))
    except (OSError, ValueError, TypeError, IndexError, RuntimeError, psutil.Error):
        return False


class Probes:
    """Bound work submitted to the shared executor, even if HTTP clients disconnect."""
    def __init__(self):
        self.slots = asyncio.Semaphore(3)
        self.cache = OrderedDict()
        self.running = {}
        self.stopped = Event()

    def close(self):
        self.stopped.set()
        self.cache.clear()
        for task in self.running.values():
            task.cancel()
        self.running.clear()

    async def run(self, fn, *args):
        def invoke():
            if self.stopped.is_set():
                raise OSError
            if fn is whois:
                return fn(*args, stopped=self.stopped)
            return fn(*args)

        if self.stopped.is_set():
            raise OSError
        async with self.slots:
            return await asyncio.to_thread(invoke)

    async def cached(self, fn, *args):
        if self.stopped.is_set():
            raise OSError
        key = (fn, *args)
        value, until = self.cache.get(key, (None, 0))
        if time.monotonic() < until:
            return value
        if key not in self.running:
            if len(self.running) >= 64:
                raise OSError
            self.running[key] = asyncio.create_task(self.lookup(key))
        try:
            return await asyncio.shield(self.running[key])
        except asyncio.CancelledError:
            if self.stopped.is_set():
                raise OSError from None
            raise

    async def lookup(self, key):
        try:
            value = await self.run(*key)
            self.cache[key] = value, time.monotonic() + (30 if value else 5)
            if len(self.cache) > 128:
                self.cache.popitem(last=False)
            return value
        finally:
            self.running.pop(key, None)


async def identify(request, manager):
    if is_host(request):
        return Actor(manager.hub.host_name), None
    ip = request.scope.get("vitals.client_ip")
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return None, "device_not_allowed"
    if address.is_loopback or not manager.config.devices:
        return None, "device_not_allowed"
    try:
        if "x-forwarded-for" in request.headers:
            if not await manager.probes.run(serve_peer, request.scope["client"], request.scope["server"]):
                return None, "device_not_allowed"
        node = await manager.probes.cached(whois, str(address))
    except IDENTITY_ERRORS:
        return None, "identity_unavailable"
    for device in manager.config.devices:
        if device.node_id == node:
            return Actor(device.name, node), None
    return None, "device_not_allowed"
