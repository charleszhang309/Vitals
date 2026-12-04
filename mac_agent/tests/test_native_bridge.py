from concurrent.futures import ThreadPoolExecutor
import json
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from mac_agent import agent, native_bridge


def test_agent_sync_redacts_oversized_icons_and_validates_launch_id(monkeypatch):
    app = {"name": "Studio", "id": "abcdefgh", "running": True}
    native = Mock()
    native.app_icon.return_value = bytes(65537)
    native.app_catalog.return_value = ([app], native.app_icon)
    monkeypatch.setattr(native_bridge, "adapter", lambda: native)
    client, cfg = Mock(), SimpleNamespace(device_id="mac")
    apps, icon = native_bridge.collect_apps({})
    assert apps == [app]
    native.app_icon.assert_not_called()
    assert native_bridge.collect_app_icons(icon, apps, float("inf")) == {}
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


def test_command_worker_returns_app_lists_while_inventory_is_extracting_icons(tmp_path, monkeypatch):
    collecting, release, launched, uploaded, reported, refreshed, stopped = (Event() for _ in range(7))
    scanning, finish_scan, posting, finish_post, command_during_post = (Event() for _ in range(5))
    app = {"name": "Studio", "id": "abcdefgh", "running": False}

    def catalog():
        scanning.set()
        assert finish_scan.wait(4)
        return [app], icon

    def launch(app_id, **_):
        if app_id == "postwait":
            command_during_post.set()
        else:
            launched.set()

    def icon(_):
        collecting.set()
        if not release.wait(4):
            raise RuntimeError("Icon extraction timed out in the test")
        return b"icon"

    def post(path, **kwargs):
        if path.endswith("/apps/inventory") and kwargs["params"]["phase"] == "apps":
            assert kwargs["json"] == {"apps": [app], "icons": {}}
            assert not collecting.is_set()
            posting.set()
            assert finish_post.wait(4)
        if path.endswith("/apps/refresh"):
            if kwargs["params"]["phase"] == "apps":
                assert kwargs["json"] == {"apps": [app], "icons": {}}
                assert collecting.is_set() and not release.is_set()
                refreshed.set()
            else:
                assert kwargs["json"] == {"apps": [app], "icons": {"abcdefgh": "aWNvbg=="}}
                uploaded.set()
        if path.endswith("/commands/inventory/result"):
            assert kwargs["json"]["ok"] is True
            reported.set()
        return Mock(status_code=204)

    native = Mock(app_catalog=catalog, launch_app=launch)
    monkeypatch.setattr(native_bridge, "adapter", lambda: native)
    client, config = Mock(post=post), SimpleNamespace(device_id="mac")
    inbox = agent.SceneInbox()
    now = agent.scene_now()
    epoch = "a" * 32
    inbox.observe_hub(epoch, 2_000_000_000_000, now, now)
    inbox.put_nowait([{"id": "inventory", "action": "apps_sync", "payload": {}, "apps_upload_version": 1}])
    worker = Thread(target=agent.command_worker, args=(client, config, tmp_path, None, stopped, inbox, None, None, None))
    worker.start()
    try:
        assert scanning.wait(2)
        inbox.put_nowait([{"id": "launch", "action": "app_launch", "payload": {"app_id": app["id"]},
                           "scene_epoch": epoch, "scene_generation": 1, "scene_deadline_ms": 2_000_000_006_000}])
        assert launched.wait(2)
        finish_scan.set()
        assert posting.wait(2)
        inbox.put_nowait([{"id": "launch-again", "action": "app_launch", "payload": {"app_id": "postwait"}}])
        assert command_during_post.wait(2)
        finish_post.set()
        assert collecting.wait(2)
        inbox.put_nowait([{"id": "refresh", "action": "apps_sync", "payload": {}, "apps_upload_version": 1}])
        assert refreshed.wait(2)
        assert reported.wait(2)
        assert not uploaded.is_set()
        release.set()
        assert uploaded.wait(2)
    finally:
        finish_scan.set()
        finish_post.set()
        release.set()
        stopped.set()
        inbox.put_nowait([])
        worker.join(5)
    assert not worker.is_alive()


