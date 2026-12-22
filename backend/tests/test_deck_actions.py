import asyncio
import ctypes
import socket
from datetime import datetime, timezone
from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

from fastapi import HTTPException
import httpx
import pytest

from backend import deck_windows
from backend.agents import AgentRegistry, CommandResult, Heartbeat
from backend.config import Settings
from backend.deck import Action
from backend.deck_actions import DeckActions, parameters
from mac_agent.desktop_input import PRESETS


def engine(platform="windows", *, agents=None, media=None, power=None):
    return DeckActions(Settings(), None, platform, agents or AgentRegistry(), power, media,
                       SimpleNamespace(catalog=lambda: []))


@pytest.mark.parametrize("address", ["127.0.0.1", "192.168.20.5", "fe80::1", "::ffff:127.0.0.1"])
def test_deck_webhook_blocks_local_destinations_by_default(monkeypatch, address):
    action = Action(id="webhook", params={"id": "hook"})
    subject = engine()
    subject.settings = Settings(deck={"webhooks": [{"id": "hook", "name": "Hook", "url": f"http://[{address}]/"
                                                    if ":" in address else f"http://{address}/"}]})
    outbound = Mock(side_effect=AssertionError("a blocked destination must not connect"))
    monkeypatch.setattr(httpx, "AsyncClient", outbound)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(subject.invoke(action, "hub", None))
    assert caught.value.status_code == 403
    assert caught.value.detail == "Deck Webhook 无法访问本机或局域网地址"


def test_deck_webhook_pins_validated_dns_and_does_not_follow_redirects(monkeypatch):
    async def run():
        subject = engine()
        subject.settings = Settings(deck={"webhooks": [
            {"id": "hook", "name": "Hook", "url": "https://hooks.example.test/notify?q=1"},
        ]})
        action = Action(id="webhook", params={"id": "hook"})
        resolver = AsyncMock(side_effect=[
            [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
            [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.20.5", 443))],
            [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.20.5", 443))],
        ])
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolver)
        requests = []

        def respond(request):
            requests.append(request)
            if len(requests) == 1:
                return httpx.Response(302, headers={"Location": "https://hooks.example.test/elsewhere"})
            return httpx.Response(204)

        client = httpx.AsyncClient
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs))
        with pytest.raises(HTTPException) as redirect:
            await subject.invoke(action, "hub", None)
        assert redirect.value.status_code == 502
        assert [(str(req.url), req.headers["host"], req.extensions["sni_hostname"]) for req in requests] == [
            ("https://93.184.216.34/notify?q=1", "hooks.example.test", "hooks.example.test"),
        ]
        with pytest.raises(HTTPException) as blocked:
            await subject.invoke(action, "hub", None)
        assert blocked.value.status_code == 403 and len(requests) == 1
        subject.settings.deck.webhooks[0].allow_local = True
        assert await subject.invoke(action, "hub", None) == {}
        assert requests[1].url.host == "192.168.20.5"
        assert resolver.await_count == 3

    asyncio.run(run())


def test_deck_webhook_blocks_a_public_address_of_the_hub_listener(monkeypatch):
    subject = engine()
    subject.settings = Settings(host="0.0.0.0", port=3993, deck={"webhooks": [
        {"id": "hook", "name": "Hook", "url": "http://93.184.216.34:3993/"},
    ]})
    monkeypatch.setattr("backend.deck_webhooks.psutil.net_if_addrs", lambda: {
        "ethernet": [SimpleNamespace(family=socket.AF_INET, address="93.184.216.34")],
    })
    monkeypatch.setattr(httpx, "AsyncClient", Mock(side_effect=AssertionError("hub listener must not be contacted")))
    with pytest.raises(HTTPException) as caught:
        asyncio.run(subject.invoke(Action(id="webhook", params={"id": "hook"}), "hub", None))
    assert caught.value.status_code == 403


@pytest.mark.parametrize("plugin", ["obs-studio", "davinci-resolve", "vscode-cursor", "music-plus", "custom"])
def test_official_failure_stops_macro_and_custom_json_is_preserved(plugin):
    from backend.deck import Step
    from backend.deck_actions import PluginCallError, execute_macro
    subject = engine()
    subject.plugins.execute_action = Mock(return_value={"ok": False})
    action = Action(id="plugin", params={"plugin_id": plugin, "action_id": "run", "args": {}})
    steps = [Step(action=action), Step(action=action)]
    run = execute_macro(steps, lambda action: subject.invoke(action, "hub", None))
    if plugin == "custom":
        assert asyncio.run(run) == [{"value": {"ok": False}}] * 2
    else:
        with pytest.raises(PluginCallError):
            asyncio.run(run)
        subject.plugins.execute_action.assert_called_once()


