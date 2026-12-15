import json
from queue import Queue
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from mac_agent import agent, ai_tasks, claude_hooks


CONFIG = {"enabled": True, "codex": True, "claude_code": True, "retention_hours": 12, "claude_hooks": True}
DEVICE = SimpleNamespace(device_id="test-mac", device_name="Existing Mac Name")


@pytest.fixture
def transport(monkeypatch):
    monkeypatch.setattr(agent.keyboard_policy, "status", dict)
    monkeypatch.setattr(agent.screenshot, "screen_recording_allowed", lambda: False)
    payloads = []
    hub = SimpleNamespace(config=None, ack=None, reject=False, error=False, during_post=None)

    def post(request):
        payloads.append(json.loads(request.content))
        if hub.error:
            raise httpx.ConnectError("synthetic network gap")
        if hub.during_post:
            hub.during_post()
        reply = {"commands": []}
        if "ai_tasks" in payloads[-1]:
            hub.ack = None if hub.reject else payloads[-1]["ai_tasks"]["seq"]
        reply["ai_tasks_ack"] = hub.ack
        if hub.config is not None:
            reply["ai_tasks_config"] = hub.config
        return httpx.Response(200, json=reply)

    with httpx.Client(base_url="http://synthetic.test", transport=httpx.MockTransport(post)) as client:
        hint = Event()
        publisher = agent.SnapshotPublisher(client, DEVICE, None, Queue(), refresh_hint=hint)
        yield publisher, hub, payloads, hint
        publisher.close_ai_tasks()


@pytest.fixture
def fakes(monkeypatch):
    instances = []
    collector = Mock()

    class Runner:
        def __init__(self, source, on_change):
            self.collector = source
            self.change = on_change
            self.start = Mock()
            self.stop = Mock()
            instances.append(self)

    create = Mock(return_value=collector)
    hooks = SimpleNamespace(installed=False, error=None)

    def update(desired):
        if hooks.error is None:
            hooks.installed = desired
        return {"installed": hooks.installed, "error": hooks.error}

    install = Mock(side_effect=lambda: update(True))
    remove = Mock(side_effect=lambda: update(False))
    status = Mock(side_effect=lambda **_: {"installed": hooks.installed, "current": hooks.installed, "error": None})
    monkeypatch.setattr(ai_tasks, "AiTaskCollector", create)
    monkeypatch.setattr(ai_tasks, "AiTaskRunner", Runner)
    monkeypatch.setattr(claude_hooks, "install", install)
    monkeypatch.setattr(claude_hooks, "remove", remove)
    monkeypatch.setattr(claude_hooks, "status", status)
    return SimpleNamespace(create=create, collector=collector, runners=instances, install=install, remove=remove,
                           hooks=hooks, status=status)


def test_disabled_and_absent_config_do_not_start_collection(transport, fakes, monkeypatch):
    publisher, hub, payloads, hint = transport

    def forbidden(*args, **kwargs):
        pytest.fail("Disabled AI task publisher accessed a file or started a thread")

    for module, name in ((ai_tasks, "_file_stat"), (ai_tasks, "_entries"), (ai_tasks, "default_hook_events_path"),
                         (ai_tasks, "AiTaskCollector"), (ai_tasks, "AiTaskRunner"), (agent, "Timer"),
                         (claude_hooks, "remove"), (claude_hooks, "install")):
        monkeypatch.setattr(module, name, forbidden)
    for hub.config in (None, {"enabled": False, "claude_hooks": True}, None):
        publisher._post()
    assert all("ai_tasks" not in payload for payload in payloads)
    assert not publisher.ai_tasks.enabled and not hint.is_set()
    fakes.status.assert_called_once_with(details=True)


def test_enable_reconfigure_and_disable_with_one_hook_update_per_change(transport, fakes):
    publisher, hub, payloads, _ = transport
    hub.config = CONFIG
    publisher._post()
    assert "ai_tasks" not in payloads[-1]
    fakes.create.assert_called_once_with(device_id=DEVICE.device_id, device_name=DEVICE.device_name,
                                         codex=True, claude_code=True, retention_hours=12)
    runner, = fakes.runners
    runner.start.assert_called_once()
    runner.change([{"tool": "codex", "id": "test"}])
    publisher._post()
    assert payloads[-1]["ai_tasks"]["tasks"] == [{"tool": "codex", "id": "test"}]
    assert payloads[-1]["ai_tasks"]["hooks"] == {"installed": True, "error": None}
    first_seq = payloads[-1]["ai_tasks"]["seq"]
    publisher._post()
    assert "ai_tasks" not in payloads[-1]
    fakes.install.assert_called_once()
    hub.config = {**CONFIG, "codex": False, "claude_hooks": False, "retention_hours": 24}
    publisher._post()
    fakes.collector.configure.assert_called_once_with(codex=False, claude_code=True, retention_hours=24)
    publisher._post()
    assert payloads[-1]["ai_tasks"]["tasks"] == []
    assert payloads[-1]["ai_tasks"]["seq"] > first_seq
    assert payloads[-1]["ai_tasks"]["hooks"] == {"installed": False, "error": None}
    fakes.remove.assert_called_once()
    hub.config = None
    publisher._post()
    publisher._post()
    runner.stop.assert_called_once()
    fakes.collector.close.assert_called_once()
    fakes.remove.assert_called_once()
    assert "ai_tasks" not in payloads[-1]


