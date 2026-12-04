import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend import brightness_windows, controls_windows, native_control
from backend.control_models import (
    AppMute, AppVolume, Appearance, Brightness, ControlModel, DisplayList, Dnd, OpenFolder,
    SessionChange, SetBrightness, WindowTopmost,
)


ROWS = {"displays": [{"id": "external-1", "name": "Studio", "kind": "external", "percent": 50}]}
SESSION = {"app": "player.exe", "name": "Player", "percent": 50, "muted": False, "active": True}


@pytest.fixture
def engine():
    return SimpleNamespace(platform="windows", remote=AsyncMock(),
                           target=lambda target: ("windows", None) if target == "hub" else
                           ("macos", {"capabilities": ["brightness", "appearance_toggle", "open_folder"]}))


@pytest.fixture
def api(engine):
    app = FastAPI()
    app.include_router(native_control.native_control_router(engine))
    with TestClient(app) as client:
        yield client


@pytest.mark.parametrize("model,payload", [
    (Brightness, {"display": "all", "value": 101, "mode": "step"}),
    (Brightness, {"display": "all", "value": -10, "mode": "set"}),
    (SetBrightness, {"display": "all", "percent": True}),
    (SetBrightness, {"display": "all", "percent": 100, "script": "x"}),
    (Appearance, {"mode": "arbitrary"}),
    (Dnd, {"mode": "yes"}),
    (AppVolume, {"app": "player.exe", "step": -101}),
    (AppMute, {"app": "Explorer.exe"}),
    (AppMute, {"app": "c:\\temp\\a.exe"}),
    (SessionChange, {}),
    (SessionChange, {"percent": "15"}),
    (WindowTopmost, {"mode": "set"}),
    (OpenFolder, {"folder": "custom:../test"}),
    (OpenFolder, {"folder": "shell:startup"}),
    (DisplayList, {"displays": ROWS["displays"] * 33}),
])
def test_strict_models(model, payload):
    with pytest.raises(ValidationError):
        model.model_validate(payload)


def test_brightness_local_and_remote(api, engine, monkeypatch):
    brightness = Mock(return_value=ROWS)
    monkeypatch.setattr(brightness_windows, "brightness", brightness)
    url = "/api/display/brightness"
    assert api.get(url).json() == ROWS
    assert api.post(url, json={"display": "all", "percent": 30}).json() == ROWS
    assert brightness.call_args.args[0] == Brightness(display="all", mode="set", value=30)
    engine.remote.return_value = DisplayList.model_validate(ROWS)
    assert api.get(url + "?target=mac").json() == ROWS
    assert engine.remote.await_args.args[1].action == "brightness_get"
    assert api.post(url + "?target=mac", json={"display": "external-1", "percent": 30}).json() == ROWS
    assert engine.remote.await_args.args[1].payload.display == "external-1"
    engine.remote.return_value = False
    assert api.get(url + "?target=mac").status_code == 409
    brightness.side_effect = brightness_windows.BrightnessError("找不到可调节的显示器")
    assert api.post(url, json={"display": "ghost", "percent": 0}).json()["detail"] == "找不到可调节的显示器"
    assert api.post(url, json={"display": "x", "percent": 150}).status_code == 422


def test_sessions_api(api, engine, monkeypatch):
    native = Mock(side_effect=[{"sessions": [SESSION]}, {**SESSION, "muted": True}])
    monkeypatch.setattr(controls_windows, "app_audio", native)
    assert api.get("/api/audio/apps").json() == {"sessions": [SESSION]}
    assert api.post("/api/audio/apps/player.exe", json={"muted": True}).json()["muted"]
    native.assert_called_with("player.exe", muted=True)
    assert api.post("/api/audio/apps/player.exe", json={}).status_code == 422
    assert api.get("/api/audio/apps?target=mac").status_code == 409
    native.side_effect = HTTPException(409, "该应用当前没有播放音频")
    assert api.post("/api/audio/apps/gone.exe", json={"percent": 0}).json()["detail"] == "该应用当前没有播放音频"
    native.side_effect = OSError("sensitive driver error")
    assert api.get("/api/audio/apps").json()["detail"] == "该设备不支持分应用音量"
    engine.platform = "macos"
    assert api.get("/api/audio/apps").status_code == 409


class Volume:
    def __init__(self, percent, muted):
        self.percent, self.muted = percent / 100, muted

    def GetMasterVolume(self):
        return self.percent

    def SetMasterVolume(self, percent, context):
        self.percent = percent

    def GetMute(self):
        return self.muted

    def SetMute(self, muted, context):
        self.muted = muted