def test_foreground_prompt_survives_official_failure_without_exposing_other_messages():
    subject = engine()
    action = Action(id="plugin", params={"plugin_id": "vscode-cursor", "action_id": "quick-open"})
    for message, detail in [("请先切换到 Cursor", "请先切换到 Cursor"), ("private path", "Deck 插件执行失败")]:
        subject.plugins.execute_action = Mock(return_value={"ok": False, "message": message})
        with pytest.raises(HTTPException) as error:
            asyncio.run(subject.invoke(action, "hub", None))
        assert error.value.status_code == 409 and error.value.detail == detail


def test_playlist_is_manual_only_and_stored_scene_loads():
    from backend.deck import Scene

    subject = engine()
    subject.plugins.catalog = lambda: [{"id": "music-plus", "actions": [{"id": "open-playlist"}, {"id": "next-track"}]}]
    actions = asyncio.run(subject.catalog())["plugins"][0]["actions"]
    assert [item["on_enter_allowed"] for item in actions] == [False, True]
    params = {"plugin_id": "music-plus", "action_id": "open-playlist"}
    definition = {"id": "work", "title": "Work", "on_enter": [{"action": {"id": "plugin", "params": params}}]}
    with pytest.raises(ValueError):
        Scene.model_validate(definition)
    stored = Scene.model_validate(definition, context={"stored": True})
    action = stored.on_enter[0].action
    subject.plugins.execute_action = Mock(return_value={"ok": True})
    result = asyncio.run(subject.invoke(action, "hub", None, on_enter=True))
    assert result == {"status": "skipped", "detail": "场景进入时已跳过打开歌单"}
    subject.plugins.execute_action.assert_not_called()
    assert asyncio.run(subject.invoke(action, "hub", None)) == {"value": {"ok": True}}


@pytest.mark.parametrize("op,direction,initial,expected", [
    ("volume", "output", 50, [60, 70]), ("volume", "input", 22, [32, 42]),
    ("mute", "output", False, [True, False]), ("mute", "input", True, [False, True]),
])
def test_relative_mac_audio_reads_the_device_between_steps(op, direction, initial, expected):
    actions = engine()
    prefix = "input_" if direction == "input" else ""
    key = "percent" if op == "volume" else "muted"
    field = prefix + key
    current = initial
    writes = []
    actions.target = lambda _: ("macos", {"volume": {field: initial}, "capabilities": ["scene_control_v2"]})

    async def dispatch(target, command, **kwargs):
        nonlocal current
        if command.action == "scene_read":
            assert command.payload.field == field
            return SimpleNamespace(value={"1": current, "2": current})
        current = getattr(command.payload, key)
        writes.append(current)

    actions.remote = dispatch
    params = {"direction": direction, **({"step": 10} if op == "volume" else {})}
    for _ in range(2):
        asyncio.run(actions.invoke(Action(id=op, params=params), "mac", None))
    assert writes == expected
    actions.target = lambda _: ("macos", {"volume": {field: initial}})
    with pytest.raises(HTTPException, match="Mac Agent"):
        asyncio.run(actions.invoke(Action(id=op, params=params), "mac", None))
    assert writes == expected


def test_catalog_advertises_platforms_live_sources_and_url_field():
    catalog = asyncio.run(engine().catalog())
    assert catalog["live_sources"] == ["cpu", "gpu", "system", "focus", "ai", "ai_tasks", "peripherals", "memory", "network"]
    fields = {action["id"]: action["parameters"] for action in catalog["actions"]}
    flags = {action["id"]: action for action in catalog["actions"]}
    assert all(not flags[key]["on_enter_allowed"] for key in ("clipboard", "focus", "open_url", "screenshot"))
    assert flags["mute"]["on_enter_allowed"] and flags["mute"]["restorable"]
    assert fields["open_url"] == [{"id": "url", "name": "网址", "type": "url"}]
    assert fields["clipboard"] == []
    options = {option["value"]: option for option in fields["preset"][0]["options"]}
    offered = {key: shortcuts for key, shortcuts in PRESETS.items() if key not in {"switch_app", "screenshot_area", "snipping_tool"}}
    assert set(options) == set(offered)
    assert {key: option["platforms"] for key, option in options.items()} == {
        key: list(shortcuts) for key, shortcuts in offered.items()
    }
    assert {key: option["shortcuts"] for key, option in options.items()} == offered
    assert options["task_manager"]["label"] == "任务管理器"
    assert not options["region_screenshot"]["on_enter_allowed"] and options["task_manager"]["on_enter_allowed"]
    assert options["spotlight"]["platforms"] == ["macos"]
    assert options["show_desktop"]["platforms"] == ["windows", "macos"]


