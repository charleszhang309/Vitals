from datetime import datetime
from hashlib import sha256
from io import BytesIO
import json
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from mac_agent import agent, macos
from mac_agent.core_audio import AudioPropertyError, CoreAudio
from mac_agent.reminders import sync_once


def test_desktop_agent_uses_saved_names_and_defaults(monkeypatch):
    monkeypatch.setattr(agent.socket, "gethostname", lambda: "Mac-name.local")
    head = b'{"server_url":"https://hub.example.test","token":"fixture-token","device_id":"mac"'
    configured = agent.desktop_config(BytesIO(head + b',"device_name":"Studio","reminders_list":"Work"}\n'))
    assert configured.device_name == "Studio" and configured.reminders_list == "Work"
    fallback = agent.desktop_config(BytesIO(head + b'}\n'))
    assert fallback.device_name == "Mac-name" and fallback.reminders_list is None


def test_reminders_status_uses_the_existing_heartbeat(monkeypatch):
    monkeypatch.setattr(agent.keyboard_policy, "status", lambda: {})
    monkeypatch.setattr(agent.screenshot, "screen_recording_allowed", lambda: False)
    config = SimpleNamespace(device_id="mac", device_name="Mac", reminders_list=None, client=Mock())
    client = Mock()
    client.post.return_value.json.return_value = {"commands": []}
    publisher = agent.SnapshotPublisher(client, config, None, Mock())
    config.client.return_value.__enter__ = Mock()
    config.client.return_value.__exit__ = Mock()
    sync = Mock(side_effect=[4, httpx.ConnectError("private detail")])
    monkeypatch.setattr(agent, "sync_once", sync)
    stopped = Mock()
    stopped.is_set.side_effect = [False, False, True]
    agent.sync_reminders(config, None, stopped, publisher)
    client.post.assert_not_called()
    publisher.hardware({}, 0, None)
    status = client.post.call_args.kwargs["json"]["reminders"]
    assert status["list_name"] is None and status["item_count"] == 4 and status["last_error"] == "hub"
    assert datetime.fromisoformat(status["last_success_at"]).utcoffset() is not None
    assert "private detail" not in str(status)


def test_scene_restore_wakes_an_idle_heartbeat_without_waiting_for_the_interval(monkeypatch):
    monkeypatch.setattr(agent, "monotonic", lambda: 0)
    wake, stopped = Event(), Event()
    refresh = agent.AudioRefresh(wake)
    volume = {"input_muted": True}
    sampler = Mock()
    sampler.sample_idle.side_effect = dict
    sampler.sample_volume_update.return_value = ({"volume": volume}, frozenset())
    publisher = Mock(live=False, interval=25)
    samples = []

    def send(snapshot, *_):
        samples.append(snapshot)
        if len(samples) == 2:
            stopped.set()
        return "volume" in snapshot

    def idle_wait(timeout):
        assert timeout == 25
        if len(samples) == 1:
            refresh.request()
            assert wake.is_set()

    publisher.hardware.side_effect = send
    monkeypatch.setattr(wake, "wait", idle_wait)
    agent.hardware_heartbeats(publisher, sampler, SimpleNamespace(ident=1), stopped, wake, refresh)
    assert samples == [{}, {"volume": volume}]
    sampler.sample_volume_update.assert_called_once_with(force=True)
    assert refresh.pending() is None


def test_sampler_uses_ids_from_the_sampled_defaults_and_rejects_aba_controls(monkeypatch):
    monkeypatch.setattr(macos, "audio_tool", lambda: "tool")
    monkeypatch.setattr(macos, "audio_devices", lambda *_: {"a": ("A", "1"), "b": ("B", "2")})
    assert macos.AudioInventory().devices("tool", (1, None))[0][0] == "a"
    monkeypatch.setattr(macos, "default_audio_devices", lambda: (1, None))
    monkeypatch.setattr(macos, "read_input_mute", lambda: None)
    monkeypatch.setattr(macos, "input_level", lambda device=None: None)
    sampler = macos.Sampler.__new__(macos.Sampler)
    sampler.audio_inventory = macos.AudioInventory()
    listener = Mock(device=2)
    listener.snapshot.return_value = {"percent": 25, "muted": False}
    sampler.output_listener = listener
    reading, unstable = sampler._read_volume()
    assert unstable == {"output", "input"} and reading["device_id"] is None and reading["percent"] is None
    assert listener.snapshot.call_count == 2


def test_failed_input_identity_does_not_hide_an_output_switch(monkeypatch):
    audio = CoreAudio.__new__(CoreAudio)
    outputs = iter([1, 2, 2, 2])

    def read(_, selector, *args):
        if selector == "dIn ":
            raise AudioPropertyError("input unavailable")
        return next(outputs)

    audio.read = read
    monkeypatch.setattr(macos, "core_audio", lambda: audio)
    monkeypatch.setattr(macos, "volume", lambda _, __, defaults: {"percent": defaults[0] * 10})
    sampler = macos.Sampler.__new__(macos.Sampler)
    sampler.audio_inventory = None
    sampler.output_listener = None
    reading, unstable = sampler._read_volume()
    assert reading["percent"] == 20 and unstable == {"input"} and reading.get("input_muted") is None


