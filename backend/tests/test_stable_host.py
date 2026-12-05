from types import SimpleNamespace
import sys
import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

import build_source_frontend as launcher
from backend import control, host_session as host
from backend.agents import AgentRegistry, EnrollmentRequest
from backend.config import Settings
from backend.main import create_app
from backend.monitor import Rules
from backend.scratchpad import Scratchpad
from backend.tests.hostauth import host_client


def test_port_proofs_and_single_use_download_grants():
    app = FastAPI()
    app.include_router(host.host_router())

    @app.get("/identity")
    def identity(request: Request):
        return host.is_host(request)

    @app.get("/download")
    def download(request: Request):
        return host.permits_backup_download(request)

    first, second = [host_client(app, base_url=f"http://127.0.0.1:{port}") for port in (3993, 3994)]
    first.cookies.update(second.cookies)
    second.cookies.update(first.cookies)
    assert first.get("/identity").json() and second.get("/identity").json()
    proof = first.headers.pop(host.PROOF_HEADER)
    assert not first.get("/identity").json()
    assert not first.get("/identity", headers={host.PROOF_HEADER: second.headers[host.PROOF_HEADER]}).json()
    assert first.post("/api/host/backup-ticket").status_code == 403
    ticket = first.post("/api/host/backup-ticket", headers={host.PROOF_HEADER: proof}).json()
    assert not second.get("/download", params=ticket).json()
    assert first.get("/download", params=ticket).json()
    assert not first.get("/download", params=ticket).json()


def test_private_publication_falls_back_to_running_hub_port(tmp_path, caplog, monkeypatch):
    data, discovery = tmp_path / "custom-volume", tmp_path / "user" / "3994"
    real = host.publish_secret

    def publish(path, secret):
        if path == data:
            raise PermissionError("volume lacks persistent ACLs (FAT/exFAT)")
        real(path, secret)

    monkeypatch.setattr(host, "publish_secret", publish)
    monkeypatch.setenv("VITALS_HOST_SECRET", "managed-secret")
    sessions = host.startup_sessions("127.0.0.1", 3994, data, discovery)
    assert sessions.authenticates((discovery / "host.secret").read_text())
    assert not (data / "host.secret").exists()
    assert "persistent ACLs" in caplog.text and "managed-secret" not in caplog.text


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 volume flags")
def test_no_secret_handle_is_opened_on_volume_without_acls(tmp_path, monkeypatch):
    from backend import host_secret_windows as writer
    kernel = Mock()
    monkeypatch.setattr(writer.ct, "WinDLL", lambda *args, **kwargs: kernel)
    with pytest.raises(PermissionError, match="persistent ACLs"):
        writer.create_private_file(tmp_path / "stage")
    kernel.CreateFileW.assert_not_called()
    assert not list(tmp_path.iterdir())


def test_source_launcher_detects_old_index_changes_deletions_and_failed_build(tmp_path, monkeypatch):
    frontend, output = tmp_path / "frontend", tmp_path / "backend/static"
    (frontend / "src").mkdir(parents=True)
    output.mkdir(parents=True)
    for name in ("index.html", "package.json", "package-lock.json", "vite.config.js", "src/page.js"):
        (frontend / name).write_text(name)
    (output / "index.html").write_text('<script src="/assets.js"></script>')
    (output / "assets.js").touch()
    monkeypatch.setattr(launcher.shutil, "which", lambda _: "npm.cmd")
    run = Mock()
    monkeypatch.setattr(launcher.subprocess, "run", run)
    launcher.ensure_dashboard(tmp_path)
    launcher.ensure_dashboard(tmp_path)
    assert [call.args[0] for call in run.call_args_list] == [["npm.cmd", "ci"], ["npm.cmd", "run", "build"]]
    (output / "assets.js").unlink()
    with pytest.raises(ValueError, match="Missing frontend entry asset"):
        launcher.ensure_dashboard(tmp_path)
    (output / "assets.js").touch()
    (frontend / "src/page.js").unlink()
    run.side_effect = OSError("build failed")
    with pytest.raises(OSError):
        launcher.ensure_dashboard(tmp_path)
    run.side_effect = None
    launcher.ensure_dashboard(tmp_path)
    assert run.call_count == 7


