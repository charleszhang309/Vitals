from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from io import BytesIO
import json
import shutil
import subprocess
import sys
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
from PIL import Image
import pytest

from mac_agent import agent, clipboard_transfer as transfer, scene_control
from mac_agent.core_audio import AudioPropertyError, CoreAudio


HUB_ZERO_MS = 2_000_000_000_000
CURRENT_EPOCH = "a" * 32


def scene_command(identifier, action, payload, generation=1, *, epoch=CURRENT_EPOCH, deadline=106):
    return {"id": identifier, "action": action, "payload": payload, "scene_epoch": epoch,
            "scene_generation": generation, "scene_deadline_ms": HUB_ZERO_MS + deadline * 1000}


def test_agent_clipboard_uses_authenticated_client_and_pasteboard(tmp_path, monkeypatch):
    board = Mock()
    kit = SimpleNamespace(NSPasteboard=Mock(generalPasteboard=lambda: board), NSPasteboardTypeString="string",
                          NSPasteboardTypePNG="png")
    monkeypatch.setitem(sys.modules, "AppKit", kit)
    monkeypatch.setitem(sys.modules, "Foundation", SimpleNamespace(NSData=Mock(dataWithBytes_length_=lambda b, n: b)))
    monkeypatch.setitem(sys.modules, "objc", SimpleNamespace(autorelease_pool=nullcontext))
    data = BytesIO()
    Image.new("RGBA", (4, 3)).save(data, "PNG")
    reports = []
    def hub(request):
        assert request.headers["authorization"] == "Bearer test"
        if request.method == "GET":
            assert request.url.path == "/api/agents/mac/commands/image/clipboard-image"
            return httpx.Response(200, content=data.getvalue())
        reports.append(request.content)
        return httpx.Response(204)
    commands = [{"id": "text", "action": "clipboard_set", "payload": {"kind": "text", "text": "私人文字"}},
                {"id": "image", "action": "clipboard_set", "payload": {"kind": "image", "item_id": 2}}]
    with httpx.Client(base_url="http://hub", headers={"Authorization": "Bearer test"}, transport=httpx.MockTransport(hub)) as client:
        agent.process_commands(client, SimpleNamespace(device_id="mac"), commands * 2, tmp_path, None, None, None, None)
    board.setString_forType_.assert_called_once_with("私人文字", "string")
    png, kind = board.setData_forType_.call_args.args
    assert Image.open(BytesIO(png)).size == (4, 3) and kind == "png"
    assert len(reports) == 2 and all(b'"ok":true' in r for r in reports)
    assert "私人文字" not in (tmp_path / "command-receipts.json").read_text(encoding="utf-8")


def test_agent_limits_untrusted_download(monkeypatch):
    writer = Mock()
    monkeypatch.setattr(transfer, "write_mac", writer)
    monkeypatch.setattr(transfer, "PNG_BYTES", 10)
    with httpx.Client(base_url="http://hub", transport=httpx.MockTransport(lambda _: httpx.Response(200, content=b"x"*11))) as client:
        with pytest.raises(transfer.ClipboardTooLarge):
            transfer.receive({"kind": "image", "item_id": 2}, client, "mac", "id")
    writer.assert_not_called()


def test_agent_scene_current_device_compare_and_command_result(tmp_path, monkeypatch):
    audio = CoreAudio.__new__(CoreAudio)
    state = {"volume": .30, "default": 12}
    audio.read = Mock(side_effect=lambda _, field, *_args: state["default"] if field == "dOut" else state["volume"])
    audio.write = Mock(side_effect=lambda *_args, **_kwargs: state.update(volume=.44))
    audio.property_settable = Mock(return_value=True)
    monkeypatch.setattr(scene_control.macos, "core_audio", lambda: audio)
    client = Mock()
    publisher, invalidate = Mock(), Mock()
    params = {"field": "percent", "expected": {"value": 30, "identity": "coreaudio:12"}, "value": 43}
    commands = [scene_command("read", "scene_read", {"field": "percent"}),
                scene_command("write", "scene_write", params)]
    inbox = agent.SceneInbox()
    monkeypatch.setattr(agent, "monotonic", lambda: 100)
    inbox.observe_hub(CURRENT_EPOCH, HUB_ZERO_MS + 100_000, 100, 100)
    inbox.put_nowait(commands * 2)
    agent.process_commands(client, SimpleNamespace(device_id="mac"), inbox.get_nowait(), tmp_path, None, None,
                           publisher, None, invalidate, inbox)
    assert client.post.call_args_list[0].kwargs["json"]["value"] == {"value": 30, "identity": "coreaudio:12"}
    assert client.post.call_args_list[1].kwargs["json"]["value"] == {"value": 44, "identity": "coreaudio:12"}
    publisher.control.assert_called_once_with({"volume": {"percent": 44}})
    invalidate.assert_called_once()
    assert not scene_control.write(params)  # Volume drift.
    state.update(volume=.30, default=34)
    assert not scene_control.write(params)  # Default endpoint changed.
    audio.read.side_effect = [12, .30, 34]  # Default changes during native comparison.
    assert not scene_control.write(params)
    assert audio.write.call_count == 1
    assert audio.write.call_args.args[0] == 12


