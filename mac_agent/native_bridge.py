"""Transport for native inventory and controls. Platform calls run outside the heartbeat lock."""

import base64
import re
from threading import Lock
from time import monotonic, sleep

import httpx


APPS_UPLOAD_VERSION = 1
APP_SYNC_SECONDS = 34


def adapter():
    from mac_agent import native_mac
    return native_mac


class NativeSnapshot:
    def __init__(self):
        self.lock = Lock()
        self.fields = {"capabilities": [], "peripherals": [], "dnd": None}

    def latest(self):
        with self.lock:
            return dict(self.fields)

    def collect(self, stopped, viewing=lambda: True):
        next_probe = next_batteries = 0
        while not stopped.is_set():
            if next_probe and not viewing():
                stopped.wait(5)
                continue
            now = monotonic()
            changes = {}
            if now >= next_probe:
                changes["capabilities"] = self.probe("capabilities", [])
                next_probe = now + 600
            if now >= next_batteries:
                changes["peripherals"] = self.probe("peripherals", [])[:16]
                next_batteries = now + 60
            state = self.probe("state", {})
            for key in ("appearance", "dnd"):
                changes[key] = state.get(key)
            with self.lock:
                self.fields.update(changes)
            stopped.wait(5)

    @staticmethod
    def probe(name, fallback):
        try:
            return getattr(adapter(), name)()
        except Exception:
            # A missing framework or an unavailable permission affects only this probe.
            return fallback


def collect_apps(params):
    if params != {}:
        raise ValueError("应用同步参数无效")
    apps, icon = adapter().app_catalog()
    return sorted(apps, key=lambda app: app["name"].casefold())[:500], icon


def collect_app_icons(icon_for, apps, deadline, *, cancelled=None):
    icons = {}
    for app in apps:
        if (cancelled is not None and cancelled.is_set()) or monotonic() >= deadline:
            break
        try:
            icon = icon_for(app["id"])
        except (OSError, ValueError, RuntimeError):
            continue
        if icon and len(icon) <= 64 * 1024:
            icons[app["id"]] = base64.b64encode(icon).decode("ascii")
    return icons


def upload_inventory(client, route, phase, payload, deadline, *, cancelled=None):
    delay = 0.25
    while (remaining := deadline - monotonic()) > 0:
        if cancelled is not None and cancelled.is_set():
            return False
        try:
            options = {"params": {"phase": phase}} if phase != "combined" else {}
            if payload is not None:
                options["json"] = payload
            reply = client.post(route, **options, timeout=min(8, remaining))
        except httpx.TransportError:
            pass
        else:
            if reply.status_code == 404:
                return False
            if reply.status_code not in (408, 409, 425, 429) and not 500 <= reply.status_code < 600:
                reply.raise_for_status()
                return True
        pause = min(delay, max(0, deadline - monotonic()))
        if cancelled is None:
            sleep(pause)
        elif cancelled.wait(pause):
            return False
        delay = min(delay * 2, 2)
    if cancelled is not None and cancelled.is_set():
        return False
    raise TimeoutError("应用列表上传超时")


def dispatch(action, params, client, config, command_id, *, check_fresh=None):
    try:
        native = adapter()
    except ImportError:
        raise RuntimeError("此设备不支持该操作") from None
    if action == "app_launch":
        if (not isinstance(params, dict) or set(params) != {"app_id"} or not isinstance(params["app_id"], str)
                or not re.fullmatch(r"[a-z0-9]{8,64}", params["app_id"])):
            raise ValueError("应用标识无效")
        if check_fresh is not None:
            native.launch_app(params["app_id"], check_fresh=check_fresh)
        else:
            native.launch_app(params["app_id"])
        return None
    freshness = {"check_fresh": check_fresh} if check_fresh is not None else {}
    return native.execute(action, params, folders=getattr(config, "folders", {}), **freshness)
