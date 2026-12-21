import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import runpy
import sys
from threading import Thread
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest

from backend import agents, main
from backend.ai_tasks_hub import AiTasksHub
from backend.config import AiTasksConfig, Settings
from backend.tests.hostauth import HOST_DENIAL, host_client, pair_client
from mac_agent import ai_tasks, claude_hooks


SETUP = "/api/setup/config"
STATUS = "/api/ai-tasks"
NOW = 1_800_000_000_000
HOUR = 3_600_000
DEFAULT_CONFIG = {"enabled": False, "codex": True, "claude_code": True, "retention_hours": 12, "claude_hooks": {},
                  "push": {"enabled": False, "needs_user": True, "completed": True, "error": True}}
SHARED = {"Authorization": "Bearer agent-enrollment-secret"}


@pytest.fixture
def worker_modules(monkeypatch, tmp_path):
    workers = SimpleNamespace(runners=[], hook_calls=[], installed=False, hook_error=None)

    class Collector:
        def __init__(self, **options):
            self.options = options
            self.configure = Mock()
            self.close = Mock()

    class Runner:
        def __init__(self, collector, on_change):
            self.collector = collector
            self.on_change = on_change
            self.start = Mock()
            self.stop = Mock()
            workers.runners.append(self)

    monkeypatch.setattr(ai_tasks, "AiTaskCollector", Collector)
    monkeypatch.setattr(ai_tasks, "AiTaskRunner", Runner)
    monkeypatch.setattr(ai_tasks, "default_hook_events_path", lambda: tmp_path / "claude-hook-events.jsonl")

    def apply(desired):
        workers.hook_calls.append((desired, claude_hooks.hook_command()))
        if not workers.hook_error:
            workers.installed = desired
        return {"installed": workers.installed, "error": workers.hook_error}

    hook_command = Mock(side_effect=lambda: f"{sys.executable if getattr(sys, 'frozen', False) else 'python'} --claude-hook")
    monkeypatch.setattr(claude_hooks, "hook_command", hook_command)
    monkeypatch.setattr(claude_hooks, "install", lambda: apply(True))
    monkeypatch.setattr(claude_hooks, "remove", lambda: apply(False))
    monkeypatch.setattr(claude_hooks, "status", lambda **_: {
        "installed": workers.installed, "current": workers.installed, "error": None,
    })
    return workers


