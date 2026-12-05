import json
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from backend import setup_api
from backend.tests.hostauth import HOST_DENIAL, host_client
from backend.main import create_app


@pytest.mark.parametrize(("peer", "headers", "expected"), [
    ("127.0.0.1", {"host": "127.0.0.1:3993"}, 200),
    ("::1", {"host": "[::1]:3993"}, 200),
    ("100.80.1.2", {"host": "127.0.0.1:3993"}, 403),
    ("127.0.0.1", {"host": "vitals.example.ts.net"}, 403),
    ("127.0.0.1", {"host": "127.0.0.1:3993", "x-forwarded-for": "100.80.1.2"}, 403),
    ("127.0.0.1", {"host": "127.0.0.1:3993", "tailscale-user-login": "example@example.com"}, 403),
    ("127.0.0.1", {"host": "127.0.0.1:3993", "origin": "https://other.example"}, 403),
])
def test_setup_requires_direct_loopback(tmp_path, peer, headers, expected):
    app = create_app(data_dir=tmp_path / "data", config_path=tmp_path / "config.json")
    authority = "[::1]" if peer == "::1" else "127.0.0.1"
    url = f"http://{authority}:3993"
    client = TestClient(app, base_url=url, client=(peer, 42000))
    if peer in ("127.0.0.1", "::1"):
        unpaired = client.get("/api/setup/config")
        assert unpaired.status_code == 403 and unpaired.json() == HOST_DENIAL
        client = host_client(app, base_url=url, peer=peer)
    response = client.get("/api/setup/config", headers=headers)
    assert response.status_code == expected
    if expected == 403:
        assert response.json() == HOST_DENIAL
        for method, path, body in [
            ("POST", "/api/setup/agents/token", {"regenerate": False}),
            ("POST", "/api/setup/tailscale/serve", {"enabled": False}),
            ("GET", "/api/setup/wizard", None),
            ("POST", "/api/setup/wizard/provision", {}),
        ]:
            denied = client.request(method, path, headers=headers, json=body)
            assert denied.status_code == 403 and denied.json() == HOST_DENIAL


def setup_client(tmp_path, config):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    app = create_app(data_dir=tmp_path / "data", config_path=path)
    return host_client(app), path


def test_config_patch_keeps_existing_secrets_and_rejects_partial_writes(tmp_path):
    client, path = setup_client(tmp_path, {
        "ai": {"api_key": "private-ai", "enabled": True},
        "agents": {"token": "private-agent"},
        "health": {"ingest_token": "private-health"},
        "webhook": {"kind": "bark", "bark_url_template": "https://api.day.app/private-bark/{title}/{body}"},
        "calendar": {"sources": [
            {"id": "family", "type": "icloud", "name": "Family",
             "apple_id": "private-apple", "app_password": "private-password"},
            {"id": "feed", "type": "ics", "name": "Feed", "url": "webcal://example.com/private-feed"},
        ]},
    })
    response = client.patch("/api/setup/config", json={
        "weather": {"city_name": "Montréal"},
        "ai": {"model": "gpt-test", "api_key": "  "},
        "webhook": {"device_key": "", "daily_briefing_time": "10:00"},
        "calendar": {"sources": [
            {"id": "family", "type": "icloud", "name": "Renamed", "apple_id": "", "app_password": None},
            {"id": "feed", "type": "ics", "name": "Feed", "url": "", "writable": True},
        ]},
    })
    assert response.status_code == 200
    assert response.json()["restart_required"] is True
    assert response.json()["ai"]["has_api_key"] is True
    assert response.json()["webhook"]["has_key"] is True
    assert response.json()["calendar"]["sources"][0]["has_app_password"] is True
    assert response.json()["calendar"]["sources"][1]["writable"] is False
    assert response.headers["cache-control"] == "no-store"
    assert "private-" not in response.text
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["weather"]["city_name"] == "Montréal"
    assert saved["ai"] == {"api_key": "private-ai", "enabled": True, "model": "gpt-test"}
    assert saved["webhook"]["bark_url_template"] == "https://api.day.app/private-bark/{title}/{body}"
    assert saved["calendar"]["sources"][0]["app_password"] == "private-password"
    assert saved["calendar"]["sources"][1]["url"] == "webcal://example.com/private-feed"
    assert saved["health"]["ingest_token"] == "private-health"
    assert saved["agents"]["token"] == "private-agent"
    original = path.read_bytes()
    bad = client.patch("/api/setup/config", json={"weather": {"latitude": 1000}, "ai": {"api_key": "private-new"}})
    assert bad.status_code == 422
    assert "private-new" not in bad.text
    assert path.read_bytes() == original
    assert not list(path.parent.glob(".config-*.tmp"))


