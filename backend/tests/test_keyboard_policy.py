import asyncio
from datetime import datetime, timezone
import json
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from backend import agents, deck, main
from mac_agent import desktop_input, keyboard_policy as policy, macos


def test_keyboard_gate_is_local_immediate_and_audit_redacts(tmp_path, monkeypatch):
    monkeypatch.setattr(policy.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(policy, "post_event", lambda: True)
    send = Mock()
    monkeypatch.setattr(desktop_input, "mac_input", send)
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


def test_burst_limits_include_completed_agent_commands_and_deck(monkeypatch):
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
    monkeypatch.setattr(deck, "monotonic", lambda: now[0])
    app = FastAPI()
    app.state.media_client = None
    store, actions = Mock(), Mock()
    store.read.return_value = {"revision": 0, "layout": deck.Layout.model_validate(
        {"scenes": [{"id": "test", "title": "Test", "tiles": [{"steps": [{"action": {"id": "mute"}}]}]}]})}
    actions.invoke = AsyncMock(return_value={})
    app.include_router(deck.deck_router(store, actions))
    client = TestClient(app)
    def run():
        return client.post("/api/deck/run", json={"revision": 0, "scene": "test", "slot": 0})
    for _ in range(30):
        assert run().is_success
    assert run().status_code == 429
    now[0] += 1
    assert run().is_success


def test_host_origin_and_cors_guard(monkeypatch):
    monkeypatch.setattr(main, "tailnet_dnsname", lambda: "hub.fixture.ts.net")
    async def check():
        downstream = AsyncMock()
        guard = main.PrivateNetwork(downstream)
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
                         "path": "/api/agents", "client": ("127.0.0.1", 1), "headers": [
                             (b"host",host.encode()), (b"origin", origin.encode()), *extras]}
                await guard(scope, AsyncMock(), send)
                assert bool(downstream.await_count) == accepts
                if not accepts and protocol == "http":
                    assert not any(k == b"access-control-allow-origin" for k,v in send.await_args_list[0].args[0]["headers"])
    asyncio.run(check())
