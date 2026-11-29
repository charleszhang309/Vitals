from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mac_agent import native_bridge


def test_agent_sync_redacts_oversized_icons_and_validates_launch_id(monkeypatch):
    app = {"name": "Studio", "id": "abcdefgh", "running": True}
    native = Mock()
    native.list_apps.return_value = [app]
    native.app_icon.return_value = bytes(65537)
    monkeypatch.setattr(native_bridge, "adapter", lambda: native)
    client, cfg = Mock(), SimpleNamespace(device_id="mac")
    native_bridge.dispatch("apps_sync", {}, client, cfg, "abc")
    client.post.assert_called_once_with("/api/agents/mac/apps/abc", json={"apps": [app], "icons": {}}, timeout=30)
    with pytest.raises(ValueError, match="应用标识无效"):
        native_bridge.dispatch("app_launch", {"app_id": "/path"}, client, cfg, "abc")
    native_bridge.dispatch("app_launch", {"app_id": app["id"]}, client, cfg, "abc")
    native.launch_app.assert_called_once_with(app["id"])


def test_failed_probes_drop_capabilities_and_keep_heartbeat_alive(monkeypatch):
    def failed():
        raise OSError
    monkeypatch.setattr(native_bridge, "adapter", failed)
    stopped = Mock()
    stopped.is_set.side_effect = [False, True]
    snap = native_bridge.NativeSnapshot()
    snap.collect(stopped)
    assert snap.latest() == {"appearance": None, "capabilities": [], "peripherals": [], "dnd": None}