def test_setup_pairing_token_can_be_read_and_rotated_locally(tmp_path):
    client, path = setup_client(tmp_path, {"agents": {"token": "old-token"}})
    assert "old-token" not in client.get("/api/setup/config").text
    before = client.post("/api/setup/agents/token", json={"regenerate": False})
    assert before.json() == {"token": "old-token", "restart_required": False}
    rotated = client.post("/api/setup/agents/token", json={"regenerate": True})
    assert rotated.status_code == 200
    assert rotated.headers["cache-control"] == "no-store"
    content = rotated.json()
    assert content["token"] != "old-token" and len(content["token"]) >= 32
    assert content["restart_required"] is True
    assert json.loads(path.read_text(encoding="utf-8"))["agents"]["token"] == content["token"]


def test_wizard_prepares_a_token_once_without_returning_it(tmp_path):
    client, path = setup_client(tmp_path, {})
    status = client.get("/api/setup/wizard")
    assert status.json()["initialized"] is False
    assert status.json()["has_token"] is False
    assert status.headers["cache-control"] == "no-store"
    assert client.post("/api/setup/wizard/provision", json={"token": "invalid"}).status_code == 422

    created = client.post("/api/setup/wizard/provision", json={})
    assert created.json() == {"has_token": True, "restart_required": True}
    saved = path.read_bytes()
    token = json.loads(saved)["agents"]["token"]
    assert len(token) >= 32
    assert client.post("/api/setup/wizard/provision", json={}).json() == created.json()
    assert path.read_bytes() == saved
    status = client.get("/api/setup/wizard")
    assert status.json()["initialized"] is True
    assert status.json()["has_token"] is True
    assert token not in status.text


def test_wizard_detects_windows_lhm_and_keeps_configured_location(tmp_path, monkeypatch):
    client, _ = setup_client(tmp_path, {
        "agents": {"token": "existing-token"},
        "weather": {"city_name": "Montréal", "latitude": 45.5, "longitude": -73.56},
        "health": {"timezone": "America/Toronto"},
    })
    client.app.state.host_platform = "windows"
    monkeypatch.setattr(setup_api.psutil, "process_iter", lambda attrs: [
        SimpleNamespace(info={"name": "LibreHardwareMonitor.exe"}),
    ])
    status = client.get("/api/setup/wizard").json()
    assert status["lhm"] == "running"
    assert status["weather"]["city_name"] == "Montréal"
    assert status["weather_is_default"] is False
    assert status["timezone"] == "America/Toronto"
    assert status["timezone_is_default"] is False
    client.app.state.monitor = SimpleNamespace(latest={"lhm_connected": True})
    assert client.get("/api/setup/wizard").json()["lhm"] == "connected"
    assert client.post("/api/setup/wizard/provision", json={}).json() == {"has_token": True, "restart_required": False}
    assert client.post("/api/setup/agents/token", json={"regenerate": False}).json()["token"] == "existing-token"


def test_wizard_geocoding_can_match_an_english_timezone_city(tmp_path):
    client, _ = setup_client(tmp_path, {})

    async def get(url, *, params, timeout):
        if url.endswith("/v1/get"):
            assert params == {"id": 6167865, "language": "zh"}
            return httpx.Response(200, request=httpx.Request("GET", url), json={"name": "多伦多"})
        assert url.endswith("/v1/search")
        assert params == {"name": "Toronto", "count": 6, "language": "en", "format": "json"}
        return httpx.Response(200, request=httpx.Request("GET", url), json={"results": [
            {"id": 6167865, "name": "Toronto", "latitude": 43.7, "longitude": -79.4, "timezone": "America/Toronto"},
        ]})

    client.app.state.external_client = SimpleNamespace(get=get)
    matches = client.get("/api/setup/geocode", params={"q": "Toronto", "language": "en"}).json()
    assert matches[0]["name"] == "Toronto"
    assert matches[0]["name_en"] == "Toronto"
    assert matches[0]["name_zh"] == "多伦多"
    assert matches[0]["timezone"] == "America/Toronto"


