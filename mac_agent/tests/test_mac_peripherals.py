import json
import plistlib
from subprocess import TimeoutExpired

from backend.inventory_models import Peripherals


def test_connected_airpods_and_magic_devices_match_heartbeat_contract(monkeypatch):
    from mac_agent import mac_peripherals

    profiler = {"SPBluetoothDataType": [{
        "device_connected": [
            {"Studio buds": {
                "device_address": "02:AA:10:20:30:40",
                "device_batteryLevelLeft": "0 %",
                "device_batteryLevelRight": "33%",
                "device_batteryLevelCase": "88%",
                "device_batteryChargingCase": "yes",
            }},
            {"Desk keyboard": {"device_address": "02:AA:10:20:30:41", "device_minorType": "Keyboard"}},
        ],
        "device_not_connected": [
            {"Stale AirPods": {"device_batteryLevelLeft": "100%"}},
        ],
    }]}
    registry = [
        {"Product": "Magic Keyboard", "BatteryPercent": 30, "DeviceAddress": "02-aa-10-20-30-41"},
        {"Product": "Magic Mouse", "BatteryPercent": 91, "BatteryCharging": False},
        {"Product": "Magic Trackpad", "BatteryPercent": 13},
        {"Product": "Invalid Magic Trackpad", "BatteryPercent": 101},
        {"Product": "MacBook Pro", "BatteryPercent": 94},
    ]

    def native(tool, *args, timeout):
        if tool.endswith("system_profiler"):
            return json.dumps(profiler)
        return plistlib.dumps(registry).decode()

    monkeypatch.setattr(mac_peripherals, "native", native)
    devices = mac_peripherals.PeripheralSampler().sample()
    result = Peripherals.model_validate({"devices": devices, "updated_at": devices[0]["updated_at"]})
    by_name = {device.name: device for device in result.devices}
    assert set(by_name) == {"Studio buds", "Desk keyboard", "Magic Mouse", "Magic Trackpad"}
    assert by_name["Desk keyboard"].kind == "keyboard" and by_name["Desk keyboard"].battery == 30
    assert by_name["Magic Mouse"].kind == "mouse" and by_name["Magic Mouse"].charging is False
    assert by_name["Magic Trackpad"].kind == "other" and by_name["Magic Trackpad"].battery == 13
    earbuds = by_name["Studio buds"]
    assert earbuds.kind == "earbuds" and earbuds.battery is None and earbuds.charging is None
    assert {name: part.model_dump() for name, part in earbuds.parts.items()} == {
        "left": {"battery": 0, "charging": None},
        "right": {"battery": 33, "charging": None},
        "case": {"battery": 88, "charging": True},
    }
    assert "02aa10203040" not in earbuds.id


def test_readable_empty_inventory_differs_from_unavailable(monkeypatch):
    from mac_agent import mac_peripherals

    def empty(tool, *args, timeout):
        if tool.endswith("system_profiler"):
            raise TimeoutExpired(tool, timeout)
        return ""  # ioreg found no matching nodes and exited successfully.

    monkeypatch.setattr(mac_peripherals, "native", empty)
    assert mac_peripherals.PeripheralSampler().sample() == []

    monkeypatch.setattr(mac_peripherals, "native", lambda *args, **kwargs: "{}")
    assert mac_peripherals.PeripheralSampler().sample() is None


def test_sample_cache_keeps_success_and_recovers_after_failed_read(monkeypatch):
    from mac_agent import mac_peripherals

    seconds = 5
    calls = []

    def native(tool, *args, timeout):
        calls.append(tool)
        if seconds < 65:
            raise OSError("unavailable")
        if tool.endswith("system_profiler"):
            return '{"SPBluetoothDataType":[{"controller_properties":{}}]}'
        return ""

    monkeypatch.setattr(mac_peripherals, "native", native)
    monkeypatch.setattr(mac_peripherals, "monotonic", lambda: seconds)
    sampler = mac_peripherals.PeripheralSampler()
    assert sampler.sample() is None
    seconds = 64
    assert sampler.sample() is None
    assert len(calls) == 2
    seconds = 65
    assert sampler.sample() == []
    seconds = 124
    assert sampler.sample() == []
    assert len(calls) == 4
