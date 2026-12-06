import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import httpx
import pytest
from fastapi import HTTPException

from backend import backup, config, control, deck_webhooks, host_session, main, setup_api
from backend.agents import AgentRegistry, EnrollmentRequest, Heartbeat, ScreenshotCommand
from backend.alert_context import alert_context
from backend.backup import Backups
from backend.monitor import AlertEvent
from backend.scratchpad import Scratchpad
from desktop.scripts.check_frontend import verify_release


def test_ingress_checks_socket_and_private_serve_for_http_and_websocket(monkeypatch):
    state = {"logged_in": True, "ip_addresses": ["100.64.1.1"], "dns_name": "hub.test.ts.net",
             "serve_enabled": True}
    monkeypatch.setattr(main, "tailscale_candidates", lambda: ())
    monkeypatch.setattr(main, "tailscale_status", lambda *_: (None, state))
    async def check():
        destination = AsyncMock()
        guard = main.PrivateNetwork(destination)
        proxy = [(b"host", b"hub.test.ts.net"), (b"x-forwarded-proto", b"https")]
        for proto in ("http", "websocket"):
            for peer, local, headers, expected in [
                ("100.64.1.2", "100.64.1.1", [(b"host", b"100.64.1.1")], True),
                ("100.64.1.2", "192.168.1.1", [(b"host", b"100.64.1.1")], False),
                ("100.64.1.2", "100.64.1.3", [(b"host", b"100.64.1.1")], False),
                ("127.0.0.1", "127.0.0.1", proxy + [(b"x-forwarded-for", b"100.64.1.2")], True),
                ("127.0.0.1", "127.0.0.1", proxy + [(b"x-forwarded-for", b"203.0.113.1")], False),
                ("127.0.0.1", "127.0.0.1", proxy + [(b"x-forwarded-for", b"100.64.1.2"),
                                                    (b"tailscale-funnel-request", b"?1")], False),
                ("127.0.0.1", "127.0.0.1", proxy, False),
                ("127.0.0.1", "127.0.0.1", [(b"host", b"hub.test.ts.net")], False),
                ("127.0.0.1", "127.0.0.1", [(b"host", b"127.0.0.1:3993")], True),
            ]:
                destination.reset_mock()
                await guard({"type": proto, "method": "GET", "path": "/", "headers": headers,
                             "client": (peer, 123), "server": (local, 3993)}, AsyncMock(), AsyncMock())
                assert bool(destination.await_count) == expected
    asyncio.run(check())


def test_restart_after_publish_replays_security_merge(tmp_path, monkeypatch):
    data = tmp_path / "live"
    store = Scratchpad(data)
    store.initialize()
    registry = AgentRegistry(store.connect)
    registry.restore_profiles()
    profile = EnrollmentRequest(kind="agent", name="Studio")
    registry.enroll("studio", profile)
    original = registry.enrollments["studio"].token_hash
    registry.enroll("retired", profile)
    registry.revoke("retired")
    backups = Backups(store, data, Lock())
    Scratchpad(backups.pending).initialize()
    (backups.pending / backup.PORTABLE_MARKER).touch()
    move = backup.move_restore_directory

    def interrupt_after_publish(source, destination):
        move(source, destination)
        if source == backups.pending:
            raise SystemExit("interrupted after publish")

    with monkeypatch.context() as patch:
        patch.setattr(backup, "move_restore_directory", interrupt_after_publish)
        with pytest.raises(SystemExit, match="interrupted after publish"), backups.restore_on_startup():
            pytest.fail("served before recovery")
    with backups.restore_on_startup():
        restored = AgentRegistry(store.connect)
        restored.restore_profiles()
        assert restored.is_revoked("retired")
        assert restored.enrollments["studio"].token_hash == original


def test_restore_does_not_adopt_unknown_portable_snapshots(tmp_path):
    store = Scratchpad(tmp_path)
    store.initialize()
    registry = AgentRegistry(store.connect)
    registry.heartbeat("archived", Heartbeat(name="Mac", os="macos", timestamp=datetime.now(timezone.utc)))
    registry.flush_profiles()
    registry.restore_profiles(adopt_legacy=False)
    assert not registry.legacy_ids
    registry.restore_profiles()
    assert not registry.legacy_ids


def test_default_listener_uses_only_verified_addresses(monkeypatch):
    monkeypatch.setattr(main, "running_tailnet", lambda: {"TailscaleIPs": ["100.64.0.7", "192.168.0.7"]})
    factory = Mock()
    from unittest.mock import MagicMock
    factory.return_value = MagicMock()
    monkeypatch.setattr(main.socket, "socket", factory)
    with main.bound_sockets("0.0.0.0", 3993):
        listener = factory.return_value.__enter__.return_value
        assert [call.args[0][0] for call in listener.bind.call_args_list] == ["100.64.0.7", "127.0.0.1"]


def test_host_ticket_routes_require_the_complete_session(tmp_path):
    from fastapi.testclient import TestClient
    from backend.tests.hostauth import HOST_DENIAL
    app = main.create_app(config.Settings(), tmp_path, config_path=tmp_path / "settings.json")
    client = TestClient(app, base_url="http://127.0.0.1:3993", client=("127.0.0.1", 41234))
    for path in ("restart-ticket", "backup-ticket"):
        response = client.post("/api/host/" + path)
        assert response.status_code == 403 and response.json() == HOST_DENIAL