def test_replayed_reminders_require_hub_acknowledgment(tmp_path):
    config = SimpleNamespace(server_url="https://hub.example.test")
    scope = sha256(f"{config.server_url}\nwork".encode()).hexdigest()[:20]
    path = tmp_path / f"reminders-{scope}.json"
    updated = "2026-11-25T10:00:00+00:00"
    change = {"action": "create", "local_id": 1, "external_id": None, "title": "Write",
              "done": False, "deleted": False, "updated_at": updated}
    path.write_text(json.dumps({"seen": {}, "items": {}, "acks": {}, "pending": [change]}), encoding="utf-8")
    key = f"vitals-{scope}-1"
    reminders = Mock()
    reminders.snapshot.side_effect = [("work", {}), ("work", {}), ("work", {key: change})]
    reminders.apply.return_value = True
    client = Mock()
    client.post.side_effect = httpx.ConnectError("offline")

    with pytest.raises(httpx.ConnectError):
        sync_once(client, config, tmp_path, reminders)
    ack = {"local_id": 1, "external_id": key, "updated_at": updated}
    assert json.loads(path.read_text(encoding="utf-8"))["acks"] == {"1": ack}
    client.post.side_effect = None
    client.post.return_value.json.return_value = {"changes": [], "has_more": False}
    assert sync_once(client, config, tmp_path, reminders) == 1
    assert client.post.call_args.kwargs["json"] == {"items": [], "acknowledgements": [ack]}
    assert json.loads(path.read_text(encoding="utf-8"))["acks"] == {}


def test_conflicted_ack_reconciles_only_affected_list_mapping(tmp_path):
    config = SimpleNamespace(server_url="https://hub.example.test")
    scope = sha256(f"{config.server_url}\nwork".encode()).hexdigest()[:20]
    path = tmp_path / f"reminders-{scope}.json"
    stamp = "2026-11-25T10:00:00+00:00"
    items = {key: {"title": key, "done": False, "updated_at": stamp} for key in ("first", "other")}
    ack = {"local_id": 1, "external_id": "first", "updated_at": stamp}
    path.write_text(json.dumps({"seen": items, "items": {}, "acks": {"1": ack}, "pending": []}))
    reminders, client = Mock(), Mock()
    reminders.snapshot.return_value = "work", items
    client.post.return_value.json.return_value = {
        "changes": [], "has_more": False, "conflicts": [{**ack, "reason": "mapping_changed"}]}
    sync_once(client, config, tmp_path, reminders)
    state = json.loads(path.read_text())
    assert state["acks"] == {} and state["seen"] == items and "detached" not in state
    client.post.return_value.json.return_value = {"changes": [], "has_more": False}
    sync_once(client, config, tmp_path, reminders)
    assert client.post.call_args.kwargs["json"]["items"] == []
    items["first"] = {**items["first"], "title": "Changed on the losing list"}
    sync_once(client, config, tmp_path, reminders)
    edit, = client.post.call_args.kwargs["json"]["items"]
    assert edit["external_id"] == "first" and edit["title"] == items["first"]["title"]


@pytest.mark.parametrize("later_sync", [False, True])
def test_restored_unmapped_todo_gets_a_fresh_list_marker(tmp_path, later_sync):
    config = SimpleNamespace(server_url="https://hub.example.test")
    scope = sha256(f"{config.server_url}\nwork".encode()).hexdigest()[:20]
    old_key = f"vitals-{scope}-1"
    path = tmp_path / f"reminders-{scope}.json"
    old = {"title": "Original", "done": False, "updated_at": "2026-11-25T10:00:00Z"}
    ack = {"external_id": old_key, "local_id": 1, "updated_at": old["updated_at"]}
    path.write_text(json.dumps({"seen": {old_key: old}, "acks": {"1": ack}, "items": {}, "pending": []}))
    create = {**old, "title": "Restored", "updated_at": "2026-11-20T10:00:00Z", "action": "create",
              "local_id": 1, "external_id": None, "deleted": False}
    reminders, client = Mock(), Mock()
    reminders.snapshot.return_value = "work", {old_key: old}
    conflict = {"has_more": False, "changes": [] if later_sync else [create],
                "conflicts": [{**ack, "reason": "unverified_revision"}]}
    replies = [conflict]
    if later_sync:
        replies.append({"has_more": False, "changes": [create]})
    client.post.return_value.json.side_effect = [*replies, {"has_more": False, "changes": []}]
    if later_sync:
        sync_once(client, config, tmp_path, reminders)
    sync_once(client, config, tmp_path, reminders)
    args = reminders.apply.call_args.args
    assert args[1] != old_key and args[2:] == ({"title": "Restored", "done": False}, None)
    sent = client.post.call_args.kwargs["json"]
    assert not sent["items"] and sent["acknowledgements"][0]["external_id"] == args[1]
