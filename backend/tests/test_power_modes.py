import ctypes
from hashlib import sha256
import json
from pathlib import Path
import stat
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest

from backend import control
from backend.config import Settings, load_settings, update_settings_file


BALANCED = "381b4222-f694-41f0-9685-ff5bb260df2e"
CUSTOM = "e32f284b-858e-4df8-8efb-e93f3af90b42"
EFFICIENCY = UUID("961cc777-2547-4f9d-8174-7d86181b8a7a")
BALANCED_PLAN = f"Power Scheme GUID: {BALANCED} (Balanced) *"
CUSTOM_PLAN = f"Power Scheme GUID: {CUSTOM} (Bitsum Highest Performance (custom))"
UNSUPPORTED = {"supported": False, "active": None}


def power_client(controller):
    app = FastAPI()
    app.include_router(control.control_router(controller))
    return TestClient(app)


def test_scene_restores_captured_plan_and_overlay_under_lock(monkeypatch):
    monkeypatch.setattr(control, "power_host_request", SimpleNamespace(get=lambda: True))
    controller = control.PowerControl(Settings())
    controller.settings.power_modes["balanced"].guid = UUID(CUSTOM)
    state = {"guid": CUSTOM, "mode": "balanced", "overlay": "performance"}
    native = Mock()

    def snapshot():
        assert controller.lock._is_owned()
        return {**state, "overlay": {"active": state["overlay"]}}

    def powercfg(verb, guid):
        assert controller.lock._is_owned() and verb == "/setactive"
        native(guid)
        state["guid"] = guid

    monkeypatch.setattr(controller, "active_power", snapshot)
    monkeypatch.setattr(control, "powercfg", powercfg)
    monkeypatch.setattr(control, "overlay_state", lambda: ({"active": state["overlay"]}, object()))
    monkeypatch.setattr(control, "set_power_overlay", lambda _, name: state.update(overlay=name))
    previous = (BALANCED, "balanced", "efficiency")
    scene = (CUSTOM, "balanced", "performance")
    assert controller.scene_power((CUSTOM, "balanced", "efficiency"), previous) is None
    native.assert_not_called()
    assert controller.scene_power(scene, previous) == previous
    native.assert_called_once_with(BALANCED)

    monkeypatch.setattr(control, "powercfg", Mock())  # The OS leaves the plan as-is.
    with pytest.raises(HTTPException, match="Windows 未确认恢复电源计划"):
        controller.scene_power(previous, scene)


@pytest.mark.parametrize("output, names", [
    (f"Existing Power Schemes\r\n-------------------\r\n{BALANCED_PLAN}\r\n{CUSTOM_PLAN}",
     ["Balanced", "Bitsum Highest Performance (custom)"]),
    (f"现有电源计划\n电源计划 GUID: {BALANCED.upper()} （平衡） *\n電源プラン GUID: {CUSTOM} (ゲーム（高速）)",
     ["平衡", "ゲーム（高速）"]),
])
def test_parse_power_plans_with_localized_names(output, names):
    assert control.parse_power_plans(output) == [
        {"guid": BALANCED, "name": names[0], "active": True},
        {"guid": CUSTOM, "name": names[1], "active": False},
    ]


def test_power_slots_validate_and_persist_without_losing_fan_profiles(tmp_path, monkeypatch):
    monkeypatch.setattr(control, "power_host_request", SimpleNamespace(get=lambda: True))
    path = tmp_path / "settings.json"

    def seed(document, defaults):
        modes = {name: mode.model_dump(mode="json") for name, mode in defaults.power_modes.items()}
        modes["silent"]["fan_profile"] = "quiet.json"
        modes["custom"] = {"guid": CUSTOM}
        document.update(host="localhost", power_modes=modes)

    original = update_settings_file(path, seed)
    monkeypatch.setattr(control, "powercfg", Mock(return_value=f"{BALANCED_PLAN}\n{CUSTOM_PLAN}"))
    monkeypatch.setattr(control, "overlay_state", lambda: (UNSUPPORTED, None))
    controller = control.PowerControl(original, config_path=path)
    slots = {"silent": None, "balanced": BALANCED, "performance": CUSTOM}
    with power_client(controller) as client:
        before = path.read_bytes()
        rejected = client.put("/api/control/power/slots", json={**slots, "silent": str(UUID(int=1))})
        assert rejected.status_code == 422
        assert path.read_bytes() == before
        saved_slots = client.put("/api/control/power/slots", json=slots).json()
        revision = sha256(path.read_bytes()).hexdigest()
        assert saved_slots == {"slots": slots, "revision": revision}
        assert client.get("/api/control/power/plans").json() == {
            "plans": control.parse_power_plans(f"{BALANCED_PLAN}\n{CUSTOM_PLAN}"),
            "overlay": UNSUPPORTED, "slots": slots, "revision": revision,
        }
        status = client.get("/api/control/power").json()
        assert status["modes"] == ["balanced", "performance", "custom"]
        assert client.post("/api/control/power", json={"mode": "silent"}).status_code == 400
    saved = load_settings(path)
    assert saved.host == "localhost"
    assert saved.power_modes["silent"].guid is None
    assert saved.power_modes["silent"].fan_profile.name == "quiet.json"
    assert saved.power_modes["performance"].guid == saved.power_modes["custom"].guid == UUID(CUSTOM)