@pytest.mark.parametrize("stdout, result", [
    ("paused\n", {"identity": "music/track-id", "value": "paused"}), ("skipped\n", False),
    ("playing\n", {"identity": "music/track-id", "value": "playing"}),
])
def test_scene_media_normalizes_stdout_and_passes_track_and_state(monkeypatch, stdout, result):
    invoke = Mock(return_value=stdout)
    monkeypatch.setattr(scene_control.playback, "javascript", invoke)
    wanted = result["value"] if result else "paused"
    before = "playing" if wanted == "paused" else "paused"
    params = {"field": "media", "expected": {"value": before, "identity": "music/track-id"}, "value": wanted}
    assert scene_control.write(params) == result
    assert invoke.call_args.args[1:] == ("scene", "music", before, "track-id", wanted, "")


def test_scene_media_passes_deadline_and_reports_expired(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "monotonic", lambda: 105.75)
    monkeypatch.setattr(scene_control, "time", lambda: 1_000)
    invoke = Mock(return_value="expired\n")
    monkeypatch.setattr(scene_control.playback, "javascript", invoke)
    inbox = agent.SceneInbox()
    inbox.observe_hub(CURRENT_EPOCH, HUB_ZERO_MS + 105_000, 105, 105)
    params = {"field": "media", "expected": {"value": "playing", "identity": "music/track"}, "value": "paused"}
    inbox.put_nowait([scene_command("pause", "scene_write", params)])
    client = Mock()
    agent.process_commands(client, SimpleNamespace(device_id="mac"), inbox.get_nowait(), tmp_path, None, None,
                           None, None, scene_inbox=inbox)
    assert invoke.call_args.args[1:] == ("scene", "music", "playing", "track", "paused", "1000250")
    assert client.post.call_args.kwargs["json"] == {"ok": False, "code": "expired"}


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is needed to exercise the JXA script on this host")
@pytest.mark.parametrize("expected, wanted", [("playing", "paused"), ("paused", "playing")])
def test_jxa_uses_remaining_time_after_player_and_track_lookup(expected, wanted):
    fixture = """
let now = 100;
Date.now = () => now;
const ObjC = {import() {}};
const $ = {NSRunningApplication: {runningApplicationsWithBundleIdentifier() { return {count: 1}; }}};
let state = process.argv[1];
let reads = 0;
const app = {
    running() { return true; },
    currentTrack: {persistentID() { now += 100; return 'track'; }},
    playerState() { if (++reads === 2) now += 100; return state; },
    play() { state = 'playing'; },
    pause() { state = 'paused'; }
};
function Application(id) {
    return id === 'com.apple.Music' ? app : {playerState() { return 'stopped'; }};
}
"""
    verify = """
const args = ['scene', 'music', state, 'track', process.argv[2]];
console.log(JSON.stringify([run([...args, '300']), state]));
now = 0;
reads = 0;
console.log(JSON.stringify([run([...args, '300']), state]));
"""
    result = subprocess.run([shutil.which("node"), "-e", fixture + scene_control.playback.MEDIA_SCRIPT + verify,
                             expected, wanted], capture_output=True, text=True, check=True, timeout=5)
    assert [json.loads(line) for line in result.stdout.splitlines()] == [["expired", expected], [wanted, wanted]]