def test_wasapi_multiple_sessions_per_exe():
    def session(name, state, percent):
        return SimpleNamespace(Process=SimpleNamespace(name=lambda: name), DisplayName="", State=state,
                               SimpleAudioVolume=Volume(percent, False))
    sessions = [session("Player.EXE", 1, 90), session("player.exe", 0, 25),
                session("old.exe", 2, 0), SimpleNamespace(Process=None)]
    get = controls_windows._group_sessions
    assert get(sessions)["sessions"] == [{**SESSION, "name": "player", "percent": 90}]
    assert get(sessions, "player.exe", step=50)["percent"] == 100
    assert get(sessions, "player.exe", toggle=True)["muted"]
    assert sessions[1].SimpleAudioVolume.GetMasterVolume() == 1
    assert sessions[1].SimpleAudioVolume.GetMute() == 1
    with pytest.raises(HTTPException, match="该应用当前没有播放音频"):
        get(sessions, "gone.exe", percent=50)


@pytest.mark.parametrize("field, expected, wanted, getter, setter, readings", [
    ("percent", 40, 50, "GetMasterVolume", "SetMasterVolume", [.4, .45]),
    ("muted", False, True, "GetMute", "SetMute", [0, 1]),
])
def test_scene_app_audio_rechecks_matched_stream(field, expected, wanted, getter, setter, readings):
    from unittest.mock import Mock

    volume = Mock()
    volume.GetMasterVolume.return_value = .4
    volume.GetMute.return_value = 0
    getattr(volume, getter).side_effect = readings
    stream = SimpleNamespace(Process=SimpleNamespace(name=lambda: "player.exe"), DisplayName="", State=1,
                             InstanceIdentifier="stream", SimpleAudioVolume=volume)
    assert controls_windows._group_sessions([stream], "player.exe", stream="stream",
                                            expected=expected, **{field: wanted}) is None
    getattr(volume, setter).assert_not_called()


def test_wmi_only_uses_selected_instance_and_applies_relative_steps(monkeypatch):
    level = [40, 95]
    def driver(change):
        if change:
            level[int(change["instance"])] = change["percent"]
            return
        return [{"instance": str(i), "percent": item} for i, item in enumerate(level)]
    monkeypatch.setattr(brightness_windows, "_wmi", driver)
    monkeypatch.setattr(brightness_windows, "_ddc", lambda *args: [])
    result = brightness_windows.brightness(Brightness(display="all", mode="step", value=10))
    assert [r["percent"] for r in result["displays"]] == [50, 100]
    key = result["displays"][0]["id"]
    brightness_windows.brightness(Brightness(display=key, mode="set", value=0))
    assert level == [0, 100]
    with pytest.raises(brightness_windows.BrightnessError):
        brightness_windows.brightness(Brightness(display="missing", mode="set", value=50))


def test_vendor_errors_degrade_capabilities_independently(monkeypatch):
    fail = Mock(side_effect=OSError("probe failed"))
    monkeypatch.setattr(brightness_windows, "brightness", fail)
    monkeypatch.setattr(controls_windows, "appearance_writable", lambda: True)
    monkeypatch.setattr(controls_windows, "desktop_available", lambda: False)
    monkeypatch.setattr(controls_windows, "app_audio", fail)
    assert native_control.windows_capabilities() == ["appearance_toggle"]
    monkeypatch.setattr(controls_windows, "appearance", fail)
    assert native_control.windows_state() == {"appearance": None, "dnd": None}


def test_remote_capability_gate_and_windows_dnd(engine):
    async def verify():
        with pytest.raises(HTTPException, match="该设备不支持切换勿扰模式"):
            await native_control.execute(engine, "dnd", Dnd(mode="on"), "mac")
        with pytest.raises(HTTPException, match="该设备不支持切换勿扰模式"):
            await native_control.execute(engine, "dnd", Dnd(mode="toggle"), "hub")
        engine.remote.assert_not_awaited()
        engine.remote.return_value = True
        assert await native_control.execute(engine, "appearance", Appearance(mode="dark"), "mac") == {"value": True}
    asyncio.run(verify())


def test_folder_allowlist_rechecked_at_execution(monkeypatch, tmp_path):
    start = Mock()
    monkeypatch.setattr(controls_windows.os, "startfile", start, raising=False)
    controls_windows.open_folder("custom:project", {"project": tmp_path})
    start.assert_called_once_with(str(tmp_path))
    for allowlist, message in (
        ({}, "找不到该文件夹"),
        ({"project": "relative"}, "文件夹不可用"),
        ({"project": tmp_path / "removed"}, "文件夹不可用"),
    ):
        with pytest.raises(HTTPException, match=message):
            controls_windows.open_folder("custom:project", allowlist)
    assert start.call_count == 1
