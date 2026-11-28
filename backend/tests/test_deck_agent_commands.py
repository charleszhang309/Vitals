from datetime import datetime, timezone

from fastapi import HTTPException
from pydantic import ValidationError
import pytest

from backend.agents import AgentRegistry, ClipboardSetCommand, Heartbeat, KeepAwakeCommand, OpenUrlCommand


@pytest.mark.parametrize(("command", "payload", "message"), [
    (OpenUrlCommand, {"url": "https://example.test/path"}, "此设备不支持打开网址"),
    (KeepAwakeCommand, {"action": "on", "minutes": 5}, "此设备不支持保持唤醒"),
    (ClipboardSetCommand, {"text": " 文字\n"}, "此设备不支持剪贴板写入"),
])
def test_deck_command_delivery_requires_capability(command, payload, message):
    registry = AgentRegistry()
    device = Heartbeat(name="Test Mac", os="macos", timestamp=datetime.now(timezone.utc))
    registry.heartbeat("mac", device)
    request = command(payload=payload)
    with pytest.raises(HTTPException) as error:
        registry.enqueue("mac", request)
    assert (error.value.status_code, error.value.detail) == (409, message)
    device.capabilities.append(request.action)
    registry.heartbeat("mac", device)
    receipt = registry.enqueue("mac", request)
    assert registry.heartbeat("mac", device)["commands"] == [
        {"id": receipt["id"], "action": request.action, "payload": payload},
    ]


@pytest.mark.parametrize(("command", "payload"), [
    (OpenUrlCommand, {"url": "https:///missing"}),
    (OpenUrlCommand, {"url": "https://example.test/\x7f"}),
    (OpenUrlCommand, {"url": b"https://example.test"}),
    (KeepAwakeCommand, {"minutes": "1"}),
    (KeepAwakeCommand, {"minutes": True}),
    (KeepAwakeCommand, {"action": "toggle", "unexpected": 1}),
    (ClipboardSetCommand, {"text": ""}),
    (ClipboardSetCommand, {"text": "x" * 20001}),
], ids=["no-host", "control", "url-type", "minutes-string", "minutes-bool", "extra", "empty", "long"])
def test_agent_command_models_reject_invalid_payloads(command, payload):
    with pytest.raises(ValidationError):
        command(payload=payload)
