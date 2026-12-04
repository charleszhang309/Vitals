"""Adapter shared by the Mac hub and the remote Mac agent."""

from pathlib import Path
import subprocess

from . import mac_desktop, mac_display, mac_peripherals, native_inventory

PROBE_ERRORS = (OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError)
launch_app = native_inventory.launch_app
list_apps = native_inventory.list_apps
app_catalog = native_inventory.app_catalog
app_icon = native_inventory.icon_for_app_id


def state():
    return {"appearance": mac_desktop.read_appearance(), "dnd": mac_desktop.read_dnd()}


def peripherals():
    return mac_peripherals.sample_peripherals() or []


def can_launch():
    return native_inventory.apps_available()


def capabilities():
    detected = ["open_folder"]
    probes = {
        "apps": native_inventory.apps_available,
        "app_launch": can_launch,
        "brightness": mac_display.brightness_available,
        "appearance_toggle": mac_desktop.appearance_writable,
        "dnd_toggle": lambda: (Path("/usr/bin/shortcuts").is_file()
                               and mac_desktop.configured_shortcut(mac_desktop.local_options()) is not None),
        "peripherals": lambda: mac_peripherals.sample_peripherals() is not None,
    }
    for flag, probe in probes.items():
        try:
            if probe():
                detected.append(flag)
        except PROBE_ERRORS:
            continue
    return detected


def execute(action, payload, *, folders=None, check_fresh=None):
    if not isinstance(payload, dict):
        raise ValueError("桌面控制指令参数无效")
    freshness = {"check_fresh": check_fresh} if check_fresh is not None else {}
    if action == "brightness":
        return mac_display.change_brightness(payload, **freshness)
    if action == "brightness_get" and not payload:
        return mac_display.read_brightness()
    if action in ("appearance", "dnd") and set(payload) == {"mode"}:
        if action == "appearance":
            return {"value": mac_desktop.change_appearance(payload["mode"], **freshness) == "dark"}
        shortcut = mac_desktop.configured_shortcut(mac_desktop.local_options())
        return {"value": mac_desktop.change_dnd(payload["mode"], shortcut, **freshness)}
    if action == "open_folder" and set(payload) == {"folder"}:
        local = mac_desktop.configured_folders(mac_desktop.local_options())
        native_inventory.open_folder(payload["folder"], local if folders is None else {**local, **folders}, **freshness)
        return {"effect": "opened"}
    raise ValueError("桌面控制指令参数无效")
