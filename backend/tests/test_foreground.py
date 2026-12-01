import asyncio
from datetime import datetime, timezone
import json
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest

from backend import foreground_windows as windows
from backend.agents import AgentRegistry, agents_router
from backend.deck import DeckStore, Layout
from backend.scratchpad import Scratchpad


def test_scene_defaults_and_identity_rules():
    scene = {"id": "work", "title": "Work"}
    old = Layout(scenes=[scene])
    assert old.auto_switch and old.scenes[0].auto_apps == []
    apps = ["CODE.EXE", "com.microsoft.VSCode"]
    layout = Layout(scenes=[{**scene, "auto_apps": apps}])
    assert layout.scenes[0].auto_apps == ["code.exe", apps[1]]
    for invalid in (["x" * 129], [str(i) for i in range(17)], ["Code.exe", "CODE.EXE"], [r"C:\Code.exe"]):
        with pytest.raises(ValidationError):
            Layout(scenes=[{**scene, "auto_apps": invalid}])
    with pytest.raises(ValidationError):
        Layout(scenes=[{**scene, "auto_apps": apps}, {**scene, "id": "home", "auto_apps": ["code.exe"]}])


def test_agent_foreground_is_live_only(tmp_path):
    scratch = Scratchpad(tmp_path)
    scratch.initialize()
    agents = AgentRegistry(scratch.connect)
    deck = DeckStore(scratch.connect)
    app = FastAPI()
    app.include_router(agents_router(agents, lambda: None, on_foreground=deck.set_foreground))
    report = {"name": "Laptop", "os": "macos", "timestamp": datetime.now(timezone.utc).isoformat()}
    value = {"app": "org.example.Private", "name": "Private"}
    with TestClient(app) as client:
        for current in (None, value, value):
            assert client.post("/api/agents/laptop/heartbeat", json={**report, "foreground_app": current}).status_code == 200
            assert client.get("/api/agents").json()["devices"][0]["foreground_app"] == current
    assert deck.foreground == {"laptop": value}
    agents.flush_profiles()
    with scratch.connect() as db:
        snapshot = db.execute("SELECT snapshot FROM agent_profiles WHERE device_id='laptop'").fetchone()[0]
        assert "foreground_app" not in json.loads(snapshot) and "org.example.Private" not in snapshot
    restored = AgentRegistry(scratch.connect)
    restored.restore_profiles()
    assert restored.list()[0]["foreground_app"] is None


def test_foreground_sse_is_independent_of_layout(tmp_path):
    scratch = Scratchpad(tmp_path)
    scratch.initialize()
    deck = DeckStore(scratch.connect)
    deck.initialize()

    async def workflow():
        value = {"app": "code.exe", "name": "Code"}
        for _ in range(2):  # Newly connected clients receive the latest value.
            stream = deck.events("hub")
            assert await anext(stream) == "data: 0\n\n"
            if not deck.foreground:
                assert '"foreground_app": null' in await anext(stream)
            pending = asyncio.create_task(anext(stream))
            await asyncio.sleep(0)
            deck.set_foreground("hub", value)
            event = await asyncio.wait_for(pending, 1)
            assert event.startswith("event: foreground\n")
            assert json.loads(event.split("data: ", 1)[1]) == {"device": "hub", "foreground_app": value}
            await stream.aclose()
    asyncio.run(workflow())


def test_process_identity_uses_basename_without_titles(monkeypatch):
    user, kernel = Mock(), Mock()
    kernel.OpenProcess.return_value = 123

    def query(_process, flags, buffer, _size):
        assert flags == 0
        buffer.value = r"C:\Private\Code.EXE"
        return True

    kernel.QueryFullProcessImageNameW.side_effect = query
    monkeypatch.setattr(windows, "file_description", lambda path: None)
    assert windows.identify(user, kernel, 42) == ("code.exe", "Code")
    kernel.CloseHandle.assert_called_once()
    assert {call[0] for call in user.method_calls} == {"GetWindowThreadProcessId", "GetClassNameW"}
    kernel.QueryFullProcessImageNameW.return_value = False
    kernel.QueryFullProcessImageNameW.side_effect = None
    assert windows.identify(user, kernel, 42) is None
    assert kernel.CloseHandle.call_count == 2


def test_shell_filters_and_debounce():
    assert windows.exe_name(r"C:\Apps\Code.EXE") == "code.exe"
    assert windows.ignored("vitals-desktop.exe", "", -1)
    assert windows.ignored("explorer.exe", "Shell_TrayWnd", -1)
    assert not windows.ignored("explorer.exe", "CabinetWClass", -1)
    assert windows.ignored("searchhost.exe", "Windows.UI.Core.CoreWindow", -1)
    assert not windows.ignored("other.exe", "Windows.UI.Core.CoreWindow", -1)
    for cls in ("MultitaskingViewFrame", "XamlExplorerHostIslandWindow"):
        assert windows.ignored("explorer.exe", cls, -1)

    loop, publish = Mock(), Mock()
    debounce = windows.Debounce(loop, publish)
    debounce.offer(("one.exe", "One"))
    debounce.offer(("two.exe", "Two"))
    loop.call_later.return_value.cancel.assert_called_once()
    delay, emit, value = loop.call_later.call_args.args
    assert delay == 0.25
    emit(value)
    assert publish.call_args.args[0]["app"] == "two.exe"
    debounce.offer(value)
    assert loop.call_later.call_count == 2
    debounce.close()
    debounce.offer(("three.exe", "Three"))
    assert loop.call_later.call_count == 2


def test_hook_thread_shutdown(monkeypatch):
    user, kernel = Mock(), Mock()
    quit_message = Event()
    kernel.GetCurrentThreadId.return_value = 42
    user.SetWinEventHook.return_value = 77
    user.GetForegroundWindow.return_value = None
    user.GetMessageW.side_effect = lambda *_: 0 if quit_message.wait(2) else -1
    user.PostThreadMessageW.side_effect = lambda *_: quit_message.set()
    monkeypatch.setattr(windows.ct, "WinDLL", {"user32": user, "kernel32": kernel}.__getitem__, raising=False)
    monkeypatch.setattr(windows.ct, "windll", SimpleNamespace(user32=user), raising=False)
    monkeypatch.setattr(windows.ct, "WINFUNCTYPE", lambda *_: lambda callback: callback, raising=False)
    observer = windows.WindowsForeground(Mock(), Mock())
    observer.start()
    observer.close()
    assert observer.thread.daemon and not observer.thread.is_alive()
    start, end, module, callback, process, thread, flags = user.SetWinEventHook.call_args.args
    assert (start, end, module, process, thread, flags) == (3, 3, None, 0, 0, 0)
    assert callable(callback)
    user.PostThreadMessageW.assert_called_once_with(42, 0x0012, 0, 0)
    assert user.UnhookWinEvent.call_args.args[0].value == 77
