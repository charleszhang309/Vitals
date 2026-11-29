import json
import plistlib
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from backend.native_control import native_control_router
from mac_agent import mac_desktop


def test_appearance_pref_is_passive_and_missing_style_is_light(monkeypatch):
    run = Mock(side_effect=[
        plistlib.dumps({"AppleInterfaceStyle": "Dark"}).decode(),
        plistlib.dumps({}).decode(),
        OSError("unavailable"),
    ])
    monkeypatch.setattr(mac_desktop, "native", run)
    assert [mac_desktop.read_appearance() for _ in range(3)] == ["dark", "light", None]
    run.assert_called_with("/usr/bin/defaults", "export", "-g", "-", timeout=1)


def test_appearance_uses_fixed_script_and_surfaces_automation_denial(monkeypatch):
    apple = Mock(side_effect=["true\n", RuntimeError("not authorized (-1743)")])
    monkeypatch.setattr(mac_desktop, "apple", apple)
    assert mac_desktop.change_appearance("toggle") == "dark"
    apple.assert_called_once_with(mac_desktop.APPEARANCE_SCRIPTS["toggle"])
    with pytest.raises(RuntimeError, match="自动化"):
        mac_desktop.change_appearance("light")
    with pytest.raises(ValueError, match="外观模式无效"):
        mac_desktop.change_appearance("dark; anything")
    assert apple.call_count == 2


@pytest.mark.parametrize(("records", "expected"), [
    ([], False), ([{"assertionDetails": {"assertionDetailsModeIdentifier": mac_desktop.DND_MODE}}], True),
    ([{"assertionDetails": {"assertionDetailsModeIdentifier": "com.apple.focus.work"}}], False),
    ([{"unexpected": True}], None),
])
def test_dnd_focus_assertions(tmp_path, monkeypatch, records, expected):
    monkeypatch.setattr(mac_desktop.Path, "home", lambda: tmp_path)
    path = tmp_path / "Library/DoNotDisturb/DB/Assertions.json"
    path.parent.mkdir(parents=True)
    assert mac_desktop.read_dnd() is None
    path.write_text(json.dumps({"data": [{"storeAssertionRecords": records}]}))
    assert mac_desktop.read_dnd() is expected


def test_dnd_requires_local_configuration_and_respects_requested_state(monkeypatch):
    native = Mock()
    read = Mock(return_value=False)
    monkeypatch.setattr(mac_desktop, "native", native)
    monkeypatch.setattr(mac_desktop, "read_dnd", read)
    with pytest.raises(RuntimeError, match="配置"):
        mac_desktop.change_dnd("toggle", None)
    assert mac_desktop.change_dnd("off", "Toggle Focus") is False
    native.assert_not_called()
    read.side_effect = [False, True]
    assert mac_desktop.change_dnd("on", "Toggle Focus") is True
    native.assert_called_once_with("/usr/bin/shortcuts", "run", "Toggle Focus", timeout=4)
    read.side_effect = None
    read.return_value = None
    with pytest.raises(RuntimeError, match="无法读取当前"):
        mac_desktop.change_dnd("off", "Toggle Focus")
    assert native.call_count == 1


def test_controls_config_contains_only_local_shortcut_and_folder_ids(tmp_path, monkeypatch):
    monkeypatch.setattr(mac_desktop.Path, "home", lambda: tmp_path)
    assert mac_desktop.local_options() == {}
    path = tmp_path / "Library/Application Support/org.vitals.desktop/macos-controls.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        "dnd_shortcut": "Toggle Focus",
        "deck": {"folders": [{"id": "projects", "path": "/a"}, {"id": "../b", "path": "/b"}]},
    }))
    opts = mac_desktop.local_options()
    assert mac_desktop.configured_shortcut(opts) == "Toggle Focus"
    assert mac_desktop.configured_folders(opts) == {"projects": "/a"}
    assert mac_desktop.configured_shortcut({"dnd_shortcut": "--help"}) is None


def test_mac_hub_brightness_routes_preserve_display_shape(monkeypatch):
    from mac_agent import native_mac

    displays = {"displays": [{"id": "panel", "name": "内置显示器", "kind": "internal", "percent": 40}]}
    execute = Mock(return_value=displays)
    monkeypatch.setattr(native_mac, "execute", execute)
    app = FastAPI()
    app.include_router(native_control_router(SimpleNamespace(platform="macos", target=lambda _: ("macos", None))))
    with TestClient(app) as client:
        assert client.get("/api/display/brightness").json() == displays
        execute.assert_called_with("brightness_get", {}, folders=None)
        assert client.post("/api/display/brightness", json={"display": "panel", "percent": 40}).json() == displays
        execute.assert_called_with("brightness", {"display": "panel", "mode": "set", "value": 40}, folders=None)
