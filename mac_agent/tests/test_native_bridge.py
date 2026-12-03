from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mac_agent import agent, native_bridge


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


def test_command_worker_launches_while_inventory_is_extracting_icons(tmp_path, monkeypatch):
    collecting, release, launched, uploaded, reported, busy, stopped = (Event() for _ in range(7))
    app = {"name": "Studio", "id": "abcdefgh", "running": False}

    def icon(_):
        collecting.set()
        if not release.wait(4):
            raise RuntimeError("Icon extraction timed out in the test")
        return b"icon"

    def post(path, **kwargs):
        if path.endswith("/apps/inventory"):
            assert kwargs["json"] == {"apps": [app], "icons": {"abcdefgh": "aWNvbg=="}}
            uploaded.set()
        if path.endswith("/commands/inventory/result"):
            assert kwargs["json"]["ok"] is True
            reported.set()
        if path.endswith("/commands/overflow/result"):
            assert kwargs["json"]["ok"] is False
            busy.set()
        return Mock(status_code=204)

    native = Mock(list_apps=lambda: [app], app_icon=icon, launch_app=lambda *_, **__: launched.set())
    monkeypatch.setattr(native_bridge, "adapter", lambda: native)
    client, config = Mock(post=post), SimpleNamespace(device_id="mac")
    inbox = agent.SceneInbox()
    now = agent.scene_now()
    epoch = "a" * 32
    inbox.observe_hub(epoch, 2_000_000_000_000, now, now)
    inbox.put_nowait([{"id": "inventory", "action": "apps_sync", "payload": {}}])
    worker = Thread(target=agent.command_worker, args=(client, config, tmp_path, None, stopped, inbox, None, None, None))
    worker.start()
    try:
        assert collecting.wait(2)
        inbox.put_nowait([{"id": "launch", "action": "app_launch", "payload": {"app_id": app["id"]},
                           "scene_epoch": epoch, "scene_generation": 1, "scene_deadline_ms": 2_000_000_006_000},
                          {"id": "overflow", "action": "apps_sync", "payload": {}}])
        assert launched.wait(2)
        assert busy.wait(2)
        assert not uploaded.is_set()
        release.set()
        assert uploaded.wait(2)
        assert reported.wait(2)
    finally:
        release.set()
        stopped.set()
        inbox.put_nowait([])
        worker.join(5)
    assert not worker.is_alive()