@pytest.fixture
def hub(monkeypatch, tmp_path, worker_modules):
    clock = SimpleNamespace(wall=NOW / 1000, monotonic=200)

    async def idle(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(agents, "monotonic", lambda: clock.monotonic)
    monkeypatch.setattr(main, "host_identity", lambda: {"platform": "windows", "name": "Workstation"})
    monkeypatch.setattr(main, "AiTasksHub", lambda *args: AiTasksHub(
        *args, clock=lambda: clock.wall, retry_clock=lambda: clock.monotonic))
    monkeypatch.setattr(main.HubMonitor, "run", idle)
    monkeypatch.setattr(main.NativeInventory, "poll_peripherals", idle)
    monkeypatch.setattr(main.HostFeatures, "run", idle)
    monkeypatch.setattr(main.RateHistory, "sample", idle)
    monkeypatch.setattr("backend.foreground_windows.WindowsForeground", Mock(return_value=Mock()))
    monkeypatch.setattr(main, "startup_sessions", lambda *args: main.HostSessions())
    path = tmp_path / "settings.json"

    def create(**config):
        path.write_text(json.dumps({"agents": {"token": "agent-enrollment-secret"}, **config}), encoding="utf-8")
        app = main.create_app(main.load_settings(path), data_dir=tmp_path / "state", config_path=path,
                              tailnet_listeners={"100.80.1.2"})
        return app, TestClient(app, base_url="http://127.0.0.1:3993", client=("127.0.0.1", 50000))

    return SimpleNamespace(create=create, clock=clock, path=path)


def task(session, state="running", activity=NOW, *, tool="codex", ended=None, **fields):
    return {"id": f"{tool}:claimed:{session}", "tool": tool, "device_id": "claimed", "device_name": "Untrusted",
            "project": "Vitals", "title": "Check status", "state": state, "detail": None, "confidence": "confirmed",
            "client": "cli", "turn_started_at": activity, "last_activity_at": activity, "ended_at": ended, **fields}


def enroll(client, device):
    response = client.post(f"/api/agents/{device}/enroll", headers=SHARED, json={"kind": "agent", "name": device})
    return {"Authorization": "Bearer " + response.json()["device_token"]}


def beat(client, device, headers, *, rows=None, seq=1, when=NOW, epoch="1" * 32, **overrides):
    payload = {"name": f"{device} Mac", "os": "macos",
               "timestamp": datetime.fromtimestamp(when / 1000, timezone.utc).isoformat()}
    if rows is not None:
        payload["ai_tasks"] = {"tasks": rows, "seq": seq, "epoch": epoch, "hooks": {"installed": True, "error": None}}
    return client.post(f"/api/agents/{device}/heartbeat", headers=headers, json={**payload, **overrides})


@pytest.mark.parametrize("invalid", [
    {"enabled": 1}, {"codex": "true"}, {"claude_code": None}, {"retention_hours": 0}, {"retention_hours": 73},
    {"retention_hours": True}, {"retention_hours": "12"}, {"claude_hooks": {"host": "false"}},
    {"claude_hooks": {"device/other": True}}, {"unexpected": False}, {"push": {"enabled": 1}},
    {"push": {"error": "true"}}, {"push": {"extra": False}},
])
def test_strict_config_validation(invalid):
    assert Settings().ai_tasks.model_dump() == DEFAULT_CONFIG
    with pytest.raises(ValidationError):
        Settings(ai_tasks=invalid)


def test_config_uses_host_proof_and_revisions(hub):
    app, public = hub.create()
    host = host_client(app)
    remote = TestClient(app, base_url="http://100.80.1.2:3993", client=("100.80.1.2", 50000),
                        headers=host.headers, cookies=host.cookies)
    revision = host.get(SETUP).json()["revision"]
    assert host.get(SETUP).json()["ai_tasks"] == DEFAULT_CONFIG
    for client in (public, remote):
        assert client.get(SETUP).json() == HOST_DENIAL
        assert client.patch(SETUP, json={"ai_tasks": {"enabled": True}}).json() == HOST_DENIAL
    assert host.patch(SETUP, json={"revision": revision, "ai_tasks": {"retention_hours": "6"}}).status_code == 422
    updated = host.patch(SETUP, json={"revision": revision, "ai_tasks": {"retention_hours": 6, "codex": False}})
    assert updated.status_code == 200
    assert updated.json()["ai_tasks"] == {**DEFAULT_CONFIG, "retention_hours": 6, "codex": False}
    assert updated.json()["restart_required"] is False
    stale = host.patch(SETUP, json={"revision": revision, "ai_tasks": {"enabled": True}})
    assert stale.status_code == 409 and stale.json()["code"] == "config_changed"
    assert json.loads(hub.path.read_text())["ai_tasks"] == {"retention_hours": 6, "codex": False}


def test_host_runner_lifecycle_and_live_updates(hub, worker_modules):
    app, client = hub.create()
    with client, metrics_socket(app, client) as websocket:
        off = {"enabled": False, "codex_tasks_enabled": False, "retention_hours": 12,
               "tasks": [], "devices": [], "updated_at": NOW}
        response = client.get(STATUS)
        assert response.json() == off and response.headers["cache-control"] == "no-store"
        assert worker_modules.runners == worker_modules.hook_calls == []
        pair_client(app, client)
        host = client
        enabled = host.patch(SETUP, json={"ai_tasks": {"enabled": True, "claude_hooks": {"host": True}}})
        assert enabled.status_code == 200
        (runner,) = worker_modules.runners
        runner.start.assert_called_once_with()
        assert runner.collector.options["device_id"] == "host"
        assert runner.collector.options["device_name"] == "Workstation"
        assert runner.collector.options["hook_events_path"].name == "claude-hook-events.jsonl"
        enabled_view = client.get(STATUS).json()
        assert enabled_view["devices"] == [{"device_id": "host", "device_name": "Workstation", "online": True,
                                            "collecting": True, "hooks": {"desired": True, "installed": True, "error": None}}]
        assert next_task_frame(websocket) == {"type": "ai_tasks", **enabled_view}
        hub.clock.wall += 1
        thread = Thread(target=runner.on_change, args=([task("local")],))
        thread.start()
        thread.join()
        changed = next_task_frame(websocket)
        assert changed["updated_at"] == NOW + 1000
        assert [row["id"] for row in changed["tasks"]] == ["codex:host:local"]
        assert host.patch(SETUP, json={"ai_tasks": {"retention_hours": 5}}).status_code == 200
        runner.collector.configure.assert_called_once_with(codex=True, claude_code=True, retention_hours=5)
        assert len(worker_modules.runners) == len(worker_modules.hook_calls) == 1
        assert next_task_frame(websocket)["retention_hours"] == 5
        assert host.patch(SETUP, json={"ai_tasks": {"enabled": False}}).status_code == 200
        runner.stop.assert_called_once_with()
        runner.collector.close.assert_called_once_with()
        assert worker_modules.hook_calls == [(True, "python --claude-hook"), (False, "python --claude-hook")]
        assert next_task_frame(websocket) == {"type": "ai_tasks", **client.get(STATUS).json()}
        assert host.patch(SETUP, json={"ai_tasks": {"enabled": True}}).status_code == 200
        restarted = worker_modules.runners[-1]
        assert restarted is not runner
    restarted.stop.assert_called_once_with()
    restarted.collector.close.assert_called_once_with()


@contextmanager
def metrics_socket(app, client):
    endpoint = next(route.endpoint for route in app.routes if getattr(route, "path", "") == "/ws/metrics")
    frames, accepted, stop = asyncio.Queue(), asyncio.Event(), asyncio.Event()

    async def receive():
        await stop.wait()
        return {"type": "websocket.disconnect"}

    async def receive_json():
        return await asyncio.wait_for(frames.get(), 2)

    socket = SimpleNamespace(app=app, accept=AsyncMock(side_effect=accepted.set), receive=receive, send_json=frames.put)
    task = client.portal.start_task_soon(endpoint, socket)
    try:
        client.portal.call(asyncio.wait_for, accepted.wait(), 2)
        yield lambda: client.portal.call(receive_json)
    finally:
        client.portal.call(stop.set)
        task.result(2)


def next_task_frame(receive_json):
    for _ in range(10):
        frame = receive_json()
        if frame.get("type") == "ai_tasks":
            return frame
    pytest.fail("No AI task status frame")


def test_heartbeat_validation_merge_and_expiry(hub, monkeypatch):
    app, client = hub.create(ai_tasks={"enabled": True, "retention_hours": 1, "claude_hooks": {"one": True}})
    registry = None
    restore = agents.AgentRegistry.restore_profiles

    def capture(self, **kwargs):
        nonlocal registry
        registry = self
        restore(self, **kwargs)

    monkeypatch.setattr(agents.AgentRegistry, "restore_profiles", capture)
    with client:
        one, two = enroll(client, "one"), enroll(client, "two")
        report = beat(client, "one", one, rows=[
            task("done", "completed", NOW - 1), task("newer", activity=NOW - 10),
            task("expired", "error", NOW, ended=NOW - HOUR - 1),
            task("wrong-state", state="unknown"), task("bad-time", last_activity_at=True),
            task("project-long", project="x" * 81),
            task("absolute", project=r"C:\private\path"), task("extra", prompt="sensitive text"),
            task("bad-client", client="browser"), task("bad-detail", detail="other"),
            task("bad-confidence", confidence="maybe"), task("bad-device", device_id=3),
            task("needs", "needs_user", NOW - 50, detail="approval", tool="claude_code"),
        ])
        assert report.status_code == 200
        assert report.json()["ai_tasks_ack"] == 1
        expected_config = {**DEFAULT_CONFIG, "enabled": True, "retention_hours": 1}
        del expected_config["push"]  # Notification policy stays on the hub.
        assert report.json()["ai_tasks_config"] == {**expected_config, "claude_hooks": True}
        assert beat(client, "two", one, rows=[task("unauthorized")]).status_code == 401
        second = beat(client, "two", two, rows=[task("old", activity=NOW - 20), task("error", "error", NOW - 1)])
        assert second.json()["ai_tasks_config"] == {**expected_config, "claude_hooks": False}
        assert beat(client, "one", one, rows=[], seq=0, when=NOW - 1).json()["ai_tasks_ack"] is None
        assert beat(client, "one", one, ai_tasks={"tasks": [], "seq": True, "hooks": {}}).json()["ai_tasks_ack"] is None
        view = client.get(STATUS).json()
        assert [row["id"] for row in view["tasks"]] == ["claude_code:one:needs", "codex:one:newer", "codex:two:old",
                                                        "codex:two:error", "codex:one:done"]
        assert [(row["device_id"], row["device_name"]) for row in view["tasks"]] == [
            (device, f"{device} Mac") for device in ("one", "one", "two", "two", "one")]
        registry.flush_profiles()
        with registry.connect() as db:
            assert all("ai_tasks" not in json.loads(row[0]) for row in db.execute(
                "SELECT snapshot FROM agent_profiles WHERE snapshot IS NOT NULL"))
        malformed = client.post("/api/agents/one/heartbeat", headers=one, json={"ai_tasks": {"private": "hidden"}})
        assert malformed.status_code == 422 and "hidden" not in malformed.text

        hub.clock.wall += 25
        hub.clock.monotonic += 25
        view = client.get(STATUS).json()
        assert len(view["tasks"]) == 5
        assert all(not row["online"] and not row["collecting"] for row in view["devices"][1:])
        hub.clock.wall += 3600
        hub.clock.monotonic += 3600
        assert beat(client, "two", two).status_code == 200  # Reconnect without replaying an expired snapshot.
        assert client.get(STATUS).json()["tasks"] == []
        sixty = [task(f"session-{index}") for index in range(60)]
        beat(client, "two", two, rows=sixty, when=NOW + HOUR + 25_000)
        assert len(client.get(STATUS).json()["tasks"]) == 50
        pair_client(app, client)
        host = client
        assert host.patch(SETUP, json={"ai_tasks": {"enabled": False}}).status_code == 200
        disabled = beat(client, "one", one, rows=sixty).json()
        assert disabled["ai_tasks_config"] == {"enabled": False, "claude_hooks": False}
        assert disabled["ai_tasks_ack"] is None
        assert client.get(STATUS).json()["tasks"] == []
        assert host.patch(SETUP, json={"ai_tasks": {"enabled": True}}).status_code == 200
        assert client.get(STATUS).json()["tasks"] == []


def test_frozen_hook_command_only_applies_policy_changes(monkeypatch, worker_modules):
    executable = r"C:\Program Files\Vitals\vitals-hub.exe"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", executable)

    async def scenario():
        enabled = AiTasksConfig(enabled=True)
        hub = AiTasksHub(agents.AgentRegistry(), enabled, {"platform": "windows", "name": "PC"}, Mock())
        await hub.start()
        await hub.configure(enabled)
        await hub.configure(AiTasksConfig(enabled=True, claude_hooks={"host": True, "one": True}))
        await hub.configure(AiTasksConfig(enabled=True, claude_hooks={"host": True, "one": False}))
        await hub.configure(AiTasksConfig(enabled=True, claude_hooks={"host": False}))
        await hub.stop()

    asyncio.run(scenario())
    assert worker_modules.hook_calls == [(desired, f"{executable} --claude-hook") for desired in (True, False)]


def test_off_at_start_reconciles_and_retries_on_existing_monitor_ticks(worker_modules):
    async def scenario():
        clock = [0]
        config = AiTasksConfig(claude_hooks={"host": True})
        hub = AiTasksHub(agents.AgentRegistry(), config, {"platform": "windows", "name": "PC"}, Mock(),
                         retry_clock=lambda: clock[0])
        worker_modules.installed = True
        worker_modules.hook_error = "write_failed"
        await hub.start()
        assert hub.host_hooks == {"installed": True, "error": "write_failed"}
        clock[0] = 59
        hub.monitor_tick()
        assert hub.hook_retry is None
        clock[0] += 1
        worker_modules.hook_error = None
        hub.monitor_tick()
        await hub.hook_retry
        assert hub.host_hooks == {"installed": False, "error": None}
        assert worker_modules.runners == []
        await hub.stop()

    asyncio.run(scenario())
    assert [value for value, _ in worker_modules.hook_calls] == [False, False]


def test_hub_sanitizes_titles_and_rejects_unrecognized_hook_codes(hub):
    _, client = hub.create(ai_tasks={"enabled": True})
    with client:
        headers = enroll(client, "one")
        title = "Read /" + "private/" * 10 + "report.txt"
        report = beat(client, "one", headers, rows=[
            task("file", title=title),
            task("url", title="Go https://user:secret@host/path?token=secret"),
        ])
        assert report.json()["ai_tasks_ack"] == 1
        assert [row["title"] for row in client.get(STATUS).json()["tasks"]] == [
            "Read report.txt", "Go https://host/path",
        ]
        bad_report = {"tasks": [], "seq": 2, "hooks": {"installed": False, "error": "unknown_error"}}
        assert beat(client, "one", headers, ai_tasks=bad_report).json()["ai_tasks_ack"] is None
        assert len(client.get(STATUS).json()["tasks"]) == 2
        bad_report["hooks"]["error"] = "settings_changed"
        assert beat(client, "one", headers, ai_tasks=bad_report).json()["ai_tasks_ack"] == 2


def test_acks_use_sequence_and_epoch_without_wall_clock_ordering(hub):
    _, client = hub.create(ai_tasks={"enabled": True})
    with client:
        headers = enroll(client, "one")
        assert beat(client, "one", headers).json()["ai_tasks_ack"] is None
        assert beat(client, "one", headers, rows=[task("first")], seq=3).json()["ai_tasks_ack"] == 3
        assert beat(client, "one", headers, rows=[task("second")], seq=4, when=NOW - HOUR).json()["ai_tasks_ack"] == 4
        assert beat(client, "one", headers).json()["ai_tasks_ack"] == 4
        assert beat(client, "one", headers, rows=[], seq=3).json()["ai_tasks_ack"] is None
        assert beat(client, "one", headers, rows=[task("current")], seq=1, epoch="2" * 32,
                    when=NOW - 2 * HOUR).json()["ai_tasks_ack"] == 1
        assert beat(client, "one", headers, rows=[], seq=5).json()["ai_tasks_ack"] is None
        assert [row["id"] for row in client.get(STATUS).json()["tasks"]] == ["codex:one:current"]


def test_hub_ages_open_snapshots_and_requests_resend_after_offline(hub):
    _, client = hub.create(ai_tasks={"enabled": True, "retention_hours": 1})
    with client:
        headers = enroll(client, "one")
        rows = [task("old", "needs_user", activity=NOW - 1_800_001), task("new")]
        beat(client, "one", headers, rows=rows)
        view = {task["id"].split(":")[-1]: task for task in client.get(STATUS).json()["tasks"]}
        assert (view["old"]["state"], view["old"]["detail"], view["old"]["confidence"]) == ("error", "stale", "inferred")
        offline = agents.OFFLINE_AFTER + 120
        hub.clock.wall += offline - 1
        hub.clock.monotonic += offline - 1
        assert client.get(STATUS).json()["tasks"][0]["state"] == "running"
        hub.clock.wall += 1
        hub.clock.monotonic += 1
        view = {task["id"].split(":")[-1]: task for task in client.get(STATUS).json()["tasks"]}
        assert (view["new"]["state"], view["new"]["detail"], view["new"]["ended_at"]) == (
            "error", "stale", NOW + offline * 1000,
        )
        assert beat(client, "one", headers).json()["ai_tasks_ack"] is None
        assert beat(client, "one", headers).json()["ai_tasks_ack"] is None
        assert beat(client, "one", headers, rows=rows).json()["ai_tasks_ack"] == 1
        assert client.get(STATUS).json()["tasks"][0]["state"] == "running"


def test_claude_hook_argv_exits_before_server_import(monkeypatch):
    fake = ModuleType("mac_agent.claude_hook")
    fake.main = Mock(return_value=0)
    monkeypatch.setitem(sys.modules, fake.__name__, fake)
    monkeypatch.setattr(sys, "argv", ["vitals-hub", "--claude-hook"])
    server = Mock(side_effect=AssertionError("The server was started"))
    monkeypatch.setattr(main, "run_hub", server)
    with pytest.raises(SystemExit) as result:
        main.main()
    assert result.value.code == 0
    server.assert_not_called()
    monkeypatch.setitem(sys.modules, "backend.main", None)
    entrypoint = Path(__file__).resolve().parents[2] / "desktop" / "scripts" / "sidecar_entry.py"
    with pytest.raises(SystemExit) as result:
        runpy.run_path(str(entrypoint), run_name="__main__")
    assert result.value.code == 0 and fake.main.call_count == 2