def test_release_tag_must_match_every_component():
    root = Path(__file__).resolve().parents[2]
    verify_release(root, "v3.5.1-beta.2")
    with pytest.raises(ValueError, match="Release tag"):
        verify_release(root, "v3.5.0-beta.6")


def test_invalidation_cancels_transfers_and_marks_offline(tmp_path):
    store = Scratchpad(tmp_path)
    store.initialize()
    registry = AgentRegistry(store.connect)
    registry.restore_profiles()
    profile = EnrollmentRequest(kind="agent", name="Mac")
    registry.enroll("mac", profile)
    token = registry.enrollments["mac"].token_hash
    snapshot = Heartbeat(name="Mac", os="macos", timestamp=datetime.now(timezone.utc), capabilities=["screenshot"])
    registry.heartbeat("mac", snapshot, token_hash=token)
    command = UUID(registry.enqueue("mac", ScreenshotCommand())["id"])
    registry.heartbeat("mac", snapshot, token_hash=token)
    registry.require_screenshot_delivery("mac", command)
    registry.revoke("mac")
    with pytest.raises(HTTPException):
        registry.enqueue("mac", ScreenshotCommand())
    registry.enroll("mac", profile, host=True)
    assert not registry.heartbeat("mac", snapshot, token_hash=registry.enrollments["mac"].token_hash)["commands"]
    publish = Mock()
    with pytest.raises(HTTPException):
        registry.require_screenshot_delivery("mac", command, publish=publish)
    publish.assert_not_called()


@pytest.mark.skipif(config.os.name != "nt", reason="Windows DACL creation")
def test_config_save_aborts_before_serializing_on_acl_failure(tmp_path, monkeypatch):
    from backend import host_secret_windows
    path = tmp_path / "settings.json"
    path.write_text("{}")
    monkeypatch.setattr(host_secret_windows, "create_private_file", Mock(side_effect=PermissionError))
    serializer = Mock()
    monkeypatch.setattr(config.json, "dump", serializer)
    with pytest.raises(PermissionError):
        config.update_settings_file(path, lambda doc, _: doc.update(port=4242))
    serializer.assert_not_called()
    assert path.read_bytes() == b"{}" and not list(tmp_path.glob(".config-*.tmp"))


def test_mac_skips_nonprivate_volume_before_open(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import psutil
    monkeypatch.setattr(host_session.sys, "platform", "darwin")
    volume = SimpleNamespace(mountpoint=tmp_path, fstype="apfs", opts="rw,local,ignore-ownership")
    monkeypatch.setattr(psutil, "disk_partitions", lambda all: [volume])
    with pytest.raises(PermissionError, match="private ownership"):
        host_session.publish_secret(tmp_path, "never-written")
    assert not list(tmp_path.iterdir())
    volume.opts = "rw,local"
    assert host_session.mac_private_volume(tmp_path)


def test_serve_upstream_verifies_this_process(monkeypatch):
    sessions = host_session.HostSessions()
    other = host_session.HostSessions()
    client = httpx.AsyncClient
    def responds(request):
        nonce = json.loads(request.content)["client_nonce"]
        assert request.url.host == "127.0.0.1" and request.url.port == 4242
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps(sessions.challenge(nonce, "loopback")).encode()))
    monkeypatch.setattr(setup_api.httpx, "AsyncClient", lambda **kwargs: client(transport=httpx.MockTransport(responds)))
    assert asyncio.run(setup_api.verify_serve_upstream(4242, sessions))
    assert not asyncio.run(setup_api.verify_serve_upstream(4242, other))


def test_idle_samples_reuse_plan_enumeration(monkeypatch):
    guid = "381b4222-f694-41f0-9685-ff5bb260df2e"
    monkeypatch.setattr(control, "powercfg", lambda *_: f"Power Scheme GUID: {guid} (Balanced)")
    monkeypatch.setattr(control, "overlay_state", lambda: ({"supported": True, "active": "balanced"}, None))
    monkeypatch.setattr(control, "power_scheme_revision", lambda: 1)
    plans = Mock(return_value=[{"guid": guid, "name": "Balanced"}])
    monkeypatch.setattr(control, "power_plans", plans)
    power = control.PowerControl(config.Settings())
    assert power.active_power() == power.active_power()
    plans.assert_called_once()


def test_dns_webhook_settings_on_minimum_asyncio_api(tmp_path, monkeypatch):
    from backend.tests.hostauth import host_client
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"deck": {"webhooks": [{"id": "notify", "name": "Notify",
                                                      "url": "https://hooks.example/"}]}}))
    async def lookup(*args, **kwargs):
        return [(deck_webhooks.socket.AF_INET, 1, 6, "", ("8.8.8.8", 443))]
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", lookup)
    monkeypatch.delattr(asyncio, "timeout", raising=False)
    app = main.create_app(config.load_settings(path), tmp_path / "state", config_path=path)
    client = host_client(app)
    assert client.get("/api/setup/config").status_code == 200
    assert client.patch("/api/setup/config", json={"upload_limit_mib": 35}).status_code == 200


def test_legacy_alert_threshold_is_unknown(tmp_path):
    store = Scratchpad(tmp_path)
    store.initialize()
    event = AlertEvent("gpu_temperature", "GPU", "gpu 90.0 °C", datetime.now(timezone.utc).isoformat(), "gpu")
    store.record_alerts([event], "hub")
    result = alert_context(store, 1, config.Settings())
    assert result["threshold"] is None and not result["historical_threshold"]