@pytest.mark.parametrize("single_plan, supported, target, via", [
    (True, True, "silent", "overlay"),
    (True, False, "balanced", "plan"),
    (False, True, "balanced", "plan"),
    (False, False, "balanced", "plan"),
])
def test_set_power_uses_overlay_only_for_one_plan_with_native_support(monkeypatch, single_plan, supported, target, via):
    monkeypatch.setattr(control, "power_host_request", SimpleNamespace(get=lambda: True))
    active = UUID(int=0)

    def get_overlay(pointer):
        ctypes.memmove(pointer, active.bytes_le, 16)
        return 0

    def set_overlay(pointer):
        nonlocal active
        active = UUID(bytes_le=ctypes.string_at(pointer, 16))
        return 0

    setter = Mock(side_effect=set_overlay)
    dll = SimpleNamespace(PowerGetEffectiveOverlayScheme=Mock(side_effect=get_overlay))
    if supported:
        dll.PowerSetActiveOverlayScheme = setter
    monkeypatch.setattr(control, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(control, "power_scheme_revision", lambda: None)
    monkeypatch.setattr(control.ctypes, "WinDLL", Mock(return_value=dll), raising=False)
    plans = BALANCED_PLAN if single_plan else f"{BALANCED_PLAN}\n{CUSTOM_PLAN}"
    powercfg = Mock(side_effect=lambda command, *args: plans if command == "/list" else BALANCED_PLAN)
    monkeypatch.setattr(control, "powercfg", powercfg)

    with power_client(control.PowerControl(Settings())) as client:
        assert client.post("/api/control/power", json={"mode": target}).json() == {
            "guid": BALANCED, "mode": target, "via": via, "fan_control": {"status": "skipped"},
        }
        response = client.get("/api/control/power").json()
    expected_overlay = {"supported": True, "active": "best_efficiency" if via == "overlay" else "balanced"}
    assert response == {
        "guid": BALANCED, "name": "Balanced", "mode": target,
        "modes": ["silent", "balanced", "performance"],
        "overlay": expected_overlay if supported else UNSUPPORTED, "vendor_managed_hint": False,
    }
    if via == "overlay":
        setter.assert_called_once()
        assert active == EFFICIENCY
        assert all(call.args[0] != "/setactive" for call in powercfg.call_args_list)
    else:
        setter.assert_not_called()
        powercfg.assert_any_call("/setactive", BALANCED)


def test_active_power_names_unmapped_vendor_plan(monkeypatch):
    monkeypatch.setattr(control, "powercfg", Mock(return_value=CUSTOM_PLAN))
    monkeypatch.setattr(control, "overlay_state", lambda: (UNSUPPORTED, None))
    with power_client(control.PowerControl(Settings())) as client:
        assert client.get("/api/control/power").json() == {
            "guid": CUSTOM, "name": "Bitsum Highest Performance (custom)", "mode": None,
            "modes": ["silent", "balanced", "performance"], "overlay": UNSUPPORTED,
            "vendor_managed_hint": True,
        }


def test_fan_only_mode_tracks_successful_dispatch_until_the_plan_changes(tmp_path, monkeypatch):
    exe = tmp_path / "FanControl.exe"
    quiet, cool = tmp_path / "quiet.json", tmp_path / "cool.json"
    settings = Settings(fancontrol_exe=exe, power_modes={
        "balanced": {"guid": BALANCED}, "performance": {"guid": CUSTOM},
        "quiet": {"guid": None, "fan_profile": quiet}, "cool": {"guid": None, "fan_profile": cool},
    })
    active = [BALANCED]

    def powercfg(command, *args):
        if command == "/list":
            return "\n".join(f"Power Scheme GUID: {guid} ({name}){' *' if active[0] == guid else ''}"
                             for guid, name in [(BALANCED, "Balanced"), (CUSTOM, "Performance")])
        assert command == "/getactivescheme"
        return f"Power Scheme GUID: {active[0]} (Active)"

    dispatch = Mock(side_effect=[{"status": "failed"}, {"status": "dispatched"}, {"status": "failed"}])
    monkeypatch.setattr(control, "dispatch_fan_profile", dispatch)
    monkeypatch.setattr(control, "powercfg", powercfg)
    monkeypatch.setattr(control, "overlay_state", lambda: (UNSUPPORTED, None))
    power = control.PowerControl(settings)
    from backend.deck_actions import DeckActions
    from backend.deck_plugins import DeckPluginRegistry
    import asyncio
    engine = DeckActions(settings, None, "windows", None, power, None, DeckPluginRegistry(tmp_path))
    assert "quiet" in asyncio.run(engine.catalog())["power_modes"]
    with pytest.raises(control.SceneFanError) as failure:
        power.scene_power((BALANCED, "balanced", None), "quiet")
    assert failure.value.observed == (BALANCED, "balanced", None)
    assert power.latest["mode"] == "balanced"
    assert power.set_power("quiet")["fan_control"]["status"] == "dispatched"
    assert power.active_power()["mode"] == "quiet"
    assert power.set_power("cool")["fan_control"]["status"] == "failed"
    assert power.latest["mode"] == power.active_power()["mode"] == "quiet"
    active[0] = CUSTOM
    assert power.active_power()["mode"] == "performance"
    active[0] = BALANCED
    assert power.active_power()["mode"] == "balanced"


@pytest.mark.parametrize("replace_exe", [True, False])
def test_fan_dispatch_rechecks_saved_targets_are_regular_files(tmp_path, monkeypatch, replace_exe):
    exe, profile = tmp_path / "FanControl.exe", tmp_path / "quiet.json"
    exe.touch()
    profile.touch()
    control.check_fancontrol_file(exe, ".exe", "fancontrol_exe")
    control.check_fancontrol_file(profile, ".json", "fan_profile")
    changed = exe if replace_exe else profile
    changed.unlink()
    changed.mkdir()
    popen = Mock()
    monkeypatch.setattr(control.subprocess, "Popen", popen)
    assert control.dispatch_fan_profile(exe, profile)["status"] == "failed"
    popen.assert_not_called()


def test_fan_dispatch_resolves_legacy_paths_from_root(tmp_path, monkeypatch):
    root = tmp_path / "project"
    folder = root / "fans"
    folder.mkdir(parents=True)
    exe, profile = folder / "FanControl.exe", folder / "quiet.json"
    exe.touch()
    profile.touch()
    path = tmp_path / "saved-settings.json"
    path.write_text(json.dumps({"fancontrol_exe": "fans/FanControl.exe", "power_modes": {
        "quiet": {"guid": None, "fan_profile": "fans/quiet.json"},
    }}), encoding="utf-8")
    monkeypatch.setattr(control, "ROOT", root)
    monkeypatch.chdir(tmp_path)
    settings = load_settings(path)
    popen = Mock(return_value=Mock(poll=Mock(return_value=0)))
    monkeypatch.setattr(control.subprocess, "Popen", popen)

    assert control.dispatch_fan_profile(settings.fancontrol_exe, settings.power_modes["quiet"].fan_profile) == {
        "status": "dispatched",
    }
    assert popen.call_args.args == ([str(exe), "-c", str(profile)],)
    assert popen.call_args.kwargs["cwd"] == folder


@pytest.mark.parametrize("relative", [False, True])
def test_fan_dispatch_does_not_follow_a_reparse_point_in_a_saved_path(tmp_path, monkeypatch, relative):
    exe = tmp_path / "FanControl.exe"
    redirected = tmp_path / "redirected"
    exe.touch()
    original_lstat = Path.lstat

    def lstat(path):
        if path == redirected:
            return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        assert redirected not in path.parents
        return original_lstat(path)

    popen = Mock()
    monkeypatch.setattr(control, "ROOT", tmp_path)
    monkeypatch.setattr(Path, "lstat", lstat)
    monkeypatch.setattr(control.subprocess, "Popen", popen)
    profile = redirected / "quiet.json"
    if relative:
        profile = profile.relative_to(tmp_path)
    assert control.dispatch_fan_profile(exe, profile)["status"] == "failed"
    popen.assert_not_called()


@pytest.mark.parametrize("saved", ["../quiet.json", r"folder\..\quiet.json", r"C:quiet.json", r"\quiet.json",
                                  r"\\server\share\quiet.json", r"\\?\C:\quiet.json"])
def test_fan_dispatch_rejects_unsafe_saved_profile_before_probing_either_path(tmp_path, monkeypatch, saved):
    probe = Mock(side_effect=AssertionError("unsafe fan path reached filesystem validation"))
    monkeypatch.setattr(control, "regular_fan_file", probe)
    assert control.dispatch_fan_profile(tmp_path / "FanControl.exe", Path(saved))["status"] == "failed"
    probe.assert_not_called()


def test_power_endpoints_keep_non_windows_behavior(monkeypatch):
    monkeypatch.setattr(control, "os", SimpleNamespace(name="posix"))
    slots = {"silent": None, "balanced": None, "performance": None}
    with power_client(control.PowerControl(Settings())) as client:
        assert client.get("/api/control/power").status_code == 503
        assert client.get("/api/control/power/plans").status_code == 503
        assert client.put("/api/control/power/slots", json=slots).status_code == 503
        assert client.post("/api/control/power", json={"mode": "balanced"}).status_code == 503
    with power_client(control.MacPowerControl(Settings())) as client:
        assert client.get("/api/control/power").json() == {
            "guid": None, "name": None, "mode": None, "modes": [],
            "overlay": UNSUPPORTED, "vendor_managed_hint": False,
        }
        assert client.get("/api/control/power/plans").status_code == 503
        assert client.put("/api/control/power/slots", json=slots).status_code == 503
        assert client.post("/api/control/power", json={"mode": "balanced"}).status_code == 409
