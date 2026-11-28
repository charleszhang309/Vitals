from contextlib import closing
from queue import Queue
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mac_agent import agent, desktop_input, macos


def test_new_presets_dispatch_on_supported_platforms(monkeypatch):
    monkeypatch.setattr("mac_agent.keyboard_policy.require_enabled", lambda: None)
    monkeypatch.setattr("mac_agent.keyboard_policy.audit", lambda *args: None)
    windows, mac = Mock(), Mock()
    monkeypatch.setattr(desktop_input, "windows_input", windows)
    monkeypatch.setattr(desktop_input, "mac_input", mac)
    for platform, preset, modifiers, key in [
        ("windows", "task_manager", ["ctrl", "shift"], "escape"),
        ("windows", "snipping_tool", ["win", "shift"], "s"),
        ("windows", "show_desktop", ["win"], "d"),
        ("macos", "show_desktop", ["cmd"], "f3"),
        ("windows", "maximize_window", ["win"], "up"),
        ("macos", "spotlight", ["cmd"], "space"),
        ("macos", "screenshot_area", ["cmd", "shift"], "4"),
    ]:
        desktop_input.dispatch_input(platform, preset=preset)
        (mac if platform == "macos" else windows).assert_called_with(modifiers, key, None)
    assert desktop_input.MAC_KEYS["space"] == 49
    # kVK_F1 through kVK_F12 in the macOS SDK's HIToolbox/Events.h.
    assert [desktop_input.MAC_KEYS[f"f{i}"] for i in range(1, 13)] == [
        0x7A, 0x78, 0x63, 0x76, 0x60, 0x61, 0x62, 0x64, 0x65, 0x6D, 0x67, 0x6F,
    ]


def test_text_stops_at_the_next_chunk_when_keyboard_control_is_disabled(monkeypatch):
    quartz = Mock()
    foundation = Mock()
    libraries = iter((quartz, foundation))
    monkeypatch.setattr(desktop_input.c, "CDLL", lambda _: next(libraries))
    check = Mock(side_effect=[None, RuntimeError("Deck 键盘控制已关闭")])
    monkeypatch.setattr("mac_agent.keyboard_policy.require_enabled", check)

    with pytest.raises(RuntimeError, match="Deck 键盘控制已关闭"):
        desktop_input.mac_input([], None, "x" * 19 + "🍎" + "y" * 20)

    assert check.call_count == 2
    assert quartz.CGEventPost.call_count == 2  # Key down and up for the first chunk only.
    assert [call.args[1] for call in quartz.CGEventKeyboardSetUnicodeString.call_args_list] == [19, 19]


def test_mac_url_and_clipboard_use_native_programs(monkeypatch):
    run = Mock()
    monkeypatch.setattr(macos.subprocess, "run", run)
    url = "https://example.test/path?q=a&b=%20"
    macos.execute_command("open_url", {"url": url})
    run.assert_called_once_with(["open", url], check=True, timeout=10)
    text = " 新行\n\t🍎 "
    macos.execute_command("clipboard_set", {"text": text})
    args, kwargs = run.call_args
    assert args == (["pbcopy"],)
    assert kwargs["input"] == text.encode("utf-8") and kwargs["check"]


@pytest.mark.parametrize(("action", "payload"), [
    ("open_url", {"url": "file:///private/test"}),
    ("open_url", {"url": "https://example.test\x85/end"}),
    ("open_url", {"url": "\x00https://example.test/"}),
    ("open_url", {"url": "https:///missing"}),
    ("open_url", {"url": "https://example.test", "extra": 1}),
    ("clipboard_set", {"text": ""}),
    ("clipboard_set", {"text": "x" * 20001}),
    ("clipboard_set", {"text": False}),
    ("keep_awake", {"minutes": True}),
    ("keep_awake", {"action": "invalid"}),
    ("keep_awake", {"minutes": 721}),
    ("keep_awake", {"extra": 1}),
], ids=["scheme", "whitespace", "control", "missing-host", "url-extra", "empty-text", "long-text",
        "text-type", "minutes-type", "unknown-action", "minutes-range", "awake-extra"])
def test_agent_revalidates_deck_commands(action, payload, monkeypatch):
    run, popen = Mock(), Mock()
    monkeypatch.setattr(macos.subprocess, "run", run)
    monkeypatch.setattr(macos.subprocess, "Popen", popen)
    with pytest.raises(ValueError):
        macos.execute_command(action, payload, caffeinate=macos.Caffeinate())
    run.assert_not_called()
    popen.assert_not_called()


def test_caffeinate_timer_replacement_expiry_and_cleanup(monkeypatch):
    children = [Mock(poll=Mock(return_value=None)) for _ in range(4)]
    popen = Mock(side_effect=children)
    monkeypatch.setattr(macos.subprocess, "Popen", popen)
    with closing(macos.Caffeinate()) as awake:
        assert awake.set("off") is False
        awake.toggle()
        assert awake.set("on", 2) is True
        children[0].terminate.assert_called_once()
        assert popen.call_args.args == (["/usr/bin/caffeinate", "-di", "-t", "120"],)
        children[1].poll.return_value = 0
        assert awake.active() is False
        assert macos.execute_command("keep_awake", {}, caffeinate=awake) == {"caffeinate": True}
        assert popen.call_args.args == (["/usr/bin/caffeinate", "-di"],)
        assert awake.set("toggle") is False
        children[2].terminate.assert_called_once()
        assert awake.set("on", 720) is True
    children[3].terminate.assert_called_once()
    children[3].wait.assert_called_once_with(timeout=2)
    assert awake.active() is False


def test_agent_advertises_capabilities_and_reports_actual_state_once(tmp_path, monkeypatch):
    child = Mock(poll=Mock(return_value=None))
    popen = Mock(return_value=child)
    monkeypatch.setattr(macos.subprocess, "Popen", popen)
    monkeypatch.setattr(agent.keyboard_policy, "status", lambda: {
        "keyboard_control_enabled": False, "post_event": True,
    })
    monkeypatch.setattr(agent.screenshot, "screen_recording_allowed", lambda: True)
    client = Mock()
    client.post.return_value.json.return_value = {"commands": []}
    config = SimpleNamespace(device_id="test-mac", device_name="Test Mac")
    with closing(macos.Caffeinate()) as awake:
        publisher = agent.SnapshotPublisher(client, config, awake, Queue())
        command = {"id": "deck1", "action": "keep_awake", "payload": {"action": "toggle"}}
        agent.process_commands(client, config, [command, command], tmp_path, awake, None, publisher, None)
        receipt, heartbeat = client.post.call_args_list
        assert receipt.kwargs["json"] == {"ok": True, "message": "已完成", "value": True}
        assert heartbeat.kwargs["json"]["caffeinate"] is True
        assert heartbeat.kwargs["json"]["permissions"] == {
            "keyboard_control_enabled": False, "post_event": True, "screen_recording": True,
        }
        assert set(heartbeat.kwargs["json"]["capabilities"]) >= {"open_url", "keep_awake", "clipboard_set"}
        popen.assert_called_once()
