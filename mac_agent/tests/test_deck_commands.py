from contextlib import closing
from pathlib import Path
import plistlib
from queue import Queue
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from mac_agent import agent, desktop_input, macos
from mac_agent.scene_clock import SceneCommandRejected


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
        ("windows", "maximize_window", ["win"], "up"),
        ("macos", "screenshot_area", ["cmd", "shift"], "4"),
    ]:
        desktop_input.dispatch_input(platform, preset=preset)
        (mac if platform == "macos" else windows).assert_called_with(modifiers, key, None)
    assert desktop_input.MAC_KEYS["space"] == 49
    # kVK_F1 through kVK_F12 in the macOS SDK's HIToolbox/Events.h.
    assert [desktop_input.MAC_KEYS[f"f{i}"] for i in range(1, 13)] == [
        0x7A, 0x78, 0x63, 0x76, 0x60, 0x61, 0x62, 0x64, 0x65, 0x6D, 0x67, 0x6F,
    ]


@pytest.fixture
def symbolic_hotkeys_export(monkeypatch):
    fixtures = plistlib.loads((Path(__file__).parent / "fixtures" / "symbolic_hotkeys.plist").read_bytes())

    def use(name):
        run = Mock(return_value=SimpleNamespace(
            returncode=0, stdout=plistlib.dumps({"AppleSymbolicHotKeys": fixtures[name]}),
        ))
        monkeypatch.setattr(desktop_input.subprocess, "run", run)
        return run

    return use


@pytest.mark.parametrize(("hotkey_id", "default", "custom"), [
    (32, (126, 0x40000), (97, 0x80000)),
    (36, (103, 0), (105, 0x40000)),
    (64, (49, 0x100000), (50, 0x120000)),
    (79, (123, 0x40000), (4, 0x880000)),
    (81, (124, 0x40000), (37, 0x1E0000)),
])
@pytest.mark.parametrize("fixture", ["enabled", "missing", "custom"])
def test_symbolic_hotkeys_match_user_bindings(symbolic_hotkeys_export, fixture, hotkey_id, default, custom):
    run = symbolic_hotkeys_export(fixture)
    assert desktop_input.mac_symbolic_hotkey(hotkey_id) == (custom if fixture == "custom" else default)
    assert run.call_args.args[0] == ["/usr/bin/defaults", "export", "com.apple.symbolichotkeys", "-"]


@pytest.mark.parametrize(("preset", "message"), [
    ("mission_control", "这台 Mac 未启用「调度中心」快捷键"),
    ("show_desktop", "这台 Mac 未启用「显示桌面」快捷键"),
    ("spotlight", "这台 Mac 未启用「聚焦搜索」快捷键"),
    ("desktop_left", "这台 Mac 未启用「左侧桌面」快捷键"),
    ("desktop_right", "这台 Mac 未启用「右侧桌面」快捷键"),
])
def test_disabled_symbolic_hotkeys_do_not_post(symbolic_hotkeys_export, monkeypatch, preset, message):
    symbolic_hotkeys_export("disabled")
    send = Mock()
    monkeypatch.setattr(desktop_input, "mac_input", send)
    monkeypatch.setattr("mac_agent.keyboard_policy.require_enabled", lambda: None)
    with pytest.raises(RuntimeError, match=f"^{message}$"):
        desktop_input.dispatch_input("macos", preset=preset)
    send.assert_not_called()


def test_symbolic_presets_post_one_tap_with_same_hid_source_and_audit_by_name(
    symbolic_hotkeys_export, monkeypatch,
):
    symbolic_hotkeys_export("custom")
    quartz, foundation, audit = Mock(), Mock(), Mock()
    quartz.CGEventSourceCreate.return_value = 101
    quartz.CGEventCreateKeyboardEvent.side_effect = [201, 202]
    libraries = iter((quartz, foundation))
    monkeypatch.setattr(desktop_input.c, "CDLL", lambda _: next(libraries))
    monkeypatch.setattr("mac_agent.keyboard_policy.require_enabled", lambda: None)
    monkeypatch.setattr("mac_agent.keyboard_policy.audit", audit)
    desktop_input.dispatch_input("macos", preset="spotlight")
    quartz.CGEventSourceCreate.assert_called_once_with(1)
    assert [call.args for call in quartz.CGEventCreateKeyboardEvent.call_args_list] == [
        (101, 50, True), (101, 50, False),
    ]
    assert [call.args for call in quartz.CGEventSetFlags.call_args_list] == [
        (201, (1 << 20) | (1 << 17)), (202, (1 << 20) | (1 << 17)),
    ]
    assert [call.args for call in quartz.CGEventPost.call_args_list] == [(0, 201), (0, 202)]
    assert [call.args for call in foundation.CFRelease.call_args_list] == [(201,), (202,), (101,)]
    audit.assert_called_once_with("local", "hub", {"preset": "spotlight"})


