import json
import os

import httpx
import pytest

from mac_agent.api import Config, DesktopAuth


def test_standalone_enrolls_reuses_and_refreshes_on_rejection(tmp_path, monkeypatch):
    path = tmp_path / "agent-settings"
    path.write_text(json.dumps({"server_url": "https://hub.test", "token": "shared", "device_id": "studio",
                                "device_name": "Studio", "unrelated": 42}), encoding="utf-8")
    issued, used = [], []
    monkeypatch.setattr("mac_agent.api.socket.getaddrinfo", lambda *args, **kwargs: [
        (None, None, None, None, ("192.0.2.10", 443)), (None, None, None, None, ("100.64.0.7", 443))])

    def respond(request):
        auth = request.headers["Authorization"]
        if request.url.path.endswith("/enroll"):
            assert auth == "Bearer shared"
            assert request.url.host == "hub.test"
            assert request.headers["Host"] == "hub.test"
            assert json.loads(request.content) == {"kind": "agent", "name": "Studio"}
            current = json.loads(path.read_text())
            current["unrelated"] = 73
            path.write_text(json.dumps(current))
            issued.append(str(len(issued)) * 43)
            return httpx.Response(200, json={"device_token": issued[-1]})
        used.append(auth)
        return httpx.Response(401 if len(used) == 3 else 200, headers={"X-Vitals-Pairing": "device_not_enrolled"})

    def client(config, timeout=5, **kwargs):
        return httpx.Client(base_url=config.server_url, auth=config.auth, transport=httpx.MockTransport(respond),
                            headers={"Authorization": f"Bearer {config.token}"})

    monkeypatch.setattr(Config, "client", client)
    for _ in range(3):
        with Config.load(path).client() as session:
            assert session.post("/api/agents/studio/heartbeat").status_code == 200
    assert used == [f"Bearer {issued[0]}"] * 3 + [f"Bearer {issued[1]}"]
    data = json.loads(path.read_text(encoding="utf-8"))
    credential = path.with_name(path.name + ".credential")
    assert json.loads(credential.read_text())["device_token"] == issued[1]
    assert "device_token" not in data and data["token"] == "shared" and data["unrelated"] == 73
    if os.name == "posix":
        assert credential.stat().st_mode & 0o777 == 0o600


def test_desktop_agent_signals_supervisor_only_on_unauthorized():
    rejected = []
    def deny(request):
        assert request.headers["Authorization"] == "Bearer device"
        return httpx.Response(int(request.url.path[1:]), headers={"X-Vitals-Pairing": "device_not_enrolled"})
    with httpx.Client(auth=DesktopAuth("device", lambda: rejected.append(True)),
                      transport=httpx.MockTransport(deny)) as client:
        for status in (200, 503, 401):
            client.post(f"https://hub.test/{status}")
    assert rejected == [True]


def test_standalone_enrollment_rejects_non_tailnet_host(tmp_path, monkeypatch):
    path = tmp_path / "settings"
    path.write_text(json.dumps({"server_url": "https://outside.test", "token": "shared"}), encoding="utf-8")
    monkeypatch.setattr("mac_agent.api.socket.getaddrinfo",
                        lambda *args, **kwargs: [(None, None, None, None, ("192.0.2.1", 443))])
    with pytest.raises(httpx.ConnectError, match="Tailscale"):
        Config.load(path).auth.enroll(None)
    assert "device_token" not in json.loads(path.read_text(encoding="utf-8"))
