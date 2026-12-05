from concurrent.futures import ThreadPoolExecutor
import logging
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
import pytest

from backend import host_session as host
from backend.config import Settings
from backend.deck_plugin_manager import DeckPluginManager
from backend.deck_plugins import DeckPluginRegistry
from backend.main import bound_sockets, create_app
from backend.scratchpad import Scratchpad


ORIGIN = "http://127.0.0.1:3993"
SECRET = "fixture-host-secret"
FORBIDDEN = {"detail": "只能在主机上更改", "code": "host_only"}


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr("backend.main.HostFeatures.info", AsyncMock(return_value={"platform": "test"}))
    app = create_app(Settings(), data_dir=tmp_path, config_path=tmp_path / "fixture.json")
    app.state.host_sessions = host.HostSessions(SECRET)
    return app


def client(app, peer="127.0.0.1", origin=ORIGIN):
    return TestClient(app, base_url=origin, client=(peer, 41234))


def issue(browser):
    from backend.tests.host_handshake import request_code; response = request_code(browser, SECRET)
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    return response.json()["code"]


def forbidden(response):
    assert response.status_code == 403
    assert response.json() == FORBIDDEN


def test_bootstrap_cookie_replay_and_restart(app):
    browser = client(app)
    forbidden(browser.post("/api/host/restart-ticket"))
    assert browser.get("/api/setup/status").json()["service"] == "Vitals"
    info = browser.get("/api/system/info").json()
    assert info["direct_host"] is True and info["host_session"] is False
    for headers in [{}, {"X-Vitals-Host-Secret": "wrong"}, {"Authorization": "Bearer " + SECRET}]:
        forbidden(browser.post("/api/host/code", headers=headers))
    code = issue(browser)
    response = browser.post("/api/host/session", json={"code": code})
    assert response.status_code == 204
    cookie = response.headers["set-cookie"].lower()
    assert all(part in cookie for part in ["vitals_host_3993=", "httponly", "samesite=strict", "path=/"])
    assert "secure" not in cookie and "domain=" not in cookie
    assert response.headers["X-Vitals-New-Session"] == "1"
    browser.headers[host.PROOF_HEADER] = response.headers[host.PROOF_HEADER]
    assert browser.get("/api/system/info").json()["host_session"]
    ticket = browser.post("/api/host/restart-ticket").json()
    assert ticket["signature"] == app.state.host_sessions._proof("restart", "3993", str(ticket["expires"]))
    assert browser.get("/api/setup/config").status_code == 200
    again = browser.post("/api/host/session", json={"code": issue(browser)})
    assert again.status_code == 204 and "X-Vitals-New-Session" not in again.headers
    forbidden(browser.post("/api/host/session", json={"code": code}))
    another_code = issue(browser)
    app.state.host_sessions = host.HostSessions(SECRET)
    assert not browser.get("/api/system/info").json()["host_session"]
    forbidden(browser.get("/api/setup/config"))
    forbidden(browser.post("/api/host/restart-ticket"))
    forbidden(browser.post("/api/host/session", json={"code": another_code}))


@pytest.mark.parametrize(("peer", "origin", "headers"), [
    ("100.64.0.2", ORIGIN, {}),
    ("127.0.0.1", "https://100.64.0.1", {}),
    ("127.0.0.1", ORIGIN, {"Via": "proxy"}),
    ("127.0.0.1", ORIGIN, {"Forwarded": "for=100.64.0.2"}),
    ("127.0.0.1", ORIGIN, {"X-Forwarded-Proto": "https"}),
    ("127.0.0.1", ORIGIN, {"Tailscale-User-Login": "fixture"}),
    ("127.0.0.1", ORIGIN, {"Origin": "http://127.0.0.1:3994"}),
    ("127.0.0.1", ORIGIN, {"Sec-Fetch-Site": "cross-site"}),
])
def test_even_valid_credentials_require_direct_loopback(app, peer, origin, headers):
    browser = client(app)
    code = issue(browser)
    paired = browser.post("/api/host/session", json={"code": code})
    assert paired.status_code == 204
    other = client(app, peer, origin)
    other.headers.update({host.PROOF_HEADER: paired.headers[host.PROOF_HEADER], **headers, "Cookie": "vitals_host_3993=" + browser.cookies["vitals_host_3993"]})
    forbidden(other.get("/api/system/backup"))
    forbidden(other.post("/api/host/code", headers={"X-Vitals-Host-Secret": SECRET}))
    second = issue(browser)
    forbidden(other.post("/api/host/session", json={"code": second}))
    assert browser.post("/api/host/session", json={"code": second}).status_code == 204


@pytest.mark.parametrize("peer,authority", [("::1", "[::1]"), ("127.0.0.2", "127.0.0.2"), ("127.1.2.3", "127.1.2.3")])
def test_loopback_and_independent_browsers(app, peer, authority):
    first = client(app, peer, f"http://{authority}:3993")
    second = client(app)
    for browser in [first, second]:
        paired = browser.post("/api/host/session", json={"code": issue(browser)})
        assert paired.status_code == 204
        browser.headers[host.PROOF_HEADER] = paired.headers[host.PROOF_HEADER]
        assert browser.get("/api/system/info").json()["host_session"]
    assert first.cookies["vitals_host_3993"] != second.cookies["vitals_host_3993"]


