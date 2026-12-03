import asyncio
from datetime import datetime, timezone
import json
from contextlib import contextmanager
from pathlib import Path
from queue import Queue
from threading import Event, get_ident
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from packaging.requirements import Requirement
from pydantic import ValidationError
import pytest
from uvicorn import Config, Server

from backend import foreground_windows as windows
from backend.agents import AgentRegistry, agents_router
from backend.deck import DeckStore, Layout
from backend.config import Settings
from backend.foreground_macos import run_hub_server
from backend.main import create_app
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


def test_mac_hub_lifespan_publishes_foreground_and_stops_observer(tmp_path, monkeypatch):
    lifecycle = []

    @contextmanager
    def observe(publish):
        lifecycle.append("start")
        try:
            publish({"app": "com.apple.TextEdit", "name": "TextEdit"})
            yield True
        finally:
            lifecycle.append("close")

    monkeypatch.setattr("backend.foreground_macos.observe_activations", observe)
    monkeypatch.setattr("backend.main.host_identity", lambda: {"platform": "macos", "name": "fixture"})
    monkeypatch.setattr("backend.main.Monitor", lambda *_args, **_kwargs: Mock(run=AsyncMock()))
    monkeypatch.setattr("backend.main.HostFeatures.run", AsyncMock())
    monkeypatch.setattr("backend.main.HostFeatures.info", AsyncMock(return_value={"platform": "macos"}))
    app = create_app(Settings(), data_dir=tmp_path, config_path=tmp_path / "config.json", static_dir=tmp_path / "static")
    app.state.mac_foreground_dispatch = lambda callback: callback()

    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        response = client.get("/api/system/info")
        assert response.status_code == 200
        foreground = response.json()["foreground_app"]
        assert foreground == {"app": "com.apple.TextEdit", "name": "TextEdit", "at": foreground["at"]}
        assert datetime.fromisoformat(foreground["at"]).utcoffset().total_seconds() == 0
        assert lifecycle == ["start"]
    assert lifecycle == ["start", "close"]


@pytest.mark.parametrize("delivered", [(15,), (2, 2), (2, 15)])
def test_mac_hub_dispatches_observer_to_cocoa_thread_and_handles_shutdown(monkeypatch, delivered):
    callbacks = Queue()
    signals = {}
    main_thread = get_ident()
    stopped = False

    def run_loop():
        while not stopped:
            callback, args = callbacks.get(timeout=2)
            callback(*args)

    def stop_loop(_loop):
        nonlocal stopped
        stopped = True

    def serve(*, sockets):
        assert get_ident() != main_thread and sockets == ["listener"]
        dispatch = server.config.app.state.mac_foreground_dispatch
        assert dispatch(get_ident) == main_thread
        for signum in delivered:
            assert dispatch(lambda: signals[signum](signum)) is None
            assert server.should_exit
        assert server.force_exit is (delivered == (2, 2))

    server = Server(Config(FastAPI()))
    monkeypatch.setattr(server, "run", serve)
    monkeypatch.setitem(sys.modules, "CoreFoundation", SimpleNamespace(
        CFRunLoopGetMain=lambda: "main", CFRunLoopRun=run_loop, CFRunLoopStop=stop_loop))
    monkeypatch.setitem(sys.modules, "PyObjCTools", SimpleNamespace(
        AppHelper=SimpleNamespace(callAfter=lambda callback, *args: callbacks.put((callback, args))),
        MachSignals=SimpleNamespace(signal=signals.__setitem__)))
    signal_calls = []

    def restore(signum, handler):
        assert get_ident() == main_thread
        signal_calls.append(("restore", signum, handler))

    def replay(signum):
        assert get_ident() == main_thread and stopped
        signal_calls.append(("replay", signum))

    monkeypatch.setattr("backend.foreground_macos.signal", SimpleNamespace(
        SIGINT=2, SIGTERM=15, getsignal=lambda signum: f"original-{signum}", signal=restore, raise_signal=replay))

    run_hub_server(server, ["listener"])
    assert stopped and set(signals) == {2, 15}
    assert signal_calls == [("restore", 2, "original-2"), ("restore", 15, "original-15"),
                            *(("replay", signum) for signum in reversed(delivered))]


def test_cocoa_requirement_matches_mac_agent_and_skips_windows():
    root = Path(__file__).resolve().parents[2]
    hub, agent = (
        Requirement(next(line for line in (root / folder / "requirements.txt").read_text(encoding="utf-8").splitlines()
                         if line.startswith("pyobjc-framework-Cocoa")))
        for folder in ("backend", "mac_agent")
    )
    assert hub.specifier == agent.specifier
    assert hub.marker.evaluate({"sys_platform": "darwin"})
    assert not hub.marker.evaluate({"sys_platform": "win32"})
