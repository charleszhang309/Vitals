"""Transport for native inventory and controls. Platform calls run outside the heartbeat lock."""

import base64
import re
from threading import Lock
from time import monotonic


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


def dispatch(action, params, client, config, command_id, *, check_fresh=None):
    try:
        native = adapter()
    except ImportError:
        raise RuntimeError("此设备不支持该操作") from None
    if action == "apps_sync":
        if params != {}:
            raise ValueError("应用同步参数无效")
        apps = sorted(native.list_apps(), key=lambda app: app["name"].casefold())[:500]
        icons = {}
        # An Agent request expires on the Hub. Return the list even if a slow
        # icon extractor cannot finish every optional thumbnail in this cycle.
        deadline = monotonic() + 20
        for app in apps:
            if monotonic() >= deadline:
                break
            try:
                icon = native.app_icon(app["id"])
            except (OSError, ValueError, RuntimeError):
                continue
            if icon and len(icon) <= 64 * 1024:
                icons[app["id"]] = base64.b64encode(icon).decode("ascii")
        client.post(f"/api/agents/{config.device_id}/apps/{command_id}",
                    json={"apps": apps, "icons": icons}, timeout=30).raise_for_status()
        return None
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
