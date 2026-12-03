"""macOS desktop preferences and locally configured Shortcuts."""

import json
from pathlib import Path
import plistlib
import re
import subprocess
from time import monotonic, sleep

from .native import apple, javascript, native
from .scene_clock import JXA_EXPIRY, SceneCommandRejected, script_budget


APPEARANCE_SCRIPTS = {
    mode: (
        'tell application id "com.apple.systemevents"\n'
        'tell appearance preferences\n'
        f'set dark mode to {value}\n'
        'return dark mode\n'
        'end tell\nend tell'
    )
    for mode, value in (("toggle", "not dark mode"), ("light", "false"), ("dark", "true"), ("probe", "dark mode"))
}
APPEARANCE_MODES = ("toggle", "light", "dark")
SCENE_APPEARANCE = JXA_EXPIRY + """
function run([mode, ...budget]) {
    const expired = expiry(budget);
    if (expired()) return "expired";
    const preferences = Application("com.apple.systemevents").appearancePreferences;
    const dark = mode === "toggle" ? !preferences.darkMode() : mode === "dark";
    if (expired()) return "expired";
    preferences.darkMode = dark;
    return preferences.darkMode();
}
"""
APPEARANCE_TIMEOUT = "系统外观切换超时，请稍后重试"
AUTOMATION_DENIED = "请在这台 Mac 的「隐私与安全性 → 自动化」中允许 Vitals 控制 System Events。"
DND_UNAVAILABLE = "请在这台 Mac 配置用于切换勿扰模式的快捷指令。"
FOLDER_KEY = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
DND_MODE = "com.apple.donotdisturb.mode.default"
PROBE_ERRORS = (OSError, ValueError, TypeError, RuntimeError, subprocess.SubprocessError, plistlib.InvalidFileException)


def local_options():
    path = Path.home() / "Library/Application Support/org.vitals.desktop/macos-controls.json"
    try:
        with path.open("rb") as file:
            raw = file.read(65_537)
        if len(raw) > 65_536:
            return {}
        options = json.loads(raw)
        return options if isinstance(options, dict) else {}
    except (OSError, ValueError):
        return {}


def configured_folders(options):
    deck = options.get("deck")
    entries = deck.get("folders") if isinstance(deck, dict) else None
    if not isinstance(entries, list) or len(entries) > 64:
        return {}
    folders = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        key, path = entry.get("id"), entry.get("path")
        if isinstance(key, str) and FOLDER_KEY.fullmatch(key) and isinstance(path, str):
            folders[key] = path
    return folders


def configured_shortcut(options):
    name = options.get("dnd_shortcut")
    if (isinstance(name, str) and 0 < len(name) <= 256 and name.strip() == name
            and not name.startswith("-") and name.isprintable()):
        return name
    return None


def read_appearance():
    # Heartbeats read appearance without sending an Apple event.
    try:
        prefs = plistlib.loads(native("/usr/bin/defaults", "export", "-g", "-", timeout=1).encode())
        if isinstance(prefs, dict):
            return "dark" if prefs.get("AppleInterfaceStyle") == "Dark" else "light"
    except PROBE_ERRORS:
        pass
    return None


def start_system_events():
    deadline = monotonic() + 5
    native("/usr/bin/open", "-gj", "-b", "com.apple.systemevents", timeout=5)
    while (remaining := deadline - monotonic()) > 0:
        try:
            native("/usr/bin/pgrep", "-x", "System Events", timeout=min(0.25, remaining))
            return
        except (RuntimeError, subprocess.TimeoutExpired):
            sleep(min(0.1, max(0, deadline - monotonic())))
    raise RuntimeError(APPEARANCE_TIMEOUT)


def apply_appearance(script, *, mode=None, check_fresh=None):
    if check_fresh is not None:
        check_fresh()
    try:
        start_system_events()
    except subprocess.TimeoutExpired:
        raise RuntimeError(APPEARANCE_TIMEOUT) from None
    except OSError:
        raise RuntimeError("Mac 当前无法切换外观。") from None
    budget = script_budget(check_fresh)
    try:
        if check_fresh is None:
            result = apple(script, timeout=10).strip()
        else:
            result = javascript(SCENE_APPEARANCE, mode, *budget, timeout=10).strip()
    except subprocess.TimeoutExpired:
        raise RuntimeError(APPEARANCE_TIMEOUT) from None
    except (OSError, RuntimeError) as error:
        if "(-1743)" in str(error):
            raise RuntimeError(AUTOMATION_DENIED) from None
        if "(-1712)" in str(error):
            raise RuntimeError(APPEARANCE_TIMEOUT) from None
        raise RuntimeError("Mac 当前无法切换外观。") from None
    if result == "expired":
        raise SceneCommandRejected("expired")
    if result not in ("true", "false"):
        raise RuntimeError("无法读取 Mac 外观状态。")
    return "dark" if result == "true" else "light"


def appearance_writable():
    # Read and reapply the value in one fixed script so a readable preference
    # alone never advertises write support.
    try:
        apply_appearance(APPEARANCE_SCRIPTS["probe"])
    except PROBE_ERRORS:
        return False
    return True


def change_appearance(mode, *, check_fresh=None):
    if mode not in APPEARANCE_MODES:
        raise ValueError("外观模式无效")
    return apply_appearance(APPEARANCE_SCRIPTS[mode], mode=mode, check_fresh=check_fresh)


def read_dnd():
    path = Path.home() / "Library/DoNotDisturb/DB/Assertions.json"
    try:
        rows = json.loads(path.read_bytes())["data"]
    except (OSError, ValueError, TypeError, KeyError):
        return None
    if not isinstance(rows, list) or not rows:
        return None
    states = []
    for row in rows:
        if not isinstance(row, dict) or not any(
            key in row for key in ("storeAssertionRecords", "storeInvalidationRecords", "storeInvalidationRequestRecords")
        ):
            return None
        records = row.get("storeAssertionRecords", [])
        if not isinstance(records, list):
            return None
        for record in records:
            if not isinstance(record, dict) or not isinstance(record.get("assertionDetails"), dict):
                return None
            mode = record["assertionDetails"].get("assertionDetailsModeIdentifier")
            if not isinstance(mode, str):
                return None
            states.append(mode)
    return DND_MODE in states


def change_dnd(mode, name, *, check_fresh=None):
    if mode not in ("toggle", "on", "off"):
        raise ValueError("勿扰模式参数无效")
    if name is None:
        raise RuntimeError(DND_UNAVAILABLE)
    current = read_dnd()
    if mode != "toggle" and current is None:
        raise RuntimeError("无法读取当前勿扰状态，不能指定开启或关闭。")
    desired = (not current if current is not None else None) if mode == "toggle" else mode == "on"
    if current is not None and current == desired:
        return current
    if check_fresh is not None:
        check_fresh()
    try:
        native("/usr/bin/shortcuts", "run", name, timeout=4)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        raise RuntimeError("Mac 无法运行已配置的勿扰快捷指令。") from None
    if desired is None:
        return read_dnd()
    deadline = monotonic() + 1
    while (current := read_dnd()) != desired:
        if monotonic() >= deadline:
            if mode == "toggle":
                return current
            raise RuntimeError("勿扰快捷指令运行后未达到指定状态。")
        sleep(0.1)
    return current