def test_single_use_atomic_and_ten_minute_expiry(monkeypatch):
    now = 1000
    monkeypatch.setattr(host, "monotonic", lambda: now)
    sessions = host.HostSessions()
    expiring, race = sessions.issue(), sessions.issue()
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: sessions.redeem(race, None), range(8)))
    assert sum(result is not None for result in results) == 1
    now += 600
    assert sessions.redeem(expiring, None) is None
    assert sessions.valid(next(filter(None, results)))


def test_legacy_deck_key_cannot_read_or_change_plugin_config(app, tmp_path):
    store = Scratchpad(tmp_path)
    store.initialize()
    manager = DeckPluginManager(DeckPluginRegistry(tmp_path / "plugins", []), tmp_path,
                                Path(__file__).resolve().parents[2] / "plugins", store.connect)
    manager.initialize()
    browser = client(app)
    paired = browser.post("/api/host/session", json={"code": issue(browser)})
    browser.headers[host.PROOF_HEADER] = paired.headers[host.PROOF_HEADER]
    key = browser.get("/api/setup/deck/plugins/key").json()["key"]
    assert key and manager.authorized(key)
    assert browser.post("/api/deck/plugins/install", json={"plugin_id": "obs-studio"}).status_code == 201
    change = "/api/deck/plugins/obs-studio/config"
    assert browser.put(change, json={"config": {"port": 4456}}).status_code == 200
    remote = client(app)
    remote.headers["X-Vitals-Deck-Key"] = key
    forbidden(remote.put(change, json={"config": {"port": 4457}}))
    listing = remote.get("/api/deck/plugins").json()
    assert not listing["can_manage"] and listing["installed"][0]["config"] == {}
    assert browser.get("/api/deck/plugins").json()["installed"][0]["config"]["port"] == 4456


@pytest.mark.parametrize(("interface", "loopback"), [
    ("100.64.0.2", "127.0.0.1"), ("fd7a:115c:a1e0::2", "::1"),
])
def test_standalone_tailnet_listener_includes_redemption_origin(interface, loopback):
    with patch("backend.main.running_tailnet", return_value={"TailscaleIPs": [interface]}), \
            patch("backend.main.socket.socket") as socket_factory:
        with bound_sockets(interface, 3993):
            addresses = [call.args[0][0] for call in socket_factory.return_value.__enter__.return_value.bind.call_args_list]
            assert addresses == ([interface, "127.0.0.1", loopback] if ":" in interface else [interface, loopback])


@pytest.mark.parametrize("bind,authority", [("::", "[::1]"), ("127.0.0.2", "127.0.0.2")])
def test_bootstrap_logging_and_sidecar_secret(monkeypatch, caplog, bind, authority):
    monkeypatch.delenv("VITALS_HOST_SECRET", raising=False)
    with caplog.at_level(logging.INFO, logger="uvicorn.error"):
        sessions = host.startup_sessions(bind, 4444)
        message, = caplog.messages
        prefix = f"Vitals host session: http://{authority}:4444/#host="
        assert message.startswith(prefix)
        assert sessions.redeem(message.removeprefix(prefix), None)
        caplog.clear()
        monkeypatch.setenv("VITALS_HOST_SECRET", SECRET)
        assert host.startup_sessions("127.0.0.1", 3993).authenticates(SECRET)
        assert not caplog.messages


def test_raw_forward_and_old_plugin_key_do_not_authorize_configuration(app):
    browser = client(app)
    browser.headers.update({"X-Vitals-Deck-Key": SECRET, "X-Vitals-Device-Id": "hub"})
    for method, path in [
        ("GET", "setup/config"), ("PATCH", "setup/config"), ("POST", "setup/agents/token"),
        ("GET", "setup/health/imports"), ("POST", "setup/tailscale/serve"), ("POST", "setup/notifications/test"),
        ("GET", "setup/deck/plugins/key"), ("PUT", "control/power/slots"), ("PUT", "control/power/modes"),
        ("GET", "control/power/plans"), ("POST", "control/webhook/test"), ("PUT", "system/sampling"),
        ("PATCH", "ai/settings"), ("GET", "ai/instructions"), ("PUT", "ai/instructions"),
        ("GET", "alerts/settings"), ("PATCH", "alerts/settings"), ("PATCH", "alerts/task"), ("PATCH", "rates/settings"),
        ("PATCH", "scratchpad/settings"), ("POST", "deck/plugins/install"), ("POST", "deck/plugins/x/toggle"),
        ("PUT", "deck/plugins/x/config"), ("DELETE", "deck/plugins/x"), ("GET", "system/backup"),
        ("POST", "system/backup/inspect"), ("POST", "system/backup/restore"), ("DELETE", "agents/example"),
        ("DELETE", "agents/example/token"),
    ]:
        forbidden(browser.request(method, "/api/" + path))
    for path in ["ai/settings", "ai/status", "control/launchers"]:
        assert browser.get("/api/" + path).status_code == 200
    for path in ["deck", "expenses", "habits", "focus", "focus/timer", "scratchpad/text", "rates/pins",
                 "calendar/events", "ai/chat", "alerts", "control/power"]:
        assert not host.host_only_route("/api/" + path, "POST")