def test_legacy_switch_app_still_validates_in_saved_layout():
    saved = Action.model_validate({"id": "preset", "params": {"preset": "switch_app"}})
    assert parameters(saved.id, saved.params).preset == "switch_app"


@pytest.mark.parametrize("action,params", [
    ("open_url", {"url": "file:///etc/test"}), ("open_url", {"url": "https:///missing"}),
    ("open_url", {"url": "https://example.invalid/\x7f"}), ("open_url", {"url": " https://example.invalid"}),
    ("open_url", {"url": "https://a/" + "a" * 2048}), ("open_url", {"url": 7}),
    ("keep_awake", {"minutes": True}), ("keep_awake", {"minutes": 721}),
    ("keep_awake", {"action": "enable"}), ("keep_awake", {"extra": 1}),
    ("clipboard", {"text": "stored"}), ("audio_cycle", {"direction": "any"}),
])
def test_invalid_layout_action_arguments(action, params):
    with pytest.raises(ValueError, match="Deck 动作参数无效"):
        parameters(action, params)


def test_invalid_runtime_url_does_not_open(monkeypatch):
    opener = Mock()
    monkeypatch.setattr("os.startfile", opener, raising=False)
    with pytest.raises(HTTPException) as error:
        asyncio.run(engine().invoke(SimpleNamespace(id="open_url", params={"url": "https://bad\nhost"}), "hub", None))
    assert (error.value.status_code, error.value.detail) == (422, "Deck 网址无效")
    opener.assert_not_called()


@pytest.mark.parametrize("platform,opener", [
    ("windows", "os.startfile"), ("macos", "mac_agent.macos.open_url"), ("linux", "webbrowser.open"),
])
def test_url_opens_on_target_hub(monkeypatch, platform, opener):
    open_url = Mock(return_value=True)
    monkeypatch.setattr(opener, open_url, raising=False)
    url = "https://example.invalid/search?q=a&sort=b"
    result = asyncio.run(engine(platform).invoke(Action(id="open_url", params={"url": url}), "hub", None))
    assert result == {"effect": "opened"}
    open_url.assert_called_once_with(url)


@pytest.mark.parametrize("platform,setter", [
    ("windows", "backend.deck_windows.set_clipboard"), ("macos", "mac_agent.macos.set_clipboard"),
])
def test_hub_clipboard_receives_only_run_text(monkeypatch, platform, setter):
    write = Mock()
    monkeypatch.setattr(setter, write)
    actions = engine(platform)
    action = Action(id="clipboard")
    for invalid in [None, "", "a" * 20001]:
        with pytest.raises(HTTPException) as error:
            asyncio.run(actions.invoke(action, "hub", None, invalid))
        assert (error.value.status_code, error.value.detail) == (422, "剪贴板内容为空或过长")
    assert asyncio.run(actions.invoke(action, "hub", None, "汉字\n🍊")) == {}
    write.assert_called_once_with("汉字\n🍊")


def test_windows_clipboard_transfers_utf16_handle(monkeypatch):
    buffer = ctypes.create_string_buffer(100)
    kernel, user = Mock(), Mock()
    kernel.GlobalAlloc.return_value = 13
    kernel.GlobalLock.return_value = ctypes.addressof(buffer)
    user.CreateWindowExW.return_value = 17
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **kwargs: {"user32": user, "kernel32": kernel}[name],
                        raising=False)
    text = "汉字🍊"
    deck_windows.set_clipboard(text)
    expected = (text + "\0").encode("utf-16-le")
    assert buffer.raw[:len(expected)] == expected
    kernel.GlobalAlloc.assert_called_once_with(2, len(expected))
    user.OpenClipboard.assert_called_once_with(17)
    user.SetClipboardData.assert_called_once_with(13, 13)
    user.CloseClipboard.assert_called_once_with()
    user.DestroyWindow.assert_called_once_with(17)
    kernel.GlobalFree.assert_not_called()


def test_windows_keep_awake_renews_toggles_expires_and_closes_on_owner_thread(monkeypatch):
    calls = []
    released = Event()

    def record(active):
        calls.append((get_ident(), active))
        if not active:
            released.set()

    monkeypatch.setattr(deck_windows, "_set_execution_state", record)
    actions = engine()
    awake = actions.windows_awake
    try:
        assert asyncio.run(actions.invoke(Action(id="keep_awake"), "hub", None)) == {"value": True}
        assert awake.set("on", 720)
        assert not awake.set("toggle", 0)
        assert not awake.set("off", 0)
        released.clear()
        assert awake.set("on", 0.001)  # Exercise the worker's timer without waiting a minute.
        assert released.wait(1)
        assert awake.set("toggle", 0)
    finally:
        asyncio.run(actions.close())
    assert [active for _, active in calls] == [True, False, True, False, True, False]
    assert len({thread for thread, _ in calls}) == 1