def test_shared_overlay_checks_the_initiating_session_and_configured_plan(tmp_path, monkeypatch):
    from backend.deck import Action
    from backend.deck_actions import DeckActions

    settings = Settings(power_modes={}, ai={"enabled": True, "api_key": "fixture", "model": "fixture"})
    monkeypatch.setattr("backend.main.host_identity", lambda: {"platform": "windows", "name": "fixture"})
    app = create_app(settings, tmp_path)
    guid = "381b4222-f694-41f0-9685-ff5bb260df2e"
    monkeypatch.setattr(control, "power_plans", lambda: [{"guid": guid, "name": "Balanced", "active": True}])
    setter = Mock()
    monkeypatch.setattr(control, "overlay_state", lambda: ({"active": None, "supported": True}, setter))
    apply = Mock()
    monkeypatch.setattr(control, "set_power_overlay", apply)
    remote = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 51000))
    payload = {"mode": "balanced"}
    assert remote.post("/api/control/power", json=payload).json() == host.HOST_ONLY
    assert remote.post("/api/ai/command", json={"command": "balanced"}).json() == host.HOST_ONLY
    actions = DeckActions(settings, None, "windows", None, control.PowerControl(settings), None, None)
    with pytest.raises(host.HostOnly):
        asyncio.run(actions.invoke(Action(id="power", params=payload), "hub", None))
    apply.assert_not_called()
    paired = host_client(app)
    assert paired.post("/api/control/power", json=payload).json()["via"] == "overlay"
    settings.power_modes.update(Settings().power_modes)
    assert remote.post("/api/control/power", json=payload).json()["via"] == "overlay"
    assert remote.post("/api/control/power", json={"mode": "silent"}).status_code == 403
    assert apply.call_count == 2


@pytest.mark.parametrize("platform", ["macos", "windows"])
def test_unconfigured_overlay_requires_host_before_capability(tmp_path, monkeypatch, platform):
    monkeypatch.setattr("backend.main.host_identity", lambda: {"platform": platform, "name": "fixture"})
    monkeypatch.setattr(control, "power_plans", Mock(side_effect=AssertionError("unexpected plan lookup")))
    app = create_app(Settings(power_modes={}), tmp_path)
    remote = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 51000))
    response = remote.post("/api/control/power", json={"mode": "balanced"})
    assert response.status_code == 403 and response.json() == host.HOST_ONLY
    if platform == "macos":
        assert host_client(app).post("/api/control/power", json={"mode": "balanced"}).status_code == 409


def test_ambient_and_history_expose_only_everyday_data(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from backend.inventory_models import Peripherals
    monkeypatch.setattr("backend.main.NativeInventory.peripherals", AsyncMock(
        return_value=Peripherals(devices=[], updated_at=datetime.now(timezone.utc))))
    store = Scratchpad(tmp_path)
    store.initialize()
    settings = Settings(alerts={"peripheral_battery_percent": 24, "temperature_seconds": 0})
    app = create_app(settings, tmp_path)
    app.state.monitor = SimpleNamespace(latest={"battery": {"percent": 23}})
    remote = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 51000))
    assert remote.get("/api/alerts/settings").json() == host.HOST_ONLY
    assert remote.get("/api/alerts").json() == {"items": []}
    ambient = remote.get("/api/alerts/ambient").json()
    assert set(ambient) == {"low", "devices", "updated_at"} and ambient["low"] == ["host"]
    assert host_client(app).get("/api/alerts/settings").json()["peripheral_battery_percent"] == 24
    rules = Rules(settings)
    sample = {"cpu": {"usage_percent": 1}, "timestamp": "now", "disks": [], "gpus": []}
    for now in (1, 2):
        rules.evaluate(sample, {"cpu": 100}, now, include_active=True)
        assert [alert["type"] for alert in sample["active_alerts"]] == ["cpu_temperature"]
    rules.evaluate(sample, {}, 3, include_active=True)
    assert sample["active_alerts"] == []