@pytest.mark.parametrize(("shortcut", "code", "flags"), [
    ("ctrl+up", 126, 0xA40000),
    ("ctrl+left", 123, 0xA40000),
    ("ctrl+right", 124, 0xA40000),
    ("f11", 103, 0x800000),
    ("shift+pageup", 116, 0x820000),
])
@pytest.mark.parametrize("symbolic", [False, True])
def test_navigation_keys_keep_flags_in_both_events(monkeypatch, shortcut, code, flags, symbolic):
    quartz, foundation = Mock(), Mock()
    quartz.CGEventSourceCreate.return_value = 101
    quartz.CGEventCreateKeyboardEvent.side_effect = [201, 202]
    libraries = iter((quartz, foundation))
    monkeypatch.setattr(desktop_input.c, "CDLL", lambda _: next(libraries))
    modifiers, key = desktop_input.parse_hotkey(shortcut)
    if symbolic:
        native_modifiers = sum(desktop_input.MAC_MOD[modifier] for modifier in modifiers)
        desktop_input.mac_input([], None, None, symbolic_binding=(code, native_modifiers))
    else:
        desktop_input.mac_input(modifiers, key, None)
    quartz.CGEventSourceCreate.assert_called_once_with(1)
    assert [call.args for call in quartz.CGEventCreateKeyboardEvent.call_args_list] == [
        (101, code, True), (101, code, False),
    ]
    assert [call.args for call in quartz.CGEventSetFlags.call_args_list] == [(201, flags), (202, flags)]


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


def test_caffeinate_timer_expiry_and_cleanup(monkeypatch):
    children = [Mock(poll=Mock(return_value=None)) for _ in range(3)]
    popen = Mock(side_effect=children)
    timer = Mock(side_effect=lambda *_: Mock())
    monkeypatch.setattr(macos.subprocess, "Popen", popen)
    monkeypatch.setattr(macos, "Timer", timer)
    with closing(macos.Caffeinate()) as awake:
        assert awake.set("off") is False
        assert awake.set("on", 2) is True
        assert popen.call_args.args == (["/usr/bin/caffeinate", "-di", "-w", str(macos.os.getpid())],)
        seconds, expire = timer.call_args.args
        assert seconds == 120
        expire()
        children[0].terminate.assert_called_once()
        assert awake.active() is False
        assert macos.execute_command("keep_awake", {}, caffeinate=awake) == {"caffeinate": True}
        assert popen.call_args.args[0][1:3] == ["-di", "-w"]
        assert awake.set("toggle") is False
        children[1].terminate.assert_called_once()
        assert awake.set("on", 720) is True
    children[2].terminate.assert_called_once()
    children[2].wait.assert_called_once_with(timeout=2)
    assert awake.active() is False


def test_caffeinate_replaces_deadlines_without_interrupting_protection(monkeypatch):
    child = Mock(poll=Mock(return_value=None))
    popen = Mock(return_value=child)
    monkeypatch.setattr(macos.subprocess, "Popen", popen)
    timers = [Mock(), Mock()]
    timer = Mock(side_effect=timers)
    monkeypatch.setattr(macos, "Timer", timer)
    awake = macos.Caffeinate()
    awake.set("on", 2)
    old_expiry = timer.call_args.args[1]
    guard = Mock(side_effect=SceneCommandRejected("expired"))

    assert awake.set("on", 2, check_fresh=guard) is True
    with pytest.raises(SceneCommandRejected):
        awake.set("on", 4, check_fresh=guard)
    guard.assert_called_once()
    assert awake.set("on", 4) is True
    assert timer.call_args.args[0] == 240
    timers[0].cancel.assert_called_once()
    old_expiry()
    assert awake.active()
    popen.assert_called_once()
    child.terminate.assert_not_called()
    child.wait.assert_not_called()
    child.kill.assert_not_called()
    assert awake.set("on", 0) is True
    timers[1].cancel.assert_called_once()
    timer.call_args.args[1]()
    child.terminate.assert_not_called()
    awake.close()


@pytest.mark.parametrize("action", ["off", "toggle"])
def test_caffeinate_finishes_a_committed_stop_after_expiry(action):
    operations = Mock()
    child = operations.child
    child.poll.return_value = None

    def terminate():
        operations.guard.side_effect = SceneCommandRejected("expired")

    child.terminate.side_effect = terminate
    child.wait.side_effect = [macos.subprocess.TimeoutExpired("caffeinate", 2), 0]
    awake = macos.Caffeinate()
    awake.process = child

    assert awake.set(action, check_fresh=operations.guard) is False
    assert not awake.active()
    assert [entry for entry in operations.mock_calls if entry != call.child.poll()] == [
        call.guard(), call.child.terminate(), call.child.wait(timeout=2), call.child.kill(), call.child.wait(),
    ]


@pytest.mark.parametrize("expired", [False, True])
def test_caffeinate_checks_freshness_immediately_before_spawning(monkeypatch, expired):
    operations = Mock()
    operations.child.poll.return_value = 0
    operations.spawn.return_value.poll.return_value = None
    if expired:
        operations.guard.side_effect = SceneCommandRejected("expired")
    monkeypatch.setattr(macos.subprocess, "Popen", operations.spawn)
    awake = macos.Caffeinate()
    awake.process = operations.child

    if expired:
        with pytest.raises(SceneCommandRejected, match="expired"):
            awake.set("on", 2, check_fresh=operations.guard)
        assert [entry[0] for entry in operations.mock_calls] == ["child.poll", "guard"]
    else:
        assert awake.set("on", 2, check_fresh=operations.guard) is True
        assert [entry[0] for entry in operations.mock_calls] == ["child.poll", "guard", "spawn"]
        assert operations.spawn.call_args.args == (["/usr/bin/caffeinate", "-di", "-w", str(macos.os.getpid())],)
        awake.close()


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