def test_resends_once_after_restart_or_failed_heartbeat(transport, fakes):
    publisher, hub, payloads, _ = transport
    hub.config = CONFIG
    publisher._post()
    fakes.runners[0].change([{"tool": "codex", "id": "stable"}])
    publisher._post()
    first = payloads[-1]["ai_tasks"]
    hub.ack = None
    publisher._post()
    assert "ai_tasks" not in payloads[-1]
    publisher._post()
    resent = payloads[-1]["ai_tasks"]
    assert resent == first
    publisher._post()
    assert "ai_tasks" not in payloads[-1]
    hub.error = True
    with pytest.raises(httpx.ConnectError):
        publisher._post()
    hub.error = False
    publisher._post()
    assert payloads[-1]["ai_tasks"]["tasks"] == first["tasks"]
    assert payloads[-1]["ai_tasks"]["seq"] == resent["seq"]
    publisher._post()
    assert "ai_tasks" not in payloads[-1]
    fakes.install.assert_called_once()


def test_delivered_payload_does_not_ack_change_during_post(transport, fakes, monkeypatch):
    publisher, hub, payloads, hint = transport
    clock = [0]
    monkeypatch.setattr(agent, "monotonic", lambda: clock[0])
    hub.config = CONFIG
    publisher._post()
    runner, = fakes.runners
    assert hint.is_set()
    hint.clear()
    runner.change([{"tool": "codex", "id": "first"}])
    assert not hint.is_set()
    clock[0] = 2
    hub.during_post = lambda: runner.change([{"tool": "codex", "id": "second"}])
    publisher._post()
    assert hint.is_set() and payloads[-1]["ai_tasks"]["tasks"][0]["id"] == "first"
    hub.during_post = None
    publisher._post()
    assert payloads[-1]["ai_tasks"]["tasks"][0]["id"] == "second"


def test_disabling_removes_previously_requested_hooks_once(transport, fakes):
    publisher, hub, payloads, _ = transport
    hub.config = CONFIG
    publisher._post()
    hub.config = {**CONFIG, "enabled": False}
    publisher._post()
    publisher._post()
    assert "ai_tasks" not in payloads[-1]
    assert not publisher.ai_tasks.enabled
    fakes.remove.assert_called_once()


def test_first_disabled_config_removes_existing_hooks_and_retries_with_backoff(transport, fakes, monkeypatch):
    publisher, hub, _, hint = transport
    clock = [0]
    monkeypatch.setattr(agent, "monotonic", lambda: clock[0])
    fakes.hooks.installed = True
    fakes.hooks.error = "write_failed"
    hub.config = {"enabled": False, "claude_hooks": True}
    for stamp, attempts in ((0, 1), (59, 1), (60, 2), (359, 2), (360, 3), (1259, 3), (1260, 4)):
        clock[0] = stamp
        publisher._post()
        assert fakes.remove.call_count == attempts
        assert publisher.ai_tasks.hook_policy.result == {"installed": True, "error": "write_failed"}
    fakes.hooks.error = None
    clock[0] += 900
    publisher._post()
    assert fakes.remove.call_count == 5 and not fakes.hooks.installed
    assert not publisher.ai_tasks.enabled and not hint.is_set()
    fakes.create.assert_not_called()


def test_rejected_report_is_retried_until_accepted(transport, fakes):
    publisher, hub, payloads, _ = transport
    hub.config = CONFIG
    publisher._post()
    hub.reject = True
    publisher._post()
    first = payloads[-1]["ai_tasks"]
    assert len(first["epoch"]) == 32
    publisher._post()
    assert payloads[-1]["ai_tasks"] == first
    hub.reject = False
    publisher._post()
    assert payloads[-1]["ai_tasks"] == first
    publisher._post()
    assert "ai_tasks" not in payloads[-1]


def test_throttled_change_schedules_deferred_wake(transport, fakes, monkeypatch):
    publisher, hub, _, hint = transport
    clock = [10]
    monkeypatch.setattr(agent, "monotonic", lambda: clock[0])
    timer = Mock()
    create_timer = Mock(return_value=timer)
    monkeypatch.setattr(agent, "Timer", create_timer)
    hub.config = CONFIG
    publisher._post()
    hint.clear()
    runner, = fakes.runners
    clock[0] += 0.5
    runner.change([{"tool": "codex", "id": "changed"}])
    assert not hint.is_set()
    create_timer.assert_called_once()
    delay, fire = create_timer.call_args.args
    assert delay == 1.5
    timer.start.assert_called_once()
    clock[0] += delay
    fire()
    assert hint.is_set()
