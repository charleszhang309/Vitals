import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from html import unescape
import json
import os
from pathlib import Path
import re
import stat
from threading import Event
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from backend import agents, deck, main
from mac_agent import desktop_input, keyboard_policy as policy, macos


@pytest.mark.skipif(os.name != "posix", reason="macOS audit uses POSIX file locking")
def test_keyboard_gate_is_local_immediate_and_audit_redacts(tmp_path, monkeypatch):
    monkeypatch.setattr(policy.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(policy, "post_event", lambda: True)
    send = Mock()
    monkeypatch.setattr(desktop_input, "mac_input", send)
    monkeypatch.setattr(desktop_input, "mac_symbolic_hotkey", lambda _: (49, 1 << 20))
    path = tmp_path / "Library/Preferences/org.vitals.desktop/keyboard-control.json"
    path.parent.mkdir(parents=True)
    for setting in [None, b'"true"\n', b"false\n", b"{}"]:
        if setting:
            path.write_bytes(setting)
        with pytest.raises(RuntimeError, match=policy.DISABLED):
            macos.execute_command("deck_keyboard", {"preset": "spotlight"})
    send.assert_not_called()
    path.write_bytes(b"true\n")
    monkeypatch.setattr(policy, "post_event", lambda: False)
    with pytest.raises(RuntimeError, match=policy.NOT_GRANTED):
        macos.execute_command("deck_keyboard", {"preset": "spotlight"})
    monkeypatch.setattr(policy, "post_event", lambda: True)
    log = tmp_path / "Library/Logs/vitals-input.log"
    log.parent.mkdir(parents=True)
    log.write_bytes(b"x" * policy.LOG_LIMIT)
    for params in [{"preset": "spotlight"}, {"shortcut": "cmd+shift+4"}, {"text": "private test text"}]:
        wire = agents.DeckKeyboardCommand(payload=params).payload.model_dump()
        macos.execute_command("deck_keyboard", wire, keyboard_identity=("fixture", "mac"))
    assert send.call_count == 3 and log.with_suffix(".log.old").stat().st_size == policy.LOG_LIMIT
    text = log.read_text()
    assert "private test text" not in text
    rows = [json.loads(line) for line in text.splitlines()]
    assert all(r["hub"] == "fixture" and r["device"] == "mac" and r["time"] for r in rows)
    assert [rows[0]["preset"], rows[1]["hotkey"], rows[2]["text_length"]] == ["spotlight", "cmd+shift+4", 17]
    path.unlink()
    with pytest.raises(RuntimeError, match=policy.DISABLED):
        macos.execute_command("deck_keyboard", {"text": "secret"})


@pytest.mark.skipif(os.name != "posix", reason="macOS CLI uses POSIX file modes")
def test_cli_requires_consent_and_writes_an_owner_only_shared_preference(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(policy.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(policy, "post_event", lambda: True)
    view = (Path(__file__).parents[2] / "desktop/startup/settings.html").read_text(encoding="utf-8")
    risks = tuple(unescape(text) for text in re.findall(r'<li id="kb-risk-[^"]+">([^<]+)</li>', view))
    assert risks == policy.RISK_NOTICE
    path = policy.preference_path()
    monkeypatch.setattr(policy.sys, "argv", ["keyboard_policy", "enable"])
    monkeypatch.setattr("builtins.input", lambda _: "yes")
    assert policy.main() == 1
    assert not path.exists()
    declined_output = capsys.readouterr().out
    assert all(text in declined_output for text in risks)
    monkeypatch.setattr("builtins.input", lambda _: "YES")
    assert policy.main() == 0
    output = capsys.readouterr().out
    assert all(text in output for text in risks)
    assert path.read_bytes() == b"true\n" and stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(output.splitlines()[-1]) == {"keyboard_control_enabled": True, "post_event": True}
    monkeypatch.setattr(policy.sys, "argv", ["keyboard_policy", "disable"])
    assert policy.main() == 0
    assert path.read_bytes() == b"false\n"
    capsys.readouterr()
    monkeypatch.setattr(policy.sys, "argv", ["keyboard_policy", "status"])
    assert policy.main() == 0
    assert json.loads(capsys.readouterr().out) == {"keyboard_control_enabled": False, "post_event": True}


@pytest.mark.skipif(os.name != "posix", reason="macOS audit uses POSIX file locking")
def test_audit_serializes_rotation_and_makes_both_log_generations_private(tmp_path, monkeypatch):
    monkeypatch.setattr(policy.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(policy, "LOG_LIMIT", 4096)
    log = tmp_path / "Library/Logs/vitals-input.log"
    log.parent.mkdir(parents=True)
    prior = b"x" * policy.LOG_LIMIT
    log.write_bytes(prior)
    log.chmod(0o644)

    def write(index):
        policy.audit("hub", f"fixture-{index}", {"preset": "spotlight"})

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(write, range(24)))

    old = log.with_suffix(".log.old")
    assert old.read_bytes() == prior
    assert all(stat.S_IMODE(file.stat().st_mode) == 0o600 for file in (log, old))
    assert {json.loads(row)["device"] for row in log.read_text().splitlines()} == {
        f"fixture-{i}" for i in range(24)
    }


@pytest.mark.skipif(os.name != "posix", reason="macOS audit uses POSIX file modes")
def test_audit_os_error_prevents_dispatch(tmp_path, monkeypatch):
    monkeypatch.setattr(policy.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(policy, "require_enabled", lambda: None)
    send = Mock()
    monkeypatch.setattr(desktop_input, "mac_input", send)
    monkeypatch.setattr(desktop_input, "mac_symbolic_hotkey", lambda _: (49, 1 << 20))
    monkeypatch.setattr(policy.os, "fchmod", Mock(side_effect=OSError("fixture denied")))
    with pytest.raises(RuntimeError, match="^无法写入键盘审计日志$"):
        desktop_input.dispatch_input("macos", preset="spotlight")
    send.assert_not_called()


@pytest.mark.parametrize(("permissions", "reason"), [
    (None, None), ({}, None), ({"keyboard_control_enabled": False, "post_event": True}, policy.DISABLED),
    ({"keyboard_control_enabled": True, "post_event": False}, policy.NOT_GRANTED),
    ({"keyboard_control_enabled": True, "post_event": True}, None),
])
def test_hub_rejects_before_enqueue(permissions, reason):
    registry = agents.AgentRegistry()
    sample = agents.Heartbeat(name="Mac", os="macos", timestamp=datetime.now(timezone.utc),
                              capabilities=["deck_keyboard"], permissions=permissions)
    registry.heartbeat("mac", sample)
    command = agents.DeckKeyboardCommand(payload={"preset": "spotlight"})
    if reason:
        with pytest.raises(HTTPException) as exc:
            registry.enqueue("mac", command)
        assert (exc.value.status_code, exc.value.detail) == (409, reason)
        assert not registry.devices["mac"].commands
    else:
        assert registry.enqueue("mac", command)["status"] == "queued"


def test_burst_limit_includes_completed_agent_commands(monkeypatch):
    now = [100.]
    monkeypatch.setattr(agents, "monotonic", lambda: now[0])
    registry = agents.AgentRegistry()
    registry.heartbeat("mac", agents.Heartbeat(name="Mac", os="macos", timestamp=datetime.now(timezone.utc)))
    cmd = agents.ButtonCommand(action="media_next")
    for _ in range(40):
        registry.enqueue("mac", cmd)
        registry.devices["mac"].commands.clear()
    with pytest.raises(HTTPException) as exc:
        registry.enqueue("mac", cmd)
    assert exc.value.status_code == 429
    now[0] += 1
    registry.enqueue("mac", cmd)


def test_deck_limits_macro_starts_per_ip_and_target(monkeypatch):
    now = [100.]
    monkeypatch.setattr(deck, "monotonic", lambda: now[0])
    app = FastAPI()
    app.state.media_client = None
    store, actions = Mock(), Mock()
    store.read.return_value = {"revision": 0, "source": "hub", "layout": deck.Layout.model_validate(
        {"scenes": [{"id": "test", "title": "Test", "tiles": [{"steps": [{"action": {"id": "mute"}}] * 8}]}]})}
    actions.invoke = AsyncMock(return_value={})
    app.include_router(deck.deck_router(store, actions))
    first = TestClient(app, client=("127.0.0.1", 101))
    other = TestClient(app, client=("127.0.0.2", 102))
    initial = first.get("/api/deck/scene/active").json()["generation"]
    def run(client=first, **fields):
        if not fields.get("step"):
            fields.setdefault("generation", initial)
        return client.post("/api/deck/run", json={"revision": 0, "scene": "test", "slot": 0, **fields})
    for _ in range(56):
        assert run().is_success
    for _ in range(4):
        generation = run(step=0).json()["generation"]
        for step in range(1, 8):
            assert run(step=step, generation=generation).json()["generation"] == generation
    assert run(step=0).status_code == 429
    assert run(step=7, generation=generation).status_code == 409
    assert run(other).is_success
    assert run(target="mac").is_success
    now[0] += 1
    assert run().is_success

    generation = run(step=0).json()["generation"]
    assert run(step=7, generation=generation).status_code == 409
    assert run(step=2, generation=generation).status_code == 409
    now[0] += deck.RUN_RESERVATION_SECONDS
    assert run(step=1, generation=generation).status_code == 409  # Expired continuation.

    now[0] += 1
    for _ in range(58):
        assert run().is_success
    # Tabs share the IP budget. A busy start spends none of it.
    tab = TestClient(app, client=("127.0.0.1", 103))
    generation = run(step=0).json()["generation"]
    busy = run(tab, step=0)
    assert (busy.status_code, busy.json()) == (409, {"detail": "busy"})
    for step in range(1, 8):
        assert run(step=step, generation=generation).is_success
    generation = run(tab, step=0).json()["generation"]
    for step in range(1, 8):
        assert run(tab, step=step, generation=generation).is_success
    assert run(step=1, generation=generation).status_code == 409
    assert run(tab, step=0).status_code == 429


def test_host_origin_and_cors_guard(monkeypatch):
    monkeypatch.setattr(main, "tailnet_dnsname", lambda: "hub.fixture.ts.net")
    async def check():
        downstream = AsyncMock()
        guard = main.PrivateNetwork(downstream, tailnet_listeners={"100.64.0.1"})
        await guard.refresh_dns()
        for host, origin, extras, accepts in [
            ("hub.fixture.ts.net", "https://hub.fixture.ts.net", [], True),
            ("random.other.ts.net", "https://random.other.ts.net", [], False),
            ("unrelated", "https://unrelated", [], False),
            ("hub.fixture.ts.net", "http://hub.fixture.ts.net", [], False),
            ("hub.fixture.ts.net", "https://hub.fixture.ts.net", [(b"host", b"other")], False),
            ("hub.fixture.ts.net", "https://hub.fixture.ts.net", [(b"origin", b"null")], False),
            ("hub.fixture.ts.net", "https://elsewhere.example", [], False),
        ]:
            for protocol in ("http", "websocket"):
                downstream.reset_mock()
                send = AsyncMock()
                scope = {"type": protocol, "method": "GET", "scheme": "https" if protocol == "http" else "wss",
                         "path": "/api/agents", "client": ("100.64.0.2", 1), "server": ("100.64.0.1", 3993), "headers": [
                             (b"host",host.encode()), (b"origin", origin.encode()), *extras]}
                await guard(scope, AsyncMock(), send)
                assert bool(downstream.await_count) == accepts
                if not accepts and protocol == "http":
                    assert not any(k == b"access-control-allow-origin" for k,v in send.await_args_list[0].args[0]["headers"])
    asyncio.run(check())


def test_magicdns_refresh_is_single_nonblocking_and_keeps_good_name(monkeypatch, caplog):
    now = [100.]
    release = Event()
    name = "hub.fixture.ts.net"
    def delayed_lookup():
        assert release.wait(timeout=2)
        return name
    lookup = Mock(side_effect=delayed_lookup)
    monkeypatch.setattr(main, "monotonic", lambda: now[0])
    monkeypatch.setattr(main, "tailnet_dnsname", lookup)
    caplog.set_level("INFO", logger="backend.main")

    async def check():
        guard = main.PrivateNetwork(AsyncMock())
        try:
            accepted = await asyncio.wait_for(asyncio.gather(*(
                guard.accepts_host(host) for host in [name, "foreign.fixture.ts.net"] * 8
            )), 1)
            assert not any(accepted)
        finally:
            release.set()
        await guard.dns_task
        assert lookup.call_count == 1 and await guard.accepts_host(name)

        lookup.side_effect = RuntimeError("Tailscale CLI not found")
        for now[0] in (160, 175):
            assert await guard.accepts_host(name)
            await guard.dns_task
            assert guard.dnsname == name
        assert lookup.call_count == 3
        assert caplog.text.count("Tailscale CLI not found") == 1
        now[0] = 189
        assert not await guard.accepts_host("foreign.fixture.ts.net")
        assert lookup.call_count == 3
        now[0] = 190
        lookup.side_effect = None
        lookup.return_value = "renamed.fixture.ts.net"
        assert await guard.accepts_host(name)
        await guard.dns_task
        assert not await guard.accepts_host(name)
        assert await guard.accepts_host(lookup.return_value)
        assert caplog.text.count("lookup recovered") == 1
    asyncio.run(check())


def test_magicdns_cli_timeout_budget(monkeypatch):
    clock = iter([0, 0, 2.5])
    query = Mock(side_effect=[OSError(), {"Self": {"DNSName": "hub.fixture.ts.net."}, "BackendState": "Running"}])
    monkeypatch.setattr(main, "monotonic", lambda: next(clock))
    monkeypatch.setattr(main, "tailscale_candidates", lambda: ["first", "second"])
    monkeypatch.setattr(main, "tailscale_json", query)
    assert main.tailnet_dnsname() == "hub.fixture.ts.net"
    assert [call.kwargs["timeout"] for call in query.call_args_list] == [3, .5]


def test_serve_rate_identity_uses_last_peer_only_on_verified_local_proxy(monkeypatch):
    name = "hub.fixture.ts.net"
    monkeypatch.setattr(main, "tailnet_dnsname", lambda: name)
    async def check():
        downstream = AsyncMock()
        guard = main.PrivateNetwork(downstream)
        await guard.refresh_dns()
        guard.ingress = {"logged_in": True, "serve_enabled": True, "dns_name": name}
        guard.ingress_expires = float("inf")
        for peer, host, identity in [("127.0.0.1", name, "100.64.0.2"),
                                     ("100.64.0.1", name, None), ("127.0.0.1", "localhost", None)]:
            scope = {"type": "http", "path": "/api/deck/run", "client": (peer, 123), "server": ("127.0.0.1", 3993),
                     "headers": [(b"host", host.encode()), (b"x-forwarded-proto", b"https"),
                                 (b"x-forwarded-for", b"100.64.0.2")]}
            await guard(scope, AsyncMock(), AsyncMock())
            assert scope.get("vitals.client_ip") == identity
        assert downstream.await_count == 1
    asyncio.run(check())


def test_admitted_deck_command_waits_for_agent_capacity_without_double_dispatch(monkeypatch):
    from backend.deck_actions import DeckActions

    actions = Mock()
    actions.agents.enqueue.side_effect = [HTTPException(429, headers={"Retry-After": "1"}), {"id": "sent"}]
    delay = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", delay)
    asyncio.run(DeckActions.remote(actions, "mac", object(), wait=False))
    delay.assert_awaited_once_with(1)
    assert actions.agents.enqueue.call_count == 2