def test_macos_keep_awake_shares_quick_control_state():
    setter = Mock(return_value=False)
    power = SimpleNamespace(awake=SimpleNamespace(set=setter))
    result = asyncio.run(engine("macos", power=power).invoke(Action(id="keep_awake"), "hub", None))
    setter.assert_called_once_with("toggle", 0)
    assert result == {"value": False}


def test_audio_cycle_wraps_both_directions_and_requires_multiple_devices():
    a, b, c, d = (letter * 64 for letter in "abcd")
    volume = {"devices": [{"id": a}, {"id": b}], "device_id": b,
              "input_devices": [{"id": c}, {"id": d}], "input_device_id": c}
    media = SimpleNamespace(volume=AsyncMock(return_value=volume), set_volume=AsyncMock())
    actions = engine(media=media)
    for direction, expected in [("output", {"device_id": a}), ("input", {"input_device_id": d})]:
        result = asyncio.run(actions.invoke(Action(id="audio_cycle", params={"direction": direction}), "hub", None))
        assert result == {}
        assert media.set_volume.await_args.args[1].model_dump(exclude_none=True) == expected
    volume["devices"].pop()
    with pytest.raises(HTTPException) as error:
        asyncio.run(actions.invoke(Action(id="audio_cycle"), "hub", None))
    assert (error.value.status_code, error.value.detail) == (409, "没有可切换的音频输出设备")


@pytest.mark.parametrize("action,args,clipboard,command,payload,expected,error_detail", [
    ("open_url", {"url": "https://example.invalid"}, None, "open_url", {"url": "https://example.invalid"},
     {"effect": "opened"}, "此设备不支持打开网址"),
    ("clipboard", {}, "hello", "clipboard_set", {"text": "hello"}, {}, "此设备不支持剪贴板写入"),
    ("keep_awake", {}, None, "keep_awake", {"action": "toggle", "minutes": 0}, {"value": False}, "此设备不支持保持唤醒"),
    ("audio_cycle", {"direction": "input"}, None, "input_audio_device_set", {"device_id": "mic-b"}, {}, None),
])
def test_remote_deck_actions_use_target_capabilities_and_receipt(action, args, clipboard, command,
                                                                payload, expected, error_detail):
    registry = AgentRegistry()
    actions = engine(agents=registry)
    device = Heartbeat(name="test", os="macos", timestamp=datetime.now(timezone.utc), volume={
        "input_devices": [{"id": "mic-a", "name": "A"}, {"id": "mic-b", "name": "B"}], "input_device_id": "mic-a",
    })
    registry.heartbeat("test-mac", device)
    step = Action(id=action, params=args)

    async def run():
        if error_detail:
            with pytest.raises(HTTPException) as error:
                await actions.invoke(step, "test-mac", None, clipboard)
            assert (error.value.status_code, error.value.detail) == (409, error_detail)
        device.capabilities = [command]
        registry.heartbeat("test-mac", device)
        task = asyncio.create_task(actions.invoke(step, "test-mac", None, clipboard))
        await asyncio.sleep(0)
        queued, = registry.heartbeat("test-mac", device)["commands"]
        assert (queued["action"], queued["payload"]) == (command, payload)
        registry.result("test-mac", UUID(queued["id"]), CommandResult(ok=True, value=expected.get("value")))
        assert await asyncio.wait_for(task, 1) == expected

    asyncio.run(run())


def test_mac_appearance_can_receive_a_409_after_the_normal_command_wait(monkeypatch):
    registry = AgentRegistry()
    actions = engine(agents=registry)
    device = Heartbeat(name="test", os="macos", timestamp=datetime.now(timezone.utc),
                       capabilities=["appearance_toggle"])
    registry.heartbeat("test-mac", device)
    message = "系统外观切换超时，请稍后重试"
    results = iter([("delivered", None)] * 65 + [("failed", CommandResult(ok=False, message=message))])
    monkeypatch.setattr(registry, "command_state", lambda *_: next(results))
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    with pytest.raises(HTTPException) as exc:
        asyncio.run(actions.invoke(Action(id="appearance", params={"mode": "toggle"}), "test-mac", None))
    assert (exc.value.status_code, exc.value.detail) == (409, message)