def test_revoked_history_uses_primary_key_and_never_grows_active_indexes(tmp_path):
    store = Scratchpad(tmp_path)
    store.initialize()
    registry = AgentRegistry(store.connect)
    registry.restore_profiles()
    payload = EnrollmentRequest(kind="agent", name="Studio")
    for index in range(40):
        key = f"retired-{index}"
        registry.enroll(key, payload)
        registry.revoke(key)
    registry.enroll("live", payload)
    registry = AgentRegistry(store.connect)
    registry.restore_profiles()
    with store.connect() as db:
        plan = db.execute("EXPLAIN QUERY PLAN SELECT 1 FROM agent_profiles WHERE device_id=? "
                          "AND device_kind IS NOT NULL AND device_token_hash IS NULL", ("retired-1",)).fetchone()
        assert "SEARCH" in plan[3] and "INDEX" in plan[3]
    assert list(registry.enrollments) == ["live"] and len(registry.agent_hashes) == 1
    assert registry.is_revoked("retired-39") and not registry.is_revoked("new")
    assert registry.recipients() == [{"device_id": "live", "name": "Studio"}]


def test_running_source_hub_publishes_its_live_secret_for_external_desktop(tmp_path, monkeypatch):
    from backend.tests.host_handshake import request_code
    from contextlib import nullcontext

    data = tmp_path / "non-default-source-directory"
    root = tmp_path / "account"
    monkeypatch.setattr("backend.main.pairing_directory", lambda port: root / str(port))
    monkeypatch.setattr("backend.main.audio_session", nullcontext)
    app = create_app(Settings(port=4193), data, config_path=tmp_path / "settings.json", publish_desktop_pairing=True)

    async def attach():
        async with app.router.lifespan_context(app):
            secret = (root / "4193/host.secret").read_text()
            external = TestClient(app, base_url="http://127.0.0.1:4193", client=("127.0.0.1", 51000))
            assert request_code(external, secret).status_code == 200
            assert (data / "host.secret").read_text() == secret
    asyncio.run(attach())


def test_computed_temperature_status_tracks_packages_recovery_and_rule_changes():
    settings = Settings(alerts={"temperature_seconds": 15})
    rules = Rules(settings)
    def tick(now, temperatures):
        current = {"cpu": {"usage_percent": 0}, "timestamp": "now", "gpus": [], "disks": []}
        rules.evaluate(current, temperatures, now, include_active=True)
        return [item["type"] for item in current["active_alerts"]]
    for now, device in [(0, "a"), (5, "b"), (10, "a"), (15, "b")]:
        assert tick(now, {device: 95}) == []
    assert tick(20, {"b": 95}) == tick(25, {"b": 95}) == []
    assert tick(30, {"b": 95}) == ["cpu_temperature"]
    assert tick(35, {"a": 95}) == []
    rules.set_alerts(settings.alerts.model_copy(update={"cpu_temperature_c": 94}))
    assert tick(40, {"a": 95}) == tick(45, {"a": 95}) == tick(50, {"a": 95}) == []
    assert tick(55, {"a": 95}) == ["cpu_temperature"]


def test_agent_battery_labels_travel_with_the_existing_device_list(tmp_path):
    settings = Settings(agents={"token": "legacy"}, alerts={"peripheral_battery_percent": 40})
    app = create_app(settings, tmp_path)
    client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 51000))
    snapshot = {"name": "Studio", "os": "macos", "timestamp": "2026-12-04T00:00:00Z",
                "battery": {"percent": 39, "charging": False}}
    Scratchpad(tmp_path).initialize()
    token = client.post("/api/agents/studio/enroll", json={"kind": "agent", "name": "Studio"},
                        headers={"Authorization": "Bearer legacy"}).raise_for_status().json()["device_token"]
    client.post("/api/agents/studio/heartbeat", json=snapshot, headers={"Authorization": "Bearer " + token}).raise_for_status()
    assert client.get("/api/agents").json()["devices"][0]["snapshot"]["low_batteries"] == ["host"]
