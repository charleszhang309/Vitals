import asyncio
from datetime import datetime, timezone
from time import monotonic
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

from fastapi import HTTPException
import pytest

from backend import control, setup_api
from backend.agents import (
    AgentRegistry, ButtonCommand, CommandResult, EnrollmentRequest, Heartbeat, ReadSceneCommand, SceneDispatch,
    ScratchpadClipboardCommand,
)
from backend.backup_database import retain_local_plugin_settings
from backend.config import Settings
from backend.native_inventory import NativeInventory
from backend.scratchpad import Scratchpad
from backend.tests.test_beta6_devices import SHARED, SNAPSHOT, bearer, enroll, hub


@pytest.fixture
def store(tmp_path):
    store = Scratchpad(tmp_path / "live")
    store.initialize()
    return store


def test_restore_twice_preserves_local_legacy_identity_without_snapshot(tmp_path, store):
    with store.connect() as db:
        AgentRegistry.migrate_enrollment(db)
        db.execute("INSERT INTO agent_profiles(device_id,legacy_agent) VALUES('legacy',1)")
    for name in ("first", "second"):
        incoming = Scratchpad(tmp_path / name)
        incoming.initialize()
        retain_local_plugin_settings(store.database, incoming.database)
        store = incoming
    registry = AgentRegistry(store.connect)
    registry.restore_profiles(adopt_legacy=False)
    assert registry.legacy_ids == {"legacy"}


def test_missing_stale_revoked_and_capacity_contracts(store, monkeypatch):
    client = hub(store)
    path = "/api/agents/mac"
    unknown = client.post(path + "/heartbeat", json=SNAPSHOT, headers=bearer("lost-token"))
    assert unknown.status_code == 401 and unknown.headers["X-Vitals-Pairing"] == "device_not_enrolled"
    monkeypatch.setattr("backend.agents.MAX_DEVICES", 1)
    first = enroll(client, "mac")
    owner = enroll(client, "mac", headers=bearer(first))
    stale = client.post(path + "/heartbeat", json=SNAPSHOT, headers=bearer(first))
    assert stale.status_code == 401 and "X-Vitals-Pairing" not in stale.headers
    denied = client.post(path + "/enroll", json={"kind": "agent", "name": "Mac"}, headers=SHARED)
    assert denied.status_code == 401 and denied.json()["code"] == "device_token_required"
    full = client.post("/api/agents/new/enroll", json={"kind": "agent", "name": "New"}, headers=SHARED)
    assert full.status_code == 409 and set(full.json()) == {"detail"}
    from backend.tests.hostauth import pair_client
    pair_client(client.app, client)
    assert client.delete(path + "/token").status_code == 204
    revoked = client.post(path + "/heartbeat", json=SNAPSHOT, headers=bearer(owner))
    assert revoked.status_code == 403 and revoked.headers["X-Vitals-Pairing"] == "device_revoked"


@pytest.mark.parametrize("replacement", ["owner", "administrator", "revocation"])
def test_rotation_retains_only_owner_receipts_and_invalidates_icon_transfer(store, replacement):
    registry = AgentRegistry(store.connect)
    registry.restore_profiles()
    profile = EnrollmentRequest(kind="agent", name="Studio")
    registry.enroll("studio", profile)
    previous = registry.enrollments["studio"].token_hash
    heartbeat = Heartbeat(name="Studio", os="macos", timestamp=datetime.now(timezone.utc),
                          capabilities=["apps", "clipboard", "scene_control_v2", "scene_commands_v1"])
    registry.heartbeat("studio", heartbeat, token_hash=previous)
    inventory = NativeInventory("test", registry)
    icon_id = uuid4()
    inventory.store("studio", [{"id": "test1234", "name": "Test", "running": False}], None,
                    registry.devices["studio"], command=icon_id, phase="apps")
    inventory.pending_icons("studio", icon_id)
    button = ButtonCommand(action="lock")
    delivered = UUID(registry.enqueue("studio", button)["id"])
    clipboard = UUID(registry.enqueue("studio", ScratchpadClipboardCommand(payload={"kind": "image", "item_id": 1}))["id"])
    scene = UUID(registry.enqueue("studio", ReadSceneCommand(payload={"field": "percent"}),
                                 scene=SceneDispatch(registry.scene_epoch, 1, monotonic() + 30))["id"])
    registry.heartbeat("studio", heartbeat, token_hash=previous)
    queued = UUID(registry.enqueue("studio", button)["id"])
    async def check():
        received = asyncio.get_running_loop().create_future()
        registry.finish_scene_wait("studio", scene, received.set_result)
        if replacement == "revocation":
            registry.revoke("studio")
        registry.enroll("studio", profile, previous if replacement == "owner" else None, host=replacement != "owner")
        current = registry.enrollments["studio"].token_hash
        assert registry.heartbeat("studio", heartbeat, token_hash=current)["commands"] == []
        with pytest.raises(HTTPException):
            inventory.pending_icons("studio", icon_id)
        result = CommandResult(ok=False)
        for command, token in ((delivered, previous), (queued, current)):
            with pytest.raises(HTTPException):
                registry.result("studio", command, result, token_hash=token)
        for command in (delivered, scene):
            if replacement == "owner":
                registry.result("studio", command, result, token_hash=current)
            else:
                with pytest.raises(HTTPException) as rejected:
                    registry.result("studio", command, result, token_hash=current)
                assert rejected.value.status_code == 404
        if replacement == "owner":
            assert not registry.require_delivery("studio", clipboard, "clipboard_set")
            registry.result("studio", clipboard, result, token_hash=current)
            assert await asyncio.wait_for(received, 1) == result
    asyncio.run(check())


