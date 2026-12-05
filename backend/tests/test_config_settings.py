import asyncio
import errno
from hashlib import sha256
import json
import os
import subprocess
import sys
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi.testclient import TestClient
import httpx
import pytest

from backend import config, control, main, notification_test, setup_api
from backend.tests.hostauth import HOST_DENIAL, host_client
from backend.config import Settings, load_settings, update_settings_file
from backend.host_session import PROOF_HEADER
from backend.monitor import Monitor, utc_now


SETUP = "/api/setup/config"
SERVE = "/api/setup/tailscale/serve"
NOTIFICATIONS = "/api/setup/notifications/test"
BARK_TEST = "/api/setup/webhook/test"
LEGACY_TEST = "/api/control/webhook/test"
TASK = "/api/alerts/task"
RATES = "/api/rates/settings"
MODES = "/api/control/power/modes"
SLOTS = "/api/control/power/slots"
BALANCED = "381b4222-f694-41f0-9685-ff5bb260df2e"
CUSTOM = "e32f284b-858e-4df8-8efb-e93f3af90b42"


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.setattr(setup_api, "tailscale_candidates", lambda: ())

    def create(config=None, *, running=None, peer="127.0.0.1"):
        path = tmp_path / "hub-settings.json"
        path.write_text(json.dumps(config or {}), encoding="utf-8")
        running = running if running is not None else load_settings(path)
        app = main.create_app(running, data_dir=tmp_path / "state", config_path=path, tailnet_listeners={peer})
        client = (host_client(app) if peer == "127.0.0.1" else
                  TestClient(app, base_url=f"http://{peer}:3993", client=(peer, 50000)))
        return client, path, running

    return create


@pytest.mark.parametrize(("peer", "headers"), [
    ("100.80.1.2", {"host": "127.0.0.1:3993"}),
    ("192.0.2.4", {"host": "127.0.0.1:3993"}),
    ("127.0.0.1", {"x-forwarded-for": "100.80.1.2"}),
    ("127.0.0.1", {"tailscale-user-login": "test@example.test"}),
    ("127.0.0.1", {"host": "vitals.example.ts.net", "x-forwarded-proto": "https"}),
    ("127.0.0.1", {"origin": "https://other.example"}),
])
def test_new_host_settings_require_the_existing_direct_loopback_boundary(hub, peer, headers):
    client, path, _ = hub(peer=peer)
    original = path.read_bytes()
    response = client.get(SETUP, headers=headers)
    assert response.status_code == 403
    assert response.json() == HOST_DENIAL
    for method, endpoint in [("PATCH", SETUP), ("POST", NOTIFICATIONS), ("POST", BARK_TEST),
                             ("POST", LEGACY_TEST), ("PUT", MODES), ("PUT", SLOTS)]:
        response = client.request(method, endpoint, json={}, headers=headers)
        assert response.status_code == 403 and response.json() == HOST_DENIAL
    assert path.read_bytes() == original


def test_system_info_reports_direct_host_from_the_request(hub, monkeypatch):
    monkeypatch.setattr(main.HostFeatures, "info", AsyncMock(return_value={}))
    client, _, _ = hub()
    info = client.get("/api/system/info").json()
    assert info["direct_host"] is True and info["host_session"] is True
    assert client.get("/api/system/info", headers={"X-Forwarded-Proto": "http"}).status_code == 403
    remote, _, _ = hub(peer="100.80.1.2")
    info = remote.get("/api/system/info").json()
    assert info["direct_host"] is False and info["host_session"] is False


def test_network_restart_reports_the_cli_port_and_preserves_hand_edit_ranges(hub):
    client, path, _ = hub({"host": "localhost", "port": 80, "upload_limit_mib": 5000},
                          running=Settings(host="localhost", port=4242, upload_limit_mib=5000))
    view = client.get(SETUP).json()
    assert (view["host"], view["port"], view["effective_port"], view["upload_limit_mib"]) == ("localhost", 80, 4242, 5000)
    assert view["restart_required"] is True
    assert client.patch(SETUP, json={"port": 4242}).json()["restart_required"] is False
    lowest = client.patch(SETUP, json={"port": 1024, "upload_limit_mib": 1}).json()
    assert lowest["port"] == 1024 and lowest["upload_limit_mib"] == 1
    for host in ("0.0.0.0", "127.0.0.1", "127.0.0.2", "::", "::1"):
        response = client.patch(SETUP, json={"host": host, "upload_limit_mib": 2048, "port": 65535})
        assert response.status_code == 200
        saved = response.json()
        assert saved["local_only"] is setup_api.loopback_ip(host)
        assert (saved["host"], saved["port"], saved["effective_port"], saved["upload_limit_mib"]) == (host, 65535, 4242, 2048)
        assert saved["restart_required"] is True
        assert load_settings(path).host == host


def test_desktop_cli_port_override_can_boot_with_an_invalid_saved_port(tmp_path):
    path = tmp_path / "hub-settings.json"
    path.write_text('{"port":"wrong","host":"::1"}', encoding="utf-8")
    original = path.read_bytes()
    with pytest.raises(ValueError):
        load_settings(path)
    assert load_settings(path, port_override=3993).port == 3993
    assert load_settings(path, port_override=5050).host == "::1"
    assert path.read_bytes() == original
    path.write_text('{"port":3993,"upload_limit_mib":0}', encoding="utf-8")
    with pytest.raises(ValueError):
        load_settings(path, port_override=3993)


