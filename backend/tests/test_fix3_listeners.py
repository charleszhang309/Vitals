import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from backend import main, setup_api
from backend.config import load_settings
from backend.tailnet_listeners import TailnetListeners
from backend.tests.hostauth import host_client


@pytest.mark.parametrize("rule,expected", [
    ("matching", False), ("wrong-port", True), ("none", True), ("public", True),
    ("offline", True), ("unavailable", True), ("unknown", True),
])
def test_loopback_upgrade_checks_private_serve_once(tmp_path, monkeypatch, caplog, rule, expected):
    path = tmp_path / "hub-settings.json"
    path.write_text(json.dumps({"host": "::1", "port": 4141, "sampling_mode": "eco"}))
    dns = "hub.fixture.ts.net"
    candidates = Mock(return_value=[] if rule == "unavailable" else ["cli"])
    monkeypatch.setattr(setup_api, "tailscale_candidates", candidates)
    def inspect(exe, *args):
        if args == ("status", "--json"):
            return {"BackendState": "Running", "Self": {"Online": rule != "offline", "DNSName": dns}}
        assert args == ("serve", "status", "--json")
        if rule == "unknown":
            raise OSError()
        proxy_port = 4242 if rule == "wrong-port" else 4141
        return {"TCP": {"443": {"HTTPS": True}}, "AllowFunnel": {dns + ":443": rule == "public"},
                "Web": {dns + ":443": {"Handlers": {} if rule == "none" else {
                    "/": {"Proxy": f"http://127.0.0.1:{proxy_port}"}}}}}
    monkeypatch.setattr(setup_api, "tailscale_json", inspect)
    with caplog.at_level(logging.INFO):
        app = main.create_app(config_path=path, data_dir=tmp_path / "state")
    assert f"local_only={expected}" in caplog.text
    assert json.loads(path.read_bytes()) == {"host": "::1", "port": 4141, "sampling_mode": "eco", "local_only": expected}
    assert load_settings(path, migrate_local_only=True).local_only is expected
    candidates.assert_called_once()
    if expected:
        assert host_client(app, base_url="http://127.0.0.1:4141").get("/", headers={"X-Forwarded-Proto": "https"}).status_code == 403


def test_migration_preserves_saved_port_when_cli_overrides_it(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    path.write_text('{"host":"127.0.0.1","port":"invalid"}')
    monkeypatch.setattr(setup_api, "tailscale_candidates", lambda: ())
    status = Mock(return_value=(None, {"serve_enabled": False}))
    monkeypatch.setattr(setup_api, "tailscale_status", status)
    assert load_settings(path, migrate_local_only=True, port_override=4242).local_only
    status.assert_called_once_with((), 4242)
    assert json.loads(path.read_bytes())["port"] == "invalid"


def test_concurrent_local_only_edit_wins_migration(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    path.write_text('{"host":"127.0.0.1"}')
    def status(*args):
        path.write_text('{"host":"127.0.0.1","local_only":true}')
        return None, {"serve_enabled": True}
    monkeypatch.setattr(setup_api, "tailscale_candidates", lambda: ())
    monkeypatch.setattr(setup_api, "tailscale_status", status)
    assert load_settings(path, migrate_local_only=True).local_only


@pytest.mark.parametrize("local_only", [False, True])
def test_hub_starts_on_loopback_before_tailscale(tmp_path, monkeypatch, local_only):
    from backend import foreground_macos
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"local_only": local_only}))
    args = SimpleNamespace(config=path, port=None, host=None, data_dir=tmp_path, desktop_stdio=False)
    discover = Mock(return_value=[])
    monkeypatch.setattr(main, "discover_tailnet_addresses", discover)
    listener = MagicMock()
    listener.getsockname.return_value = ("127.0.0.1", 3993)
    factory = MagicMock()
    factory.return_value.__enter__.return_value = listener
    monkeypatch.setattr(main.socket, "socket", factory)
    monkeypatch.setattr(main, "create_app", Mock())
    server = Mock(tailnet=None)
    monkeypatch.setattr(main, "HubServer", Mock(return_value=server))
    monkeypatch.setattr(foreground_macos, "run_hub_server", lambda hub, sockets: hub.run(sockets=sockets))
    main.run_hub(args)
    listener.bind.assert_called_once_with(("127.0.0.1", 3993))
    server.run.assert_called_once_with(sockets=[listener])
    assert isinstance(server.tailnet, TailnetListeners) is (not local_only)
    assert discover.call_count == int(not local_only)