@pytest.mark.parametrize("wall_clock", [1, 2_000_000_000])
def test_scene_agent_rejects_launch_delivered_after_hub_deadline(tmp_path, monkeypatch, wall_clock):
    inbox = agent.SceneInbox()
    clock = Mock(return_value=100)
    monkeypatch.setattr(agent, "monotonic", clock)
    monkeypatch.setattr(agent, "time", lambda: wall_clock)
    inbox.observe_hub(CURRENT_EPOCH, HUB_ZERO_MS + 100_000, 100, 100)
    keyboard = Mock(return_value=None)
    native = Mock(return_value=None)
    monkeypatch.setattr(agent, "execute_command", keyboard)
    monkeypatch.setattr(agent.native_bridge, "dispatch", native)
    client = Mock()
    config = SimpleNamespace(device_id="mac", server_url="https://hub.example")
    old_launch = scene_command("old-launch", "app_launch", {"app_id": "a" * 64})
    hotkey = scene_command("hotkey", "deck_keyboard", {"shortcut": "Cmd+A"}, generation=2)
    late_launch = scene_command("late-launch", "app_launch", old_launch["payload"], generation=2)
    inbox.put_nowait([old_launch])
    inbox.put_nowait([hotkey])
    clock.return_value = 105
    agent.process_commands(client, config, inbox.get_nowait(), tmp_path, None, None, None, None, scene_inbox=inbox)
    commands = inbox.get_nowait()
    agent.process_commands(client, config, commands, tmp_path, None, None, None, None, scene_inbox=inbox)
    clock.return_value = 106
    inbox.put_nowait([late_launch])  # The next scene sends no command with a newer generation.
    delayed = inbox.get_nowait()
    agent.process_commands(client, config, delayed, tmp_path, None, None, None, None, scene_inbox=inbox)
    agent.process_commands(client, config, delayed, tmp_path, None, None, None, None, scene_inbox=inbox)
    assert [post.kwargs["json"] for post in client.post.call_args_list] == [
        {"ok": False, "code": "stale"}, {"ok": True, "message": "已完成"}, {"ok": False, "code": "expired"},
    ]
    keyboard.assert_called_once()
    native.assert_not_called()


def test_scene_agent_rejects_previous_hub_between_current_hub_commands(tmp_path, monkeypatch):
    inbox = agent.SceneInbox()
    monkeypatch.setattr(agent, "monotonic", lambda: 100)
    native = Mock(return_value=None)
    monkeypatch.setattr(agent.native_bridge, "dispatch", native)
    inbox.observe_hub(CURRENT_EPOCH, HUB_ZERO_MS + 100_000, 100, 100)
    client, config = Mock(), SimpleNamespace(device_id="mac")
    payload = {"app_id": "a" * 64}
    for command in (scene_command("current", "app_launch", payload),
                    scene_command("old", "app_launch", payload, generation=500, epoch="b" * 32),
                    scene_command("current-next", "app_launch", payload, generation=2)):
        inbox.put_nowait([command])
        agent.process_commands(client, config, inbox.get_nowait(), tmp_path, None, None, None, None, scene_inbox=inbox)
    assert [post.kwargs["json"].get("code", "ok") for post in client.post.call_args_list] == ["ok", "stale", "ok"]
    assert native.call_count == 2


def test_scene_clock_uses_min_rtt_and_rejects_without_an_offset(monkeypatch):
    inbox = agent.SceneInbox()
    clock = Mock(return_value=105)
    monkeypatch.setattr(agent, "monotonic", clock)
    command = scene_command("launch", "app_launch", {"app_id": "a" * 64})
    inbox.observe_hub(CURRENT_EPOCH, HUB_ZERO_MS + 100_000, 100, 103)
    inbox.put_nowait([command])
    no_offset, = inbox.get_nowait()
    inbox.observe_hub(CURRENT_EPOCH, HUB_ZERO_MS + 104_125, 104, 104.25)
    inbox.observe_hub(CURRENT_EPOCH, HUB_ZERO_MS + 105_500, 104.5, 105.5)
    with pytest.raises(agent.SceneCommandRejected, match="expired"):
        inbox.check(no_offset)
    inbox.put_nowait([command])
    valid, = inbox.get_nowait()
    assert inbox.check(valid) == 1
    inbox.observe_hub("b" * 32, HUB_ZERO_MS + 105_750, 105.5, 106)
    inbox.observe_hub(CURRENT_EPOCH, HUB_ZERO_MS + 106_000, 105, 106)
    with pytest.raises(agent.SceneCommandRejected, match="stale"):
        inbox.check(valid)
    assert inbox.epoch == "b" * 32


