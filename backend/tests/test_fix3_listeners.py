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


@pytest.mark.parametrize("saved,override,local_only", [("invalid", 4242, True), (3993, 4242, False), (3993, 3993, False)])
def test_migration_preserves_saved_port_when_cli_overrides_it(tmp_path, monkeypatch, saved, override, local_only):
    path = tmp_path / "settings.json"
    original = json.dumps({"host": "127.0.0.1", "port": saved}).encode()
    path.write_bytes(original)
    monkeypatch.setattr(setup_api, "tailscale_candidates", lambda: ())
    status = Mock(return_value=(None, {"serve_enabled": True}))
    monkeypatch.setattr(setup_api, "tailscale_status", status)
    settings = load_settings(path, migrate_local_only=True, port_override=override)
    assert settings.port == override and settings.local_only is local_only
    if saved == "invalid":
        status.assert_not_called()
    else:
        status.assert_called_once_with((), saved)
    assert path.read_bytes() == original
    assert not path.with_suffix(".json.lock").exists()


@pytest.mark.parametrize("failure", ["config_file_lock", "replace_config_document"])
@pytest.mark.parametrize("serve", [True, False])
def test_migration_write_failure_keeps_policy_in_memory(tmp_path, monkeypatch, caplog, failure, serve):
    from backend import config
    path = tmp_path / "settings.json"
    original = b'{"host":"127.0.0.1"}'
    path.write_bytes(original)
    monkeypatch.setattr(setup_api, "tailscale_candidates", lambda: ())
    monkeypatch.setattr(setup_api, "tailscale_status", lambda *_: (None, {"serve_enabled": serve}))
    monkeypatch.setattr(config, failure, Mock(side_effect=PermissionError()))
    assert load_settings(path, migrate_local_only=True).local_only is (not serve)
    assert "in memory" in caplog.text and path.read_bytes() == original