@pytest.mark.parametrize("version,phases", [(None, ["combined"]), (1, ["apps", "icons"])])
def test_worker_negotiates_upload_and_retries_rate_limits(monkeypatch, version, phases):
    app = {"name": "Studio", "id": "abcdefgh", "running": False}
    monkeypatch.setattr(native_bridge, "collect_apps", lambda _: ([app], lambda _: b"icon"))
    monkeypatch.setattr(native_bridge, "sleep", lambda _: None)
    requests = []

    def handler(request):
        if "/apps/" not in request.url.path:
            return httpx.Response(204)
        phase = request.url.params.get("phase", "combined")
        requests.append((phase, json.loads(request.content)))
        if phase != "apps" and sum(kind == phase for kind, _ in requests) == 1:
            return httpx.Response(429)
        return httpx.Response(204)

    with (httpx.Client(base_url="http://hub", transport=httpx.MockTransport(handler)) as client,
          ThreadPoolExecutor(max_workers=1) as icons, ThreadPoolExecutor(max_workers=1) as inventory):
        sync = agent.AppSyncWorker(inventory, icons)
        command = {"id": "inventory", "payload": {}}
        if version:
            command["apps_upload_version"] = version
        sync.submit(client, SimpleNamespace(device_id="mac"), command)
    assert [phase for phase, _ in requests] == [*phases, phases[-1]]
    assert requests[-1][1] == {"apps": [app], "icons": {"abcdefgh": "aWNvbg=="}}
    assert not sync.active


def test_worker_signals_failed_icon_upload_and_accepts_later_jobs(monkeypatch):
    app = {"name": "Studio", "id": "abcdefgh", "running": False}
    payloads = []
    failed = Event()

    def icon(_):
        raise AttributeError("unexpected extraction failure")

    monkeypatch.setattr(native_bridge, "collect_apps", Mock(side_effect=[([app], icon), ([], None)]))

    def post(route, **kwargs):
        payloads.append((route, kwargs.get("params"), kwargs.get("json")))
        if kwargs.get("params") == {"phase": "failed"}:
            failed.set()
        return Mock(status_code=204)

    with ThreadPoolExecutor(max_workers=1) as icons, ThreadPoolExecutor(max_workers=1) as inventory:
        sync = agent.AppSyncWorker(inventory, icons)
        client, config = Mock(post=post), SimpleNamespace(device_id="mac")
        sync.submit(client, config, {"id": "fails", "apps_upload_version": 1})
        assert failed.wait(2)
        sync.submit(client, config, {"id": "retry", "apps_upload_version": 1})
    assert ("/api/agents/mac/apps/fails", {"phase": "failed"}, None) in payloads
    assert ("/api/agents/mac/apps/retry", {"phase": "apps"}, {"apps": [], "icons": {}}) in payloads
    assert not sync.active


def test_worker_coalesces_superseded_icon_jobs(monkeypatch):
    first_started, release = Event(), Event()
    apps = [{"name": "Studio", "id": "abcdefgh"}, {"name": "Music", "id": "ijklmnop"}]
    extracted, uploaded = [], []

    def catalog(revision):
        def icon(app_id):
            extracted.append((revision, app_id))
            if revision == "first" and app_id == "abcdefgh":
                first_started.set()
                assert release.wait(3)
            return b"icon"
        return apps, icon

    def upload(_client, route, phase, _payload, _deadline, **_options):
        uploaded.append((route.rsplit("/", 1)[-1], phase))
        return True

    monkeypatch.setattr(native_bridge, "collect_apps", Mock(side_effect=[catalog(rev) for rev in ("first", "middle", "latest")]))
    monkeypatch.setattr(native_bridge, "upload_inventory", upload)
    with ThreadPoolExecutor(max_workers=1) as icons, ThreadPoolExecutor(max_workers=1) as inventory:
        sync = agent.AppSyncWorker(inventory, icons)
        client, config = Mock(), SimpleNamespace(device_id="mac")
        try:
            sync.submit(client, config, {"id": "first", "apps_upload_version": 1})
            assert first_started.wait(2)
            for revision in ("middle", "latest"):
                sync.submit(client, config, {"id": revision, "apps_upload_version": 1})
            inventory.submit(lambda: None).result(2)
        finally:
            release.set()
    assert extracted == [("first", "abcdefgh"), ("latest", "abcdefgh"), ("latest", "ijklmnop")]
    assert uploaded == [("first", "apps"), ("middle", "apps"), ("latest", "apps"), ("latest", "icons")]
    assert not sync.active


def test_inventory_retry_stops_at_deadline(monkeypatch):
    clock = [10.0]
    monkeypatch.setattr(native_bridge, "monotonic", lambda: clock[0])
    monkeypatch.setattr(native_bridge, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    client = Mock(post=Mock(return_value=Mock(status_code=429)))
    with pytest.raises(TimeoutError):
        native_bridge.upload_inventory(client, "/apps/id", "icons", {}, 11.0)
    assert [call.kwargs["timeout"] for call in client.post.call_args_list] == [1, 0.75, 0.25]