def test_weather_coordinate_patch_preserves_city_names(tmp_path):
    client, _ = setup_client(tmp_path, {"weather": {"city_name": "多伦多", "city_name_en": "Toronto"}})
    updated = client.patch("/api/setup/config", json={"weather": {"latitude": 43.7}})
    assert updated.status_code == 200
    assert updated.json()["weather"]["city_name"] == "多伦多"
    assert updated.json()["weather"]["city_name_en"] == "Toronto"
    renamed = client.patch("/api/setup/config", json={"weather": {"city_name": "蒙特利尔"}})
    assert renamed.status_code == 200
    assert renamed.json()["weather"]["city_name_en"] is None


def test_setup_usage_keys_merge_without_exposing_values(tmp_path):
    old_keys = {"deepseek_api_key": "fixture-deepseek", "openai_admin_key": "fixture-openai",
                "anthropic_admin_key": "fixture-anthropic"}
    client, path = setup_client(tmp_path, {"ai_usage": old_keys})
    configured = {f"has_{name}": True for name in old_keys}
    assert client.get("/api/setup/config").json()["ai_usage"] == configured
    response = client.patch("/api/setup/config", json={"ai_usage": {
        "deepseek_api_key": " \t", "openai_admin_key": " fixture-new-key ", "anthropic_admin_key": "",
    }})
    assert response.status_code == 200
    assert response.json()["ai_usage"] == configured
    assert response.json()["restart_required"] is True
    assert "fixture-" not in response.text
    assert json.loads(path.read_text(encoding="utf-8"))["ai_usage"] == {
        **old_keys, "openai_admin_key": "fixture-new-key",
    }
    assert client.patch("/api/setup/config", json={"ai_usage": {"openai_admin_key": True}}).status_code == 422