@pytest.mark.parametrize(("host", "ip", "other"), [
    ("0.0.0.0", "100.64.0.6", "100.64.0.7"), ("::", "fd7a:115c:a1e0::6", "fd7a:115c:a1e0::7"),
])
def test_late_listener_retries_rebinds_and_stops(monkeypatch, host, ip, other):
    async def check():
        unsafe = ["0.0.0.0", "::", "127.0.0.1", "192.168.1.1", "invalid"]
        discover = Mock(side_effect=[unsafe] * 4 + [[ip, *unsafe], [ip]])
        allowed = set()
        listeners = TailnetListeners(3993, discover, lambda ips: main.selected_tailnet_addresses(host, ips), allowed, set())
        first, replacement, loopback = Mock(), Mock(), Mock()
        listeners.bind = AsyncMock(side_effect=[OSError("interface not ready"), first, replacement])
        sleep = AsyncMock()
        monkeypatch.setattr(asyncio, "sleep", sleep)
        sock = Mock()
        sock.getsockname.return_value = ("127.0.0.1", 3993)
        listeners.start(SimpleNamespace(servers=[loopback]), [sock])
        await listeners.retry
        assert [call.args[0] for call in sleep.await_args_list] == [5, 10, 20, 40, 60, 60]
        assert allowed == {ip}
        assert listeners.retry.done()
        sampled = listeners.latest + 1
        await listeners.refresh([other, *unsafe], sampled)
        await listeners.refresh([ip], sampled - 1)
        assert allowed == {other}
        first.close.assert_called_once()
        assert [call.args[0] for call in listeners.bind.await_args_list] == [ip, ip, other]
        assert discover.call_count == 6
        await listeners.refresh([], sampled + 1)
        replacement.close.assert_called_once()
        assert not allowed and not listeners.retry.done()
        await listeners.stop()
        assert listeners.retry.cancelled()
        loopback.close.assert_not_called()
    asyncio.run(check())


def test_network_settings_refresh_uses_existing_status_sample(monkeypatch, tmp_path):
    path = tmp_path / "settings.json"
    app = main.create_app(config_path=path, data_dir=tmp_path / "state")
    app.state.refresh_tailnet_listeners = AsyncMock()
    status = Mock(return_value=(None, {"ip_addresses": ["100.64.0.6"], "logged_in": True, "serve_enabled": False}))
    monkeypatch.setattr(setup_api, "tailscale_status", status)
    monkeypatch.setattr(setup_api, "tailscale_candidates", lambda: ())
    assert host_client(app).get("/api/setup/tailscale").status_code == 200
    assert app.state.refresh_tailnet_listeners.await_args.args[0] == ["100.64.0.6"]
    status.assert_called_once_with((), 3993)


def test_rebound_socket_uses_existing_hub_protocol_and_closes_on_error(monkeypatch):
    async def check():
        listeners = TailnetListeners(4141, Mock(), set, set(), set())
        hub = Mock()
        listeners.hub = hub
        loop = asyncio.get_running_loop()
        register = AsyncMock(side_effect=[Mock(), OSError("socket registration failed")])
        monkeypatch.setattr(loop, "create_server", register)
        socket = Mock()
        monkeypatch.setattr(main.socket, "socket", Mock(return_value=socket))
        await listeners.bind("100.64.0.6")
        socket.bind.assert_called_once_with(("100.64.0.6", 4141))
        protocol = register.await_args.args[0]
        assert register.await_args.kwargs["sock"] is socket
        assert protocol() is hub.config.http_protocol_class.return_value
        hub.config.http_protocol_class.assert_called_once_with(config=hub.config, server_state=hub.server_state,
                                                               app_state=hub.lifespan.state)
        with pytest.raises(OSError):
            await listeners.bind("100.64.0.7")
        socket.close.assert_called_once()
    asyncio.run(check())