@pytest.mark.parametrize("invalid_port", ["wrong", 0, 65536, True])
def test_setup_reports_and_repairs_invalid_saved_port(hub, invalid_port):
    client, path, _ = hub({"port": invalid_port, "agents": {"token": "preserve-me"}},
                          running=Settings(port=4242, agents={"token": "preserve-me"}))
    before = path.read_bytes()
    response = client.get(SETUP)
    assert response.status_code == 200
    view = response.json()
    assert view["port"] == view["effective_port"] == 4242
    assert "端口无效" in view["config_error"]
    assert "preserve-me" not in response.text
    assert client.patch(SETUP, json={"upload_limit_mib": 100}).status_code == 422
    assert path.read_bytes() == before
    repaired = client.patch(SETUP, json={"port": 4242})
    assert repaired.status_code == 200
    assert repaired.json()["config_error"] is None and not repaired.json()["restart_required"]
    assert json.loads(path.read_bytes()) == {"port": 4242, "agents": {"token": "preserve-me"}}


@pytest.mark.parametrize("port", [1719, 1720, 1723, 2049, 3659, 4045, 4190, 5060, 5061, 6000, 6566,
                                  6665, 6666, 6667, 6668, 6669, 6679, 6697, 10080])
def test_setup_rejects_browser_blocked_port(hub, port):
    client, path, _ = hub()
    before = path.read_bytes()
    response = client.patch(SETUP, json={"port": port})
    assert response.status_code == 422
    assert f"浏览器禁止访问端口 {port}" in response.json()["detail"]
    assert path.read_bytes() == before


@pytest.fixture
def serve_cli(monkeypatch):
    dns = "vitals.example.ts.net"
    handlers = {"/": {"Proxy": "http://127.0.0.1:3993"}, "/other": {"Proxy": "http://127.0.0.1:8000"}}
    serve = {"TCP": {"443": {"HTTPS": True}},
             "Web": {f"{dns}:443": {"Handlers": handlers}}, "AllowFunnel": {}}
    updates = []

    def run(exe, *args):
        assert exe == "tailscale"
        assert not config._config_write_lock.locked()
        if args == ("status", "--json"):
            document = {"BackendState": "Running", "Self": {"Online": True, "DNSName": dns + "."}}
        elif args == ("serve", "status", "--json"):
            document = serve
        else:
            assert args[:4] == ("serve", "--bg", "--https=443", "--set-path=/")
            updates.append(args)
            if args[4] == "off":
                del handlers["/"]
            else:
                handlers["/"] = {"Proxy": f"http://127.0.0.1:{args[4]}"}
            document = {}
        return SimpleNamespace(returncode=0, stdout=json.dumps(document))

    monkeypatch.setattr(setup_api, "tailscale_candidates", lambda: ("tailscale",))
    monkeypatch.setattr(setup_api, "run_tailscale", run)
    monkeypatch.setattr(setup_api, "verify_serve_upstream", AsyncMock(return_value=True))
    return handlers, serve, updates


@pytest.mark.parametrize("requested_port", [3993, 4242])
def test_managed_serve_rejects_port_patch_without_saving(hub, serve_cli, requested_port):
    _, _, updates = serve_cli
    client, path, _ = hub()
    before = path.read_bytes()
    response = client.patch(SETUP, json={"port": requested_port, "upload_limit_mib": 100})
    assert response.status_code == 409
    assert response.json() == {
        "detail": "请先关闭 Tailscale Serve，修改端口并重启 Vitals 后再重新开启。",
        "code": "tailscale_serve_enabled",
    }
    assert path.read_bytes() == before and not updates


@pytest.mark.parametrize("host", ["127.0.0.1", "::1"])
def test_managed_serve_blocks_a_local_only_save_until_disabled(hub, serve_cli, host):
    client, path, _ = hub()
    before = path.read_bytes()
    response = client.patch(SETUP, json={"host": host, "upload_limit_mib": 100})
    assert response.status_code == 409
    assert response.json() == {"detail": setup_api.SERVE_HOST_CONFLICT, "code": "tailscale_serve_enabled"}
    assert path.read_bytes() == before
    assert client.post(SERVE, json={"enabled": False}).status_code == 200
    assert client.patch(SETUP, json={"host": host}).json()["restart_required"] is True


@pytest.mark.parametrize("local_only", [False, True])
def test_host_can_remove_unreachable_rule_then_change_port(hub, serve_cli, monkeypatch, local_only):
    handlers, _, updates = serve_cli
    client, _, _ = hub({"host": "127.0.0.1", "local_only": local_only})
    monkeypatch.setattr(setup_api, "verify_serve_upstream", AsyncMock(return_value=False))
    status = client.get("/api/setup/tailscale").json()
    assert status["serve_configured"] and status["error"]
    assert not status["serve_enabled"] and status["https_url"] is None
    assert client.patch(SETUP, json={"port": 4242}).status_code == 409
    assert client.post(SERVE, json={"enabled": False}).status_code == 200
    assert "/" not in handlers and "/other" in handlers and len(updates) == 1
    assert client.patch(SETUP, json={"port": 4242}).status_code == 200


def test_explicit_private_serve_loopback_deployment_can_enable_serve(hub, serve_cli):
    handlers, _, _ = serve_cli
    del handlers["/"]
    client, _, _ = hub({"host": "127.0.0.1", "local_only": False})
    assert client.post(SERVE, json={"enabled": True}).json()["serve_enabled"]


