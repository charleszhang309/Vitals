"""Sample connected Bluetooth accessory batteries through macOS inventories."""

from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
import logging
import plistlib
import re
from subprocess import SubprocessError
from threading import Lock
from time import monotonic
from xml.parsers.expat import ExpatError

from .native import native

logger = logging.getLogger(__name__)
CACHE_SECONDS = 60
MAX_DEVICES = 16
PARTS = ("left", "right", "case")
NATIVE_FAILURES = (OSError, RuntimeError, SubprocessError, ValueError, ExpatError, plistlib.InvalidFileException)
HID_KINDS = {"magic mouse": "mouse", "magic keyboard": "keyboard", "magic trackpad": "other",
             "apple wireless keyboard": "keyboard", "apple wireless trackpad": "other",
             "apple wireless mouse": "mouse"}
BLUETOOTH_KINDS = {"mouse": "mouse", "keyboard": "keyboard", "headphones": "headset",
                   "headset": "headset", "gamepad": "controller", "joystick": "controller"}


def _percent(value):
    if isinstance(value, str):
        match = re.fullmatch(r"([0-9]{1,3})\s*%?", value.strip())
        value = int(match[1]) if match else None
    return value if type(value) is int and 0 <= value <= 100 else None


def _charging(value):
    if isinstance(value, bool):
        return value
    if type(value) is int and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        value = value.casefold().strip()
        if value in {"yes", "true", "charging", "1"}:
            return True
        if value in {"no", "false", "not charging", "0"}:
            return False
    return None


def _address(value):
    if isinstance(value, bytes) and len(value) == 6:
        value = value.hex()
    if isinstance(value, str):
        compact = value.strip().replace(":", "").replace("-", "").lower()
        if re.fullmatch(r"[0-9a-f]{12}", compact) and compact not in {"000000000000", "ffffffffffff"}:
            return compact
    return None


def _name(value):
    return value.strip()[:200] if isinstance(value, str) else ""


def _kind(name, minor_type, has_parts):
    product = name.casefold()
    if "airpods max" in product:
        return "headset"
    if has_parts or "airpods" in product:
        return "earbuds"
    for family, kind in HID_KINDS.items():
        if family in product:
            return kind
    return BLUETOOTH_KINDS.get(_name(minor_type).casefold(), "other")


def _profiler_devices():
    raw = native("/usr/sbin/system_profiler", "-json", "-timeout", "4", "SPBluetoothDataType", timeout=5)
    report = json.loads(raw)
    controllers = report.get("SPBluetoothDataType") if isinstance(report, dict) else None
    if not isinstance(controllers, list):
        raise ValueError("蓝牙系统报告格式无效")
    devices = []
    for controller in controllers:
        if not isinstance(controller, dict) or not isinstance(controller.get("device_connected", []), list):
            raise ValueError("蓝牙设备列表格式无效")
        for entry in controller.get("device_connected", []):
            if isinstance(entry, dict):
                devices.extend((name, info) for name, info in entry.items() if isinstance(info, dict))
    return devices


def _registry_devices():
    raw = native("/usr/sbin/ioreg", "-a", "-r", "-d", "1", "-k", "BatteryPercent", timeout=2)
    # A successful query with no matching registry nodes yields no plist at all.
    if not raw.strip():
        return []
    entries = plistlib.loads(raw.encode("utf-8"))
    if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
        raise ValueError("外设 IORegistry 电量格式无效")
    return entries


def _battery_part(level, charging):
    return {"battery": _percent(level), "charging": _charging(charging)}


def _read_source(source, load):
    try:
        return load()
    except NATIVE_FAILURES as exc:
        logger.debug("无法读取 %s 外设电量（%s）", source, type(exc).__name__)
        return None


def _identity(address, name):
    seed = f"address:{address}" if address else f"name:{name.casefold()}"
    return "bt-" + sha256(seed.encode("utf-8")).hexdigest()[:24]


def _sample():
    profiler = _read_source("Bluetooth", _profiler_devices)
    registry = _read_source("IORegistry", _registry_devices)
    if profiler is None and registry is None:
        return None

    updated_at = datetime.now(timezone.utc).isoformat()
    devices = {}
    for device_name, info in profiler or []:
        name = _name(device_name)
        if not name:
            continue
        address = _address(info.get("device_address"))
        identifier = _identity(address, name)
        parts = {}
        for part in PARTS:
            level_key = f"device_batteryLevel{part.title()}"
            charge_key = f"device_batteryCharging{part.title()}"
            reading = _battery_part(info.get(level_key), info.get(charge_key))
            if reading["battery"] is not None or reading["charging"] is not None:
                parts[part] = reading
        main = _battery_part(info.get("device_batteryLevelMain"), info.get("device_batteryChargingMain"))
        devices[identifier] = {"id": identifier, "name": name,
                               "kind": _kind(name, info.get("device_minorType"), bool(parts)),
                               **main, "parts": parts or None,
                               "source": "bluetooth", "updated_at": updated_at}

    for info in registry or []:
        name = _name(info.get("Product"))
        if not name:
            continue
        kind = _kind(name, None, False)
        known_hid = any(family in name.casefold() for family in HID_KINDS)
        transport = _name(info.get("Transport")).casefold()
        if not known_hid and not transport.startswith("bluetooth"):
            continue
        address = next((address for key in ("DeviceAddress", "BluetoothAddress", "SerialNumber")
                        if (address := _address(info.get(key)))), None)
        identifier = _identity(address, name)
        part = _battery_part(info.get("BatteryPercent"), info.get("BatteryCharging"))
        if identifier in devices:
            device = devices[identifier]
            for key, value in part.items():
                if value is not None:
                    device[key] = value
            if known_hid:
                device["kind"] = kind
        else:
            devices[identifier] = {"id": identifier, "name": name, "kind": kind, **part,
                                   "parts": None, "source": "bluetooth", "updated_at": updated_at}

    return [device for device in devices.values()
            if device["battery"] is not None or device["charging"] is not None or device["parts"]][:MAX_DEVICES]


class PeripheralSampler:
    def __init__(self):
        self.lock = Lock()
        self.refresh_after = 0.0
        self.devices = None

    def sample(self):
        with self.lock:
            if monotonic() >= self.refresh_after:
                self.devices = _sample()
                self.refresh_after = monotonic() + CACHE_SECONDS
            return deepcopy(self.devices)


_peripherals = PeripheralSampler()


def sample_peripherals():
    """Return connected battery readings, or None when both inventories are unavailable."""
    return _peripherals.sample()