@pytest.mark.parametrize("installed", [
    "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
    "/opt/homebrew/bin/tailscale",
    "/usr/local/bin/tailscale",
    None,
])
def test_tailscale_discovery_on_macos_with_a_minimal_path(monkeypatch, installed):
    monkeypatch.setattr(setup_api, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(setup_api, "running_macos_tailscale", lambda: ())
    monkeypatch.setattr(setup_api.os, "get_exec_path", lambda: [])
    monkeypatch.setattr(Path, "is_file", lambda path: path.as_posix() == installed)
    monkeypatch.setattr(setup_api.os, "access", lambda path, mode: Path(path).as_posix() == installed)
    assert tuple(Path(path).as_posix() for path in setup_api.tailscale_candidates()) == ((installed,) if installed else ())


def test_macos_tailscale_forces_cli_mode_with_the_gui_launch_environment(monkeypatch):
    monkeypatch.setattr(setup_api, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.delenv("TAILSCALE_BE_CLI", raising=False)
    exe = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"

    def run(command, **kwargs):
        assert command == [exe, "status", "--json"]
        assert kwargs["env"]["TAILSCALE_BE_CLI"] == "1"
        assert kwargs["env"]["PATH"] == "/usr/bin:/bin"
        return SimpleNamespace(returncode=0, stdout='{"BackendState":"Running"}')

    monkeypatch.setattr(setup_api.subprocess, "run", run)
    assert setup_api.tailscale_json(exe, "status", "--json")["BackendState"] == "Running"


def test_macos_tailscale_prefers_running_bundle_and_keeps_all_path_candidates(tmp_path, monkeypatch):
    monkeypatch.setattr(setup_api, "sys", SimpleNamespace(platform="darwin"))
    app = tmp_path / "Tailscale.app/Contents/MacOS/Tailscale"
    fallback = tmp_path / "other/bin/tailscale"
    second_fallback = tmp_path / "alternative/tailscale"
    monkeypatch.setattr(setup_api, "running_macos_tailscale", lambda: (app,))
    monkeypatch.setattr(setup_api.os, "get_exec_path", lambda: [str(fallback.parent), str(second_fallback.parent), str(fallback.parent)])
    existing = (app, fallback, second_fallback)
    monkeypatch.setattr(Path, "is_file", lambda path: path in existing)
    monkeypatch.setattr(setup_api.os, "access", lambda path, mode: Path(path) in existing)
    assert tuple(map(Path, setup_api.tailscale_candidates())) == existing


def test_tailscale_writes_only_the_vitals_https_rule(tmp_path, monkeypatch):
    client, _ = setup_client(tmp_path, {})
    commands = []
    handlers = {"/other": {"Proxy": "http://127.0.0.1:8000"}}
    funnel = {}

    def tailcli(exe, *args):
        if exe == "unusable":
            assert args == ("status", "--json")
            return SimpleNamespace(returncode=0, stdout="The Tailscale GUI failed to start")
        assert exe == "tailscale"
        if args == ("status", "--json"):
            data = {"BackendState": "Running", "Self": {"Online": True, "DNSName": "vitals.example.ts.net."}}
        elif args == ("serve", "status", "--json"):
            data = {"TCP": {"443": {"HTTPS": True}},
                    "Web": {"vitals.example.ts.net:443": {"Handlers": handlers}}, "AllowFunnel": funnel}
        else:
            commands.append(args)
            if args == ("serve", "--bg", "--https=443", "--set-path=/", "3993"):
                handlers["/"] = {"Proxy": "http://127.0.0.1:3993"}
            elif args == ("serve", "--bg", "--https=443", "--set-path=/", "off"):
                del handlers["/"]
            else:
                pytest.fail(f"Unexpected Serve command: {args}")
            data = {}
        return SimpleNamespace(returncode=0, stdout=json.dumps(data))

    monkeypatch.setattr("backend.setup_api.tailscale_candidates", lambda: ("unusable", "tailscale"))
    monkeypatch.setattr("backend.setup_api.run_tailscale", tailcli)
    # Route the loopback challenge to this in-process hub.
    async_client = httpx.AsyncClient
    transport = httpx.ASGITransport(app=client.app, client=("127.0.0.1", 42000))
    monkeypatch.setattr(setup_api.httpx, "AsyncClient", lambda **kwargs: async_client(transport=transport, **kwargs))
    assert client.get("/api/setup/tailscale").json()["dns_name"] == "vitals.example.ts.net"
    path = "/api/setup/tailscale/serve"
    assert client.post(path, json={"enabled": True}).json()["https_url"] == "https://vitals.example.ts.net/"
    assert client.post(path, json={"enabled": False}).json()["serve_enabled"] is False
    assert handlers == {"/other": {"Proxy": "http://127.0.0.1:8000"}}
    assert client.post(path, json={"enabled": False}).status_code == 200
    for target in ("http://127.0.0.1:8001", "http://192.0.2.1:3993", "http://127.0.0.1:3993/other"):
        handlers["/"] = {"Proxy": target}
        assert client.post(path, json={"enabled": True}).status_code == 409
        assert client.post(path, json={"enabled": False}).status_code == 409
        assert handlers["/"] == {"Proxy": target}
    del handlers["/"]
    funnel["vitals.example.ts.net:443"] = True
    assert client.post(path, json={"enabled": True}).status_code == 409
    assert commands == [("serve", "--bg", "--https=443", "--set-path=/", target) for target in ("3993", "off")]


def test_windows_desktop_hub_uses_its_own_audio_session(tmp_path, monkeypatch):
    from backend.monitor import host_identity
    from backend.media_desktop import WindowsAudio

    def volume(self, change=None):
        return {"available": True, "percent": 40 if change is None else change.percent, "muted": False}

    monkeypatch.setattr("backend.main.host_identity", lambda: {**host_identity(), "platform": "windows"})
    monkeypatch.setattr("backend.media_desktop.media_apartment", nullcontext)
    monkeypatch.setattr(WindowsAudio, "__init__", lambda self: None)
    monkeypatch.setattr(WindowsAudio, "volume", volume)
    app = create_app(data_dir=tmp_path / "data", config_path=tmp_path / "config.json", interactive_media=True)
    with TestClient(app, base_url="http://127.0.0.1:3993", client=("127.0.0.1", 52000)) as client:
        assert client.get("/api/media/volume").json()["percent"] == 40
        assert client.post("/api/media/volume", json={"percent": 55}).json()["percent"] == 55
