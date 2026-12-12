from queue import Empty, Queue
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import httpx

from mac_agent import agent


CONFIG = SimpleNamespace(device_id="mac")
COMMAND = {"id": "one", "action": "display_lock"}


def run_worker(directory, client, *steps):
    stopped = Event()
    waits = []
    batches = iter(steps)

    def receive(timeout):
        waits.append(timeout)
        step = next(batches, None)
        if step is None:
            stopped.set()
            return []
        if callable(step):
            step()
            raise Empty
        return step

    agent.command_worker(client, CONFIG, directory, None, stopped, Queue(), None, None, Event(), receive)
    return waits


def test_idle_worker_reads_once_and_prunes_only_at_expiry(tmp_path, monkeypatch):
    path = tmp_path / "command-receipts.json"
    clock = Mock(return_value=100)
    monkeypatch.setattr(agent, "time", clock)
    agent.save_state(path, {"one": {"time": 90, "reported": True, "result": {"ok": True}}})
    load, save = Mock(wraps=agent.load_state), Mock(wraps=agent.save_state)
    monkeypatch.setattr(agent, "load_state", load)
    monkeypatch.setattr(agent, "save_state", save)
    process = Mock(wraps=agent.process_commands)
    monkeypatch.setattr(agent, "process_commands", process)

    def expire():
        save.assert_not_called()
        clock.return_value = 90 + agent.RECEIPT_TTL

    waits = run_worker(tmp_path, Mock(), [], [], lambda: None, expire)
    assert waits[1:-1] == [agent.RECEIPT_TTL - 10] * 3
    assert waits[-1] == agent.RECEIPT_TTL
    load.assert_called_once_with(path, {})
    save.assert_called_once_with(path, {})
    assert process.call_count == 2


def test_retry_and_restart_preserve_durable_reservation(tmp_path, monkeypatch):
    path = tmp_path / "command-receipts.json"

    def check_reservation(*args, **kwargs):
        receipt = agent.load_state(path, {})["one"]
        assert not receipt["reported"] and not receipt["result"]["ok"]

    execute = Mock(side_effect=check_reservation)
    monkeypatch.setattr(agent, "execute_command", execute)
    client = Mock()
    client.post.side_effect = [httpx.ConnectError("offline"), Mock()]
    run_worker(tmp_path, client, [COMMAND, COMMAND])
    assert not agent.load_state(path, {})["one"]["reported"]
    waits = run_worker(tmp_path, client, lambda: None, [COMMAND])
    assert waits[0] == agent.HEARTBEAT_SECONDS and waits[1] > agent.HEARTBEAT_SECONDS
    assert agent.load_state(path, {})["one"]["reported"]
    run_worker(tmp_path, client, [COMMAND])
    assert client.post.call_count == 2
    execute.assert_called_once()


def test_failed_result_save_reloads_reservation_without_replaying(tmp_path, monkeypatch):
    execute, client = Mock(return_value=None), Mock()
    monkeypatch.setattr(agent, "execute_command", execute)
    save = agent.save_state

    def fail_result(path, receipts):
        if receipts["one"]["result"]["ok"]:
            raise OSError("disk full")
        save(path, receipts)

    monkeypatch.setattr(agent, "save_state", fail_result)
    run_worker(tmp_path, client, [COMMAND], [COMMAND])
    execute.assert_called_once()
    client.post.assert_called_once()
    assert not client.post.call_args.kwargs["json"]["ok"]
    assert agent.load_state(tmp_path / "command-receipts.json", {})["one"]["reported"]


def test_shutdown_wakes_idle_command_and_sampling_workers():
    stopped, inbox, hint, media = Event(), agent.SceneInbox(), Event(), Event()
    inbox.wake = Mock()
    stopped.set()
    agent.wake_on_stop(stopped, inbox, hint, media)
    inbox.wake.assert_called_once()
    assert inbox.get_nowait() == [] and hint.is_set() and media.is_set()