@pytest.mark.parametrize(("saved", "effective"), [("127.0.0.1", "0.0.0.0"), ("::", "::1")])
def test_cannot_enable_serve_with_a_saved_or_effective_loopback_binding(hub, serve_cli, saved, effective):
    handlers, _, updates = serve_cli
    del handlers["/"]
    client, _, _ = hub({"host": saved, "local_only": saved == "127.0.0.1"},
                       running=Settings(host=effective, local_only=effective == "::1"))
    response = client.post(SERVE, json={"enabled": True})
    assert response.status_code == 409
    assert response.json()["detail"] == "仅本机模式下不能开启 Tailscale Serve。"
    assert not updates


@pytest.mark.parametrize("headers", [
    {"X-Forwarded-For": ""}, {"X-Forwarded-Proto": "https"}, {"Forwarded": "proto=https"},
    {"Host": "Vitals.Example.TS.NET.:443"},
])
def test_effective_local_only_hub_rejects_proxy_requests(hub, headers):
    client, _, _ = hub({"host": "0.0.0.0"}, running=Settings(host="::1", local_only=True))
    assert client.get(SETUP).status_code == 200
    response = client.get("/", headers=headers)
    assert response.status_code == 403
    assert response.json()["detail"] == "仅本机模式下不允许通过代理访问。"


@pytest.mark.parametrize(("method", "endpoint", "patch"), [
    ("PATCH", SETUP, {"lhm": {"fan_mapping": {"fan": "cpu"}}}),
    ("PATCH", RATES, {"target_currencies": ["USD", "CNY"]}),
    ("PUT", MODES, {"custom_modes": {"new": {"guid": None}}}),
    ("PUT", SLOTS, {"silent": None, "balanced": BALANCED, "performance": None}),
])
def test_replacement_writes_compare_the_config_bytes_under_the_write_lock(hub, monkeypatch, method, endpoint, patch):
    monkeypatch.setattr(control, "power_plans", lambda: [{"guid": BALANCED}])
    monkeypatch.setattr(control, "overlay_state", lambda: ({"supported": False, "active": None}, None))
    client, path, _ = hub()
    revision = sha256(path.read_bytes()).hexdigest()
    for view in (SETUP, RATES, TASK, MODES, SLOTS, "/api/control/power/plans"):
        assert client.get(view).json()["revision"] == revision

    # A formatting-only edit also changes the revision.
    path.write_bytes(path.read_bytes() + b"\n")
    current = path.read_bytes()
    response = client.request(method, endpoint, json={**patch, "revision": revision})
    assert response.status_code == 409
    assert response.json()["code"] == "config_changed"
    assert path.read_bytes() == current

    fresh = client.get(endpoint).json()["revision"]
    assert fresh == sha256(current).hexdigest()
    saved = client.request(method, endpoint, json={**patch, "revision": fresh})
    assert saved.status_code == 200
    assert saved.json()["revision"] == sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize("foreign_rule", ["wrong_target", "unrelated_mount", "other_listener", "funnel", "tcp"])
def test_unrelated_serve_rules_do_not_block_port_change(hub, serve_cli, foreign_rule):
    handlers, serve, updates = serve_cli
    del handlers["/"]
    if foreign_rule == "wrong_target":
        handlers["/"] = {"Proxy": "http://127.0.0.1:8001"}
    elif foreign_rule == "other_listener":
        serve["TCP"]["8443"] = {"HTTPS": True}
        serve["Web"]["vitals.example.ts.net:8443"] = {"Handlers": {"/": {"Proxy": "http://127.0.0.1:3993"}}}
    elif foreign_rule == "funnel":
        serve["AllowFunnel"]["vitals.example.ts.net:443"] = True
    elif foreign_rule == "tcp":
        serve["Web"].clear()
        serve["TCP"]["443"] = {"TCPForward": "127.0.0.1:8001"}
    client, path, _ = hub()
    response = client.patch(SETUP, json={"port": 4242, "upload_limit_mib": 100})
    assert response.status_code == 200
    assert response.json()["effective_port"] == 3993
    assert json.loads(path.read_bytes()) == {"port": 4242, "upload_limit_mib": 100}
    assert not updates


def test_serve_can_be_reenabled_after_the_listener_restarts(hub, serve_cli):
    handlers, _, updates = serve_cli
    client, _, _ = hub({"port": 4242}, running=Settings(port=3993))
    # Disable must still identify the mount using the effective port when a port edit is pending.
    assert client.post(SERVE, json={"enabled": False}).status_code == 200
    assert client.patch(SETUP, json={"port": 5050}).status_code == 200
    pending = client.post(SERVE, json={"enabled": True})
    assert pending.status_code == 409
    assert pending.json()["detail"] == "端口修改尚未生效，请先重启 Vitals。"
    assert "/" not in handlers

    restarted, _, _ = hub({"port": 5050})
    assert restarted.post(SERVE, json={"enabled": True}).json()["serve_enabled"] is True
    assert updates == [("serve", "--bg", "--https=443", "--set-path=/", target) for target in ("off", "5050")]
    assert handlers["/"]["Proxy"] == "http://127.0.0.1:5050"