def test_rotation_releases_remote_screenshot_slot(store):
    import httpx
    app = hub(store).app
    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            mac = "/api/agents/studio"
            payload = {"kind": "agent", "name": "Studio"}
            token = (await client.post(mac + "/enroll", headers=SHARED, json=payload)).json()["device_token"]
            headers = bearer(token)
            snapshot = {**SNAPSHOT, "capabilities": ["screenshot"]}
            await client.post(mac + "/heartbeat", headers=headers, json=snapshot)
            pending = asyncio.create_task(client.post("/api/control/screenshot/studio"))
            while not (await client.post(mac + "/heartbeat", headers=headers, json=snapshot)).json()["commands"]:
                await asyncio.sleep(0)
            await client.post(mac + "/enroll", headers=headers, json=payload)
            assert (await pending).status_code == 404
            assert (await client.post("/api/control/screenshot/missing")).status_code == 404
    asyncio.run(asyncio.wait_for(check(), 2))


def test_serve_status_checks_configured_upstream(tmp_path, monkeypatch):
    from backend.main import create_app
    from backend.tests.hostauth import host_client
    state = {"serve_enabled": True, "https_url": "https://hub.test.ts.net/", "error": None, "_upstream": "localhost"}
    monkeypatch.setattr(setup_api, "tailscale_status", lambda *_: (None, dict(state)))
    monkeypatch.setattr(setup_api, "tailscale_candidates", lambda: ())
    proof = AsyncMock(return_value=False)
    monkeypatch.setattr(setup_api, "verify_serve_upstream", proof)
    app = create_app(Settings(), tmp_path, config_path=tmp_path / "settings.json")
    client = host_client(app)
    failed = client.get("/api/setup/tailscale").json()
    assert failed["error"] and not failed["serve_enabled"] and failed["https_url"] is None
    assert failed["serve_configured"]
    proof.assert_awaited_once_with(3993, app.state.host_sessions, "localhost")
    proof.return_value = True
    good = client.get("/api/setup/tailscale").json()
    assert good["serve_enabled"] and good["https_url"] and "_upstream" not in good


@pytest.mark.parametrize(("ipv6", "healthy"), [(True, True), (False, False), (None, True)])
def test_localhost_serve_proves_each_listening_family(monkeypatch, ipv6, healthy):
    resolved = [(None, None, None, "", (address, 3993)) for address in ("::1", "127.0.0.1")]
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", AsyncMock(return_value=resolved))
    async def probe(port, sessions, address):
        return ipv6 if address == "::1" else True
    monkeypatch.setattr(setup_api, "probe_serve_address", probe)
    assert asyncio.run(setup_api.verify_serve_upstream(3993, None, "localhost")) is healthy


def test_idle_plan_list_change_updates_mode_and_sensor(tmp_path, monkeypatch):
    guid = "381b4222-f694-41f0-9685-ff5bb260df2e"
    active = Mock(return_value=f"Power Scheme GUID: {guid} (Balanced)")
    monkeypatch.setattr(control, "powercfg", active)
    monkeypatch.setattr(control, "overlay_state", lambda: ({"supported": True, "active": "best_performance"}, None))
    monkeypatch.setattr(control, "power_scheme_revision", Mock(side_effect=[1, 1, 2, 3]))
    single = [{"guid": guid, "name": "Balanced"}]
    plans = Mock(side_effect=[single, single + [{"guid": str(uuid4()), "name": "Other"}], single])
    monkeypatch.setattr(control, "power_plans", plans)
    sensor = tmp_path / "sensor"
    power = control.PowerControl(Settings(), sensor_file=sensor)
    for expected in ("performance", "performance", "balanced", "performance"):
        assert power.active_power()["mode"] == expected
        assert int(sensor.read_text()) == control.FAN_MODE_FLOORS[expected]
    assert plans.call_count == active.call_count == 3


def test_unreadable_plan_registry_uses_one_command_per_sample(tmp_path, monkeypatch):
    guid = "381b4222-f694-41f0-9685-ff5bb260df2e"
    one = f"Power Scheme GUID: {guid} (Balanced) *"
    cfg = Mock(side_effect=[one, one + f"\nPower Scheme GUID: {uuid4()} (Other)", one])
    monkeypatch.setattr(control, "powercfg", cfg)
    monkeypatch.setattr(control, "power_scheme_revision", lambda: None)
    monkeypatch.setattr(control, "overlay_state", lambda: ({"supported": True, "active": "best_performance"}, None))
    sensor = tmp_path / "sensor"
    power = control.PowerControl(Settings(), sensor_file=sensor)
    for expected in ("performance", "balanced", "performance"):
        assert power.active_power()["mode"] == expected
        assert int(sensor.read_text()) == control.FAN_MODE_FLOORS[expected]
    assert [call.args for call in cfg.call_args_list] == [("/list",)] * 3