def test_concurrent_local_only_edit_wins_migration(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    path.write_text('{"host":"127.0.0.1"}')
    def status(*args):
        path.write_text('{"host":"127.0.0.1","local_only":true}')
        return None, {"serve_enabled": True}
    monkeypatch.setattr(setup_api, "tailscale_candidates", lambda: ())
    monkeypatch.setattr(setup_api, "tailscale_status", status)
    assert load_settings(path, migrate_local_only=True).local_only


def test_repeated_migration_conflicts_use_latest_readable_config(tmp_path, monkeypatch, caplog):
    from backend import config
    path = tmp_path / "settings.json"
    path.write_text('{"host":"127.0.0.2","port":3993}')
    def status(_, port):
        return None, {"serve_enabled": port == 3993}
    def concurrent_save(*args, **kwargs):
        path.write_text('{"host":"127.0.0.2","port":4141}')
        raise config.ConfigChanged()
    monkeypatch.setattr(setup_api, "tailscale_candidates", lambda: ())
    monkeypatch.setattr(setup_api, "tailscale_status", status)
    monkeypatch.setattr(config, "replace_config_document", concurrent_save)
    running = load_settings(path, migrate_local_only=True)
    assert running.port == 4141 and running.local_only and "in memory" in caplog.text
    view = setup_api.config_view(load_settings(path), running)
    assert view["local_only"] and not view["restart_required"]
    assert "local_only" not in json.loads(path.read_bytes())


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
    if not local_only:
        assert main.create_app.return_value.state.tailnet is server.tailnet
    assert discover.call_count == int(not local_only)


@pytest.mark.parametrize(("host", "ip", "other"), [
    ("0.0.0.0", "100.64.0.6", "100.64.0.7"), ("::", "fd7a:115c:a1e0::6", "fd7a:115c:a1e0::7"),
])
def test_late_listener_retries_rebinds_and_stops(monkeypatch, host, ip, other):
    async def check():
        unsafe = ["0.0.0.0", "::", "127.0.0.1", "192.168.1.1", "invalid"]
        discover = Mock(side_effect=[unsafe] * 4 + [[ip, *unsafe], [ip], [other, *unsafe]])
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
        listeners.observe_interfaces([{"addresses": [ip]}])
        assert listeners.recheck is None
        listeners.observe_interfaces([{"addresses": [other]}])
        await listeners.recheck
        await listeners.refresh([ip], listeners.latest - 1)
        assert allowed == {other}
        first.close.assert_called_once()
        assert [call.args[0] for call in listeners.bind.await_args_list] == [ip, ip, other]
        assert discover.call_count == 7
        await listeners.refresh([], listeners.latest + 1)
        replacement.close.assert_called_once()
        assert not allowed and not listeners.retry.done()
        await listeners.stop()
        assert listeners.retry.cancelled()
        loopback.close.assert_not_called()
    asyncio.run(check())


@pytest.mark.parametrize("ip,other", [
    ("100.64.0.6", "100.64.0.7"), ("fd7a:115c:a1e0::6", "fd7a:115c:a1e0::7"),
])
def test_monitor_rechecks_explicit_listener_only_on_relevant_changes(ip, other):
    async def check():
        discover = Mock(side_effect=[[other], [ip, other]])
        allowed = {ip}
        select = Mock(side_effect=lambda ips: main.selected_tailnet_addresses(ip, ips))
        listeners = TailnetListeners(3993, discover, select, allowed, {ip})
        original, replacement, sock = Mock(), Mock(), Mock()
        sock.getsockname.return_value = (ip, 3993)
        listeners.bind = AsyncMock(return_value=replacement)
        listeners.start(SimpleNamespace(servers=[original]), [sock])
        monitor = main.HubMonitor(main.Settings())
        monitor.tailnet = listeners

        def publish(*addresses):
            monitor.publish({"network": {"interfaces": [{"addresses": list(addresses)}]}})

        publish(ip)
        publish(ip)
        assert select.call_count == 1
        publish(ip, other, "192.168.1.2")
        assert listeners.recheck is None and listeners.retry is None
        discover.assert_not_called()
        publish(other)
        await listeners.recheck
        original.close.assert_called_once()
        assert not allowed and not listeners.retry.done()
        listeners.bind.assert_not_awaited()
        publish(ip, other)
        await listeners.recheck
        listeners.bind.assert_awaited_once_with(ip)
        assert allowed == {ip} and listeners.retry is None
        await listeners.stop()
        publish(other)
        assert listeners.recheck.done() and discover.call_count == 2
        replacement.close.assert_called_once()

    asyncio.run(check())


@pytest.fixture
def listener_delays(monkeypatch):
    delays = []
    wait_for = asyncio.wait_for

    async def expire(waiter, timeout):
        delays.append(timeout)
        return await wait_for(waiter, 0)

    monkeypatch.setattr(asyncio, "wait_for", expire)
    return delays


@pytest.mark.parametrize("catches_up", [True, False])
def test_stale_status_after_interface_change_has_bounded_rechecks(listener_delays, catches_up):
    async def check():
        old, new = "100.64.0.1", "100.64.0.2"
        discover = Mock(side_effect=[[old], [old], [new]] if catches_up else [[old]] * 5)
        listeners = TailnetListeners(3993, discover, set, {old}, {old})
        original, sock = Mock(), Mock()
        sock.getsockname.return_value = (old, 3993)
        listeners.start(SimpleNamespace(servers=[original]), [sock])
        listeners.bind = AsyncMock(return_value=Mock())
        listeners.observe_interfaces([{"addresses": [old]}])
        assert listeners.recheck is None
        listeners.observe_interfaces([{"addresses": [new]}])
        await listeners.recheck
        assert listener_delays == ([2, 5] if catches_up else [2, 5, 15, 30])
        assert discover.call_count == 1 + len(listener_delays)
        assert listeners.retry is None
        if catches_up:
            assert listeners.allowed == {new}
            original.close.assert_called_once()
            listeners.bind.assert_awaited_once_with(new)
        else:
            assert listeners.allowed == {old}
            original.close.assert_not_called()
            listeners.bind.assert_not_awaited()
        listeners.observe_interfaces([{"addresses": [new]}])
        assert listeners.recheck.done()
        await listeners.stop()

    asyncio.run(check())


def test_listener_backoff_wakes_on_change_and_cancels_on_stop(monkeypatch):
    async def check():
        old, interim, current = "100.64.0.1", "100.64.0.2", "100.64.0.3"
        listeners = TailnetListeners(3993, Mock(), set, {old}, {old})
        sock = Mock()
        sock.getsockname.return_value = (old, 3993)
        listeners.start(SimpleNamespace(servers=[Mock()]), [sock])
        listeners.bind = AsyncMock()
        lookup = AsyncMock(return_value=[old])
        monkeypatch.setattr(asyncio, "to_thread", lookup)
        listeners.observe_interfaces([{"addresses": [interim]}])
        await asyncio.sleep(0)
        assert lookup.await_count == 1 and not listeners.recheck.done()
        listeners.observe_interfaces([{"addresses": [current]}])
        await asyncio.sleep(0)
        assert lookup.await_count == 2 and not listeners.recheck.done()
        await listeners.stop()
        assert listeners.recheck.cancelled()
        listeners.bind.assert_not_awaited()

    asyncio.run(check())


def test_interface_changes_coalesce_and_only_verified_addresses_bind(monkeypatch, listener_delays):
    async def check():
        old, interim, current, unverified = ("100.64.0.1", "100.64.0.2", "100.64.0.3", "100.64.0.4")
        allowed = {old}
        listeners = TailnetListeners(3993, Mock(), lambda ips: main.selected_tailnet_addresses("0.0.0.0", ips),
                                     allowed, {old})
        sock = Mock()
        sock.getsockname.return_value = (old, 3993)
        listeners.start(SimpleNamespace(servers=[Mock()]), [sock])
        listeners.bind = AsyncMock(return_value=Mock())

        async def discover(_):
            if lookup.await_count == 1:
                listeners.observe_interfaces([{"addresses": [current, unverified]}])
                return [interim]
            return [current]

        lookup = AsyncMock(side_effect=discover)
        monkeypatch.setattr(asyncio, "to_thread", lookup)
        listeners.observe_interfaces([{"addresses": [interim]}])
        await listeners.recheck
        assert listener_delays == [2, 5, 15, 30]
        assert lookup.await_count == 2 + len(listener_delays) and allowed == {current}
        listeners.bind.assert_awaited_once_with(current)
        listeners.observe_interfaces([{"addresses": [unverified, current]}])
        assert listeners.recheck.done()
        listeners.observe_interfaces([])
        await listeners.stop()
        assert listeners.recheck.cancelled() and not allowed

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