@pytest.mark.parametrize("transport", ["heartbeat", "stream"])
def test_scene_transport_samples_advertisement_before_queuing_commands(monkeypatch, transport):
    inbox, stopped = agent.SceneInbox(), Event()
    monkeypatch.setattr(agent, "monotonic", lambda: 100)
    command = scene_command("launch", "app_launch", {"app_id": "a" * 64})
    headers = {"X-Vitals-Scene-Epoch": CURRENT_EPOCH, "X-Vitals-Hub-Time-Ms": str(HUB_ZERO_MS + 100_000)}

    def hub(_):
        if transport == "stream":
            return httpx.Response(200, headers={**headers, "Content-Type": "text/event-stream"},
                                  text=f"event: command\ndata: {json.dumps(command)}\n\n")
        return httpx.Response(200, headers=headers, json={"commands": [command]})

    def client(**kwargs):
        return httpx.Client(base_url="http://hub", transport=httpx.MockTransport(hub), **kwargs)

    config = SimpleNamespace(device_id="mac", device_name="Mac", client=client)
    if transport == "stream":
        inbox.wake = stopped.set
        monkeypatch.setattr(stopped, "wait", lambda _: None)
        agent.listen_commands(config, stopped, inbox)
    else:
        monkeypatch.setattr(agent.keyboard_policy, "status", lambda: {})
        monkeypatch.setattr(agent.screenshot, "screen_recording_allowed", lambda: False)
        with client() as session:
            agent.SnapshotPublisher(session, config, None, inbox)._post()
    delivered, = inbox.get_nowait()
    assert inbox.check(delivered) == 6


@pytest.mark.parametrize("field, scope, selector, elements", [
    ("input_percent", "inpt", "volm", (1, 2)),
    ("percent", "outp", "vmvc", (0,)),
    ("percent", "outp", "volm", (1, 2)),
])
def test_scene_volume_uses_hardware_selector_and_elements(field, scope, selector, elements, monkeypatch):
    audio = CoreAudio.__new__(CoreAudio)
    levels = {0: .35} if elements == (0,) else {1: .20, 2: .80}

    def read(device, prop, address_scope, kind, element=0):
        if device == 1:
            return 12
        if prop != selector or address_scope != scope or element not in levels:
            raise AudioPropertyError("Property unavailable")
        return levels[element]

    def write(device, prop, value, *, scope, element):
        assert device == 12 and prop == selector
        levels[element] = value.value

    audio.read = Mock(side_effect=read)
    audio.write = Mock(side_effect=write)
    audio.property_settable = Mock(return_value=True)
    monkeypatch.setattr(scene_control.macos, "core_audio", lambda: audio)
    original = scene_control.read(field)
    assert original["value"] == (35 if elements == (0,) else {"1": 20, "2": 80})
    if scope == "inpt":
        assert scene_control.macos.input_level() == 50
    params = {"field": field, "expected": original, "value": 60}
    applied = scene_control.write(params)
    assert applied == {**original, "value": 60 if elements == (0,) else {"1": 60, "2": 60}}
    assert [call.kwargs for call in audio.write.call_args_list] == [
        {"scope": scope, "element": element} for element in elements]
    assert scene_control.write({"field": field, "expected": applied, "value": original["value"]}) == original
    assert [round(level * 100) for level in levels.values()] == ([35] if elements == (0,) else [20, 80])


def test_mac_pasteboard_serializes_clear_and_set_in_autorelease_pool(monkeypatch):
    calls = []
    first_entered, second_started, release = Event(), Event(), Event()

    @contextmanager
    def pool():
        calls.append("pool open")
        yield
        calls.append("pool close")

    def write(text, _kind):
        calls.append(text)
        if text == "first":
            first_entered.set()
            assert release.wait(2)
        return True

    def second():
        second_started.set()
        transfer.write_mac(text="second")

    board = SimpleNamespace(clearContents=lambda: calls.append("clear"), setString_forType_=write)
    monkeypatch.setitem(sys.modules, "objc", SimpleNamespace(autorelease_pool=pool))
    monkeypatch.setitem(sys.modules, "Foundation", SimpleNamespace(NSData=None))
    monkeypatch.setitem(sys.modules, "AppKit", SimpleNamespace(NSPasteboard=Mock(generalPasteboard=lambda: board),
                                                               NSPasteboardTypePNG="png", NSPasteboardTypeString="text"))
    with ThreadPoolExecutor(max_workers=2) as pool_workers:
        first = pool_workers.submit(transfer.write_mac, text="first")
        assert first_entered.wait(2)
        other = pool_workers.submit(second)
        assert second_started.wait(2)
        release.set()
        first.result(timeout=2)
        other.result(timeout=2)
    assert calls == ["pool open", "clear", "first", "pool close", "pool open", "clear", "second", "pool close"]