def test_obsolete_serve_record_loads_and_is_removed_on_the_next_save(hub, serve_cli):
    handlers, _, updates = serve_cli
    client, path, _ = hub({"port": 4242, "serve_port_change": {
        "old_port": 3993, "new_port": 4242, "dns_name": "vitals.example.ts.net",
    }})
    assert client.get(SETUP).json()["effective_port"] == 4242
    assert client.patch(SETUP, json={"upload_limit_mib": 100}).status_code == 200
    assert json.loads(path.read_bytes()) == {"port": 4242, "upload_limit_mib": 100}
    assert not updates and handlers["/"]["Proxy"] == "http://127.0.0.1:3993"


def test_slow_serve_status_does_not_block_an_unrelated_config_write(hub, monkeypatch):
    client, path, _ = hub()
    started = Event()
    finish = Event()

    def slow_status(*_):
        assert not config._config_write_lock.locked()
        started.set()
        assert finish.wait(5)
        return None, {"serve_enabled": False}

    monkeypatch.setattr(setup_api, "tailscale_status", slow_status)

    async def patch_concurrently():
        transport = httpx.ASGITransport(app=client.app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(
            transport=transport, base_url=client.base_url, cookies=client.cookies,
            headers={PROOF_HEADER: client.headers[PROOF_HEADER]},
        ) as session:
            port_patch = asyncio.create_task(session.patch(SETUP, json={"port": 4242}))
            try:
                assert await asyncio.to_thread(started.wait, 5)
                other_patch = await asyncio.wait_for(session.patch(SETUP, json={"upload_limit_mib": 100}), 2)
                assert other_patch.status_code == 200
                assert not port_patch.done()
            finally:
                finish.set()
            assert (await port_patch).status_code == 200

    asyncio.run(patch_concurrently())
    assert json.loads(path.read_bytes()) == {"port": 4242, "upload_limit_mib": 100}


def test_thread_wait_counts_toward_the_file_lock_deadline(tmp_path, monkeypatch):
    path = tmp_path / "hub-settings.json"
    now = 10.0

    def advance(seconds):
        nonlocal now
        now += seconds

    def acquire_thread(*, timeout):
        assert timeout == 5
        advance(4.75)
        return True

    thread_lock = Mock()
    thread_lock.acquire.side_effect = acquire_thread
    monkeypatch.setattr(config, "_config_write_lock", thread_lock)
    monkeypatch.setattr(config, "monotonic", lambda: now)
    monkeypatch.setattr(config, "sleep", advance)
    contention = Mock(side_effect=BlockingIOError(errno.EAGAIN, "busy"))
    if os.name == "nt":
        import msvcrt

        monkeypatch.setattr(msvcrt, "locking", contention)
    else:
        import fcntl

        monkeypatch.setattr(fcntl, "flock", contention)

    update = Mock()
    with pytest.raises(TimeoutError):
        update_settings_file(path, update)
    assert now == 15.0
    contention.assert_called()
    update.assert_not_called()
    thread_lock.release.assert_called_once_with()


def test_thread_lock_timeout_does_not_attempt_the_file_lock(tmp_path, monkeypatch):
    thread_lock = Mock()
    thread_lock.acquire.return_value = False
    file_lock = Mock()
    monkeypatch.setattr(config, "_config_write_lock", thread_lock)
    monkeypatch.setattr(config, "config_file_lock", file_lock)
    with pytest.raises(TimeoutError):
        update_settings_file(tmp_path / "hub-settings.json", Mock())
    thread_lock.acquire.assert_called_once_with(timeout=5)
    thread_lock.release.assert_not_called()
    file_lock.assert_not_called()


def test_config_writers_serialize_across_processes_and_preserve_both_updates(tmp_path):
    path = tmp_path / "hub-settings.json"
    path.write_text('{"agents":{"token":"old-token"}}', encoding="utf-8")
    waiting = tmp_path / "writer-waiting"
    command = [
        sys.executable, "-c",
        """from pathlib import Path
import sys
from backend.config import config_file_lock, update_settings_file
path, waiting = map(Path, sys.argv[1:])
try:
    with config_file_lock(path, timeout=0.1):
        raise AssertionError("the first writer did not hold the process lock")
except TimeoutError:
    waiting.touch()
update_settings_file(path, lambda document, _: document.update(upload_limit_mib=100))
""",
        str(path), str(waiting),
    ]
    writer = None

    def rotate(document, _):
        nonlocal writer
        writer = subprocess.Popen(command)
        deadline = monotonic() + 5
        while not waiting.exists() and writer.poll() is None and monotonic() < deadline:
            sleep(0.01)
        assert waiting.exists()
        document["agents"]["token"] = "new-token"

    try:
        update_settings_file(path, rotate)
        assert writer.wait(timeout=5) == 0
    finally:
        if writer is not None and writer.poll() is None:
            writer.kill()
            writer.wait(timeout=5)
    assert json.loads(path.read_bytes()) == {"agents": {"token": "new-token"}, "upload_limit_mib": 100}


@pytest.mark.parametrize("invalid", [
    {"host": "localhost"}, {"host": "100.80.1.2"}, {"host": ["127.0.0.1"]},
    {"port": 1023}, {"port": 65536}, {"port": "4242"}, {"port": 4242.0}, {"port": True},
    {"upload_limit_mib": 0}, {"upload_limit_mib": 2049}, {"upload_limit_mib": True},
    {"lhm": {"url": "file:///tmp/sensors.json"}}, {"lhm": {"url": None}},
    {"lhm": {"timeout_seconds": 0.09}}, {"lhm": {"timeout_seconds": 1.51}}, {"lhm": {"timeout_seconds": True}},
    {"lhm": {"fan_mapping": {"fan": "unknown"}}}, {"lhm": {"fan_mapping": {" ": "cpu"}}},
    {"lhm": {"fan_mapping": {str(index): "cpu" for index in range(65)}}}, {"lhm": {"unknown": 1}},
    {"fancontrol_exe": "relative.exe"}, {"fancontrol_exe": "wrong.txt"}, {"fancontrol_exe": True},
    {"fancontrol_mode_sensor": "true"}, {"fancontrol_mode_sensor": 1},
    {"webhook": {"kind": "email"}}, {"webhook": {"kind": "json"}}, {"webhook": {"kind": "bark"}},
    {"webhook": {"json_url": "ftp://example.test"}}, {"webhook": {"timeout_seconds": 0.9}},
    {"webhook": {"timeout_seconds": 31}}, {"webhook": {"timeout_seconds": True}},
    {"webhook": {"bark_url_template": "https://example.test/key/{title}"}},
    {"webhook": {"bark_url_template": "https://example.test/key/{title}/{body!r}"}},
    {"webhook": {"bark_url_template": "ftp://example.test/key/{title}/{body}"}},
    {"webhook": {"bark_url_template": "https://example.test/key/{title}/{body}/{other}"}},
    {"webhook": {"device_key": "test", "bark_url_template": None}},
    {"deck": {"folders": {}}}, {"power_modes": {}},
])
def test_setup_does_not_write_any_fields_when_validation_fails(hub, invalid):
    client, path, running = hub()
    original = path.read_bytes()
    response = client.patch(SETUP, json={"upload_limit_mib": 100, **invalid})
    assert response.status_code == 422
    assert "example.test/key" not in response.text
    assert path.read_bytes() == original
    assert running.lhm == Settings().lhm


def test_lhm_settings_apply_on_the_next_poll_and_report_sensor_ids(hub):
    client, path, running = hub()
    monitor = client.app.state.monitor = Monitor(running, {"platform": "windows"})
    assert client.get(SETUP).json()["lhm_fan_sensor_ids"] == []
    monitor.lhm_retry_at = float("inf")
    sensor = "/gpu-nvidia/0/fan/0"
    response = client.patch(SETUP, json={"lhm": {"timeout_seconds": 0.1, "fan_mapping": {sensor.upper(): "pump"}}})
    assert response.status_code == 200
    assert response.json()["restart_required"] is False
    assert monitor.lhm_retry_at == float("inf")
    response = client.patch(SETUP, json={"lhm": {"url": "https://sensors.example.test/data.json"}})
    assert response.status_code == 200
    assert response.json()["restart_required"] is False
    assert monitor.lhm_retry_at is None
    assert load_settings(path).lhm == running.lhm == monitor.settings.lhm

    def sensors(request):
        assert str(request.url) == "https://sensors.example.test/data.json"
        return httpx.Response(200, json={"Children": [{"SensorId": sensor, "Text": "Fan 1", "Value": "1000 RPM"}]})

    async def sample():
        async with httpx.AsyncClient(transport=httpx.MockTransport(sensors)) as lhm:
            return await monitor.read_lhm(lhm)

    monitor.latest = asyncio.run(sample())
    assert monitor.latest["fans"][0]["group"] == "pump"
    assert client.get(SETUP).json()["lhm_fan_sensor_ids"] == [sensor]


def test_old_inflight_lhm_failure_does_not_restore_backoff_after_url_change():
    monitor = Monitor(Settings(), {"platform": "windows"})

    async def verify():
        entered, release = asyncio.Event(), asyncio.Event()

        async def old_url(request):
            entered.set()
            await release.wait()
            return httpx.Response(503)

        async with httpx.AsyncClient(transport=httpx.MockTransport(old_url)) as client:
            pending = asyncio.create_task(monitor.read_lhm(client))
            await entered.wait()
            monitor.set_lhm(Settings(lhm={"url": "https://new.example.test"}).lhm)
            release.set()
            assert await pending is None
            assert monitor.lhm_retry_at is None

    asyncio.run(verify())


def test_fancontrol_executable_and_modes_apply_live_and_sensor_switch_requires_restart(hub, tmp_path, monkeypatch):
    identity = main.host_identity()
    monkeypatch.setattr(main, "host_identity", lambda: {**identity, "platform": "windows"})
    powercfg = Mock(return_value=f"Power Scheme GUID: {BALANCED} (Balanced) *\nPower Scheme GUID: {CUSTOM} (Custom)")
    monkeypatch.setattr(control, "powercfg", powercfg)
    monkeypatch.setattr(control, "overlay_state", lambda: ({"supported": False, "active": None}, None))
    dispatch = Mock(return_value={"status": "dispatched"})
    monkeypatch.setattr(control, "dispatch_fan_profile", dispatch)
    client, path, running = hub({"power_modes": {"old": {"guid": None}, "balanced": {"guid": BALANCED}}})
    exe = tmp_path / "FanControl.exe"
    profile = tmp_path / "quiet.json"
    original = path.read_bytes()
    missing = client.patch(SETUP, json={"fancontrol_exe": str(exe)})
    assert missing.status_code == 422
    assert "文件不存在" in missing.json()["detail"]
    assert path.read_bytes() == original
    exe.touch()
    profile.write_text("{}", encoding="utf-8")
    assert client.patch(SETUP, json={"fancontrol_exe": str(exe)}).json()["restart_required"] is False
    assert running.fancontrol_exe == exe

    plans = client.get("/api/control/power/plans").json()["plans"]
    assert {plan["guid"] for plan in plans} == {BALANCED, CUSTOM}
    modes = client.put(MODES, json={"custom_modes": {"quiet": {"fan_profile": str(profile)},
                                                      "work": {"guid": CUSTOM}},
                                   "fan_profiles": {"silent": str(profile), "balanced": str(profile),
                                                    "performance": str(profile)}})
    assert modes.status_code == 200
    assert modes.json()["restart_required"] is False
    assert set(modes.json()["power_modes"]) == {"quiet", "work", "silent", "balanced", "performance"}
    assert modes.json()["power_modes"]["balanced"] == {"guid": BALANCED, "fan_profile": str(profile)}
    assert client.get(SETUP).json()["power_modes"] == modes.json()["power_modes"]
    assert running.power_modes == load_settings(path).power_modes
    assert "quiet" in client.get("/api/control/power").json()["modes"]
    assert client.post("/api/control/power", json={"mode": "quiet"}).json()["via"] == "fan_profile"
    assert client.get("/api/control/power").json()["mode"] == "quiet"
    dispatch.assert_called_once_with(exe, profile)
    assert not any(call.args[0] == "/setactive" for call in powercfg.call_args_list)

    slots = {"silent": None, "balanced": CUSTOM, "performance": None}
    assert client.put(SLOTS, json=slots).json() == {"slots": slots, "revision": sha256(path.read_bytes()).hexdigest()}
    assert client.put(MODES, json={"fan_profiles": {"silent": None}}).status_code == 200
    assert running.power_modes["silent"].fan_profile is None
    assert running.power_modes["balanced"].fan_profile == profile
    assert str(running.power_modes["balanced"].guid) == CUSTOM
    assert running.power_modes["quiet"].fan_profile == profile
    assert client.put(MODES, json={"custom_modes": {}}).status_code == 200
    assert set(running.power_modes) == set(slots)
    view = client.patch(SETUP, json={"fancontrol_mode_sensor": True, "fancontrol_exe": None}).json()
    assert view["restart_required"] is True and view["fancontrol_mode_sensor"] is True
    assert running.fancontrol_exe is None and running.fancontrol_mode_sensor is False


@pytest.mark.parametrize(("payload", "message"), [
    ({"custom_modes": {"Bad!": {}}}, "模式名"),
    ({"custom_modes": {"silent": {}}}, "内置档位"),
    ({"custom_modes": {f"mode{i}": {} for i in range(9)}}, "最多可保存 8 个"),
    ({"custom_modes": {"work": {"guid": "bad-uuid"}}}, "GUID"),
    ({"custom_modes": {"work": {"guid": CUSTOM}}}, "电源计划不存在"),
    ({"custom_modes": {"work": {"fan_profile": "wrong.txt"}}}, ".json"),
    ({"custom_modes": {"work": {"fan_profile": "missing-fan.json"}}}, "本机绝对路径"),
    ({"custom_modes": {"work": {"extra": True}}}, "只能包含"),
    ({"fan_profiles": {"turbo": None}}, "仅支持"),
    ({"fan_profiles": {"silent": "wrong.exe"}}, ".json"),
    ({"fan_profiles": {"performance": "missing-fan.json"}}, "本机绝对路径"),
    ({"silent": {"guid": CUSTOM}}, "仅支持"),
])
def test_advanced_power_validation_does_not_modify_existing_slots(hub, monkeypatch, payload, message):
    monkeypatch.setattr(control, "power_plans", lambda: [{"guid": BALANCED}])
    client, path, running = hub()
    original = path.read_bytes()
    response = client.put(MODES, json=payload)
    assert response.status_code == 422
    assert message in response.json()["detail"]
    assert path.read_bytes() == original
    assert running.power_modes == Settings().power_modes


def test_power_modes_keep_an_unchanged_legacy_relative_profile(hub, tmp_path):
    client, path, _ = hub({"power_modes": {"legacy": {"guid": None, "fan_profile": "legacy.json"}}})
    profile = tmp_path / "new.json"
    profile.write_text("{}", encoding="utf-8")
    legacy = {"guid": None, "fan_profile": "legacy.json"}
    revision = client.get(MODES).json()["revision"]
    response = client.put(MODES, json={"revision": revision, "custom_modes": {"legacy": legacy,
        "new": {"guid": None, "fan_profile": str(profile)}}})
    assert response.status_code == 200
    assert json.loads(path.read_bytes())["power_modes"]["legacy"] == legacy
    assert load_settings(path).power_modes["new"].fan_profile == profile


def test_host_task_partial_update_resets_timing_and_applies_the_merged_thresholds(hub):
    remote, path, running = hub(peer="100.80.1.2")
    before = path.read_bytes()
    for denied in (remote.get(TASK), remote.patch(TASK, json={"source": "gpu"})):
        assert denied.status_code == 403 and denied.json() == HOST_DENIAL
    assert path.read_bytes() == before
    client = host_client(remote.app)
    monitor = client.app.state.monitor = Monitor(running, {"platform": "windows"})
    rules = monitor.rules
    assert client.get(TASK).json() == {**running.task.model_dump(), "restart_required": False,
                                       "revision": sha256(path.read_bytes()).hexdigest()}
    rules.high_since["cpu"] = 0
    rules.low_since = rules.missing_since = 2
    rules.hot_since[("cpu_temperature", "CPU")] = 4
    rules.job.update(state="running", source="cpu")
    response = client.patch(TASK, json={"source": "gpu", "high_percent": 85, "low_percent": 75, "high_seconds": 10})
    assert response.status_code == 200
    assert response.json() == client.get(TASK).json()
    assert response.json()["restart_required"] is False
    assert response.json()["low_seconds"] == 120
    assert running.task == rules.task == load_settings(path).task
    assert rules.high_since == {} and rules.low_since is None and rules.missing_since is None
    assert rules.hot_since == {("cpu_temperature", "CPU"): 4}
    assert rules.job["state"] == "idle"

    sample = {"timestamp": utc_now(), "cpu": {"usage_percent": 100},
              "gpus": [{"id": "gpu0", "usage_percent": 90, "temperature_c": None}], "disks": []}
    for now in (100, 105, 110):
        rules.evaluate(sample, {}, now)
    assert rules.job["state"] == "running" and rules.job["source"] == "gpu0"


@pytest.mark.parametrize("invalid", [
    {"source": "memory"}, {"high_percent": 100}, {"high_percent": 10}, {"low_percent": 0},
    {"low_percent": 70}, {"low_percent": 90, "high_percent": 80},
    {"high_seconds": 9}, {"high_seconds": 3601}, {"low_seconds": 9}, {"low_seconds": 3601},
    {"low_seconds": True}, {"high_seconds": "10"}, {"high_seconds": None}, {"extra": True},
])
def test_task_validation_checks_partial_thresholds_against_saved_settings(hub, invalid):
    client, path, running = hub()
    original = path.read_bytes()
    assert client.patch(TASK, json=invalid).status_code == 422
    assert path.read_bytes() == original
    assert running.task == Settings().task


def test_saved_notification_test_masks_credentials_and_shares_one_rate_limit(hub, monkeypatch):
    client, path, running = hub()
    now = [100.0]
    monkeypatch.setattr(notification_test, "monotonic", lambda: now[0])
    sent = []

    def deliver(request):
        sent.append(request)
        if request.url.host == "timeout.example.test":
            raise httpx.ReadTimeout("private-token")
        if request.url.host == "failure.example.test":
            return httpx.Response(500)
        return httpx.Response(200, json={"code": 200})

    client.app.state.external_client = httpx.AsyncClient(transport=httpx.MockTransport(deliver))
    disabled = client.post(NOTIFICATIONS)
    assert disabled.status_code == 409 and disabled.json() == {"ok": False, "code": "disabled"}
    assert client.post(NOTIFICATIONS, json={"json_url": "https://alternate.example.test"}).status_code == 422
    response = client.patch(SETUP, json={"webhook": {"kind": "json", "timeout_seconds": 1,
        "json_url": "https://user:pass@notify.example.test/private-path?token=private-token"}})
    assert response.status_code == 200
    view = client.get(SETUP)
    assert view.json()["webhook"] == {"kind": "json", "daily_briefing_time": None, "has_key": False,
                                      "timeout_seconds": 1, "json_url_configured": True,
                                      "json_url_host": "notify.example.test"}
    assert running.webhook.kind == "disabled" and view.json()["restart_required"] is True
    for secret in ("user:pass", "private-path", "private-token"):
        assert secret not in view.text and secret not in response.text
    before = path.read_bytes()
    assert client.post(NOTIFICATIONS, json={}).json() == {"ok": True, "code": None}
    assert path.read_bytes() == before
    assert sent[0].method == "POST" and json.loads(sent[0].content)["type"] == "test"

    assert client.patch(SETUP, json={"webhook": {"kind": "bark", "device_key": "secret/key"}}).status_code == 200
    assert client.post(BARK_TEST, json={}).status_code == 429
    assert client.post(LEGACY_TEST).status_code == 429
    now[0] += 9.99
    limited = client.post(NOTIFICATIONS)
    assert limited.status_code == 429 and limited.json() == {"ok": False, "code": "rate_limited"}
    assert len(sent) == 1
    now[0] = 110.0
    assert client.post(BARK_TEST, json={}).json() == {"sent": True}
    assert sent[1].method == "GET" and str(sent[1].url).startswith("https://api.day.app/secret%2Fkey/")
    assert client.post(NOTIFICATIONS).status_code == 429
    assert client.post(LEGACY_TEST).status_code == 429
    response = client.patch(SETUP, json={"webhook": {"bark_url_template": "https://bark.example.test/hidden/{title}/{body}"}})
    assert response.status_code == 200 and "hidden" not in response.text
    now[0] += 10
    assert client.post(NOTIFICATIONS).json() == {"ok": True, "code": None}
    assert sent[-1].url.host == "bark.example.test"

    for host, code in [("timeout", "timeout"), ("failure", "delivery_failed")]:
        now[0] += 10
        assert client.patch(SETUP, json={"webhook": {
            "kind": "json", "json_url": f"https://{host}.example.test/private-token"}}).status_code == 200
        response = client.post(NOTIFICATIONS)
        assert response.status_code == 502 and response.json() == {"ok": False, "code": code}
        assert "private-token" not in response.text
        assert client.post(NOTIFICATIONS).status_code == 429


def test_legacy_notification_uses_running_destination_and_limits_both_setup_routes(hub, monkeypatch):
    client, _, _ = hub({"webhook": {"kind": "json", "json_url": "https://running.example.test/test"}})
    monkeypatch.setattr(notification_test, "monotonic", lambda: 100.0)
    sent = []

    def deliver(request):
        sent.append(request.url.host)
        return httpx.Response(200)

    client.app.state.external_client = httpx.AsyncClient(transport=httpx.MockTransport(deliver))
    assert client.patch(SETUP, json={"webhook": {"kind": "bark", "device_key": "saved-only"}}).status_code == 200
    response = client.post(LEGACY_TEST, headers={"origin": "http://127.0.0.1:3993", "sec-fetch-site": "same-origin"})
    assert response.json() == {"sent": True, "provider": "json"}
    assert client.post(BARK_TEST, json={}).status_code == 429
    assert client.post(NOTIFICATIONS).status_code == 429
    assert sent == ["running.example.test"]


@pytest.mark.parametrize("unsafe", [
    r"\\server\share\file", "//server/share/file", r"\\.\C:\folder\file",
    r"\\?\C:\folder\file", "subdir/../file", r"subdir\..\file", "subdir/file",
])
def test_fancontrol_settings_reject_unsafe_paths_before_checking_files(hub, monkeypatch, unsafe):
    client, path, _ = hub()
    probe = Mock(side_effect=AssertionError("unsafe fan path reached filesystem validation"))
    monkeypatch.setattr(control, "regular_fan_file", probe)
    before = path.read_bytes()
    assert client.patch(SETUP, json={"fancontrol_exe": unsafe + ".exe"}).status_code == 422
    assert client.put(MODES, json={"custom_modes": {"quiet": {"fan_profile": unsafe + ".json"}}}).status_code == 422
    assert client.put(MODES, json={"fan_profiles": {"silent": unsafe + ".json"}}).status_code == 422
    assert path.read_bytes() == before
    probe.assert_not_called()


def test_host_rates_save_validates_against_provider_catalog_and_requires_restart(hub):
    remote, path, running = hub(peer="100.80.1.2")
    before = path.read_bytes()
    for denied in (remote.get(RATES), remote.patch(RATES, json={"base_currency": "AED"})):
        assert denied.status_code == 403 and denied.json() == HOST_DENIAL
    assert path.read_bytes() == before
    client = host_client(remote.app)
    requests = []

    def currencies(request):
        requests.append(request.url.path)
        return httpx.Response(200, json=[{"iso_code": code} for code in ("CAD", "CNY", "USD", "AED")])

    client.app.state.external_client = httpx.AsyncClient(transport=httpx.MockTransport(currencies))
    assert client.get(RATES).json() == {**running.finance.model_dump(), "restart_required": False,
                                        "revision": sha256(path.read_bytes()).hexdigest()}
    original = path.read_bytes()
    assert client.patch(RATES, json={"base_currency": "ZZZ"}).status_code == 422
    assert client.patch(RATES, json={"base_currency": "USD"}).status_code == 422
    unsupported = client.patch(RATES, json={"target_currencies": ["USD", "ZZZ"]})
    assert unsupported.status_code == 422
    assert unsupported.json()["detail"].startswith("目标币种")
    assert path.read_bytes() == original
    base = client.patch(RATES, json={"base_currency": " aed "}).json()
    assert base == {
        "base_currency": "AED", "target_currencies": ["CNY", "USD"], "restart_required": True,
        "revision": sha256(path.read_bytes()).hexdigest(),
    }
    assert client.patch(RATES, json={"target_currencies": ["AED"]}).status_code == 422
    expected = {"base_currency": "AED", "target_currencies": ["CAD"], "restart_required": True}
    result = client.patch(RATES, json={"target_currencies": ["cad"]}).json()
    expected["revision"] = sha256(path.read_bytes()).hexdigest()
    assert result == expected
    assert client.get(RATES).json() == expected
    assert load_settings(path).finance.base_currency == "AED"
    assert running.finance.base_currency == "CAD"
    assert requests == ["/v2/currencies"]


def test_rates_can_save_a_well_formed_base_when_no_provider_catalog_is_available(hub):
    client, path, _ = hub()
    client.app.state.external_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(503)),
    )
    response = client.patch(RATES, json={"base_currency": "EUR"})
    assert response.status_code == 200
    assert response.json() == {"base_currency": "EUR", "target_currencies": ["CNY", "USD"], "restart_required": True,
                               "revision": sha256(path.read_bytes()).hexdigest()}
    assert load_settings(path).finance.base_currency == "EUR"
    assert client.patch(RATES, json={"target_currencies": ["ZZZ"]}).status_code == 503


@pytest.mark.parametrize("invalid", [
    {"base_currency": "CA"}, {"base_currency": "USD!"}, {"base_currency": None},
    {"target_currencies": []}, {"target_currencies": ["USD"] * 13}, {"target_currencies": ["US"]},
    {"target_currencies": [" usd ", "USD"]}, {"target_currencies": ["CAD"]},
    {"target_currencies": "USD"}, {"pins": []},
])
def test_rates_validation_leaves_the_file_unchanged(hub, invalid):
    client, path, _ = hub()
    original = path.read_bytes()
    assert client.patch(RATES, json=invalid).status_code == 422
    assert path.read_bytes() == original
