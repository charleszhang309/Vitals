import sys
from queue import Queue
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest

from mac_agent import agent, macos, playback


def test_idle_sample_reads_counters_without_shell_or_detailed_probes(monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("idle heartbeat ran an expensive probe")

    for name in ("volume", "top_memory_processes", "native", "active_interfaces", "battery_details"):
        monkeypatch.setattr(macos, name, unexpected)
    sampler = macos.Sampler.__new__(macos.Sampler)
    sampler.cpu_name, sampler.cpu_cores = "test", {}
    assert set(sampler.sample_idle()) == {"cpu", "memory"}


def test_view_hint_restores_full_snapshot_before_waiting_for_next_heartbeat():
    publisher, sampler, listener = Mock(), Mock(), Mock()
    stop, hint = Event(), Event()
    publisher.live, publisher.interval = False, 25
    def heartbeat(snapshot, revision, artwork):
        if snapshot is sampler.sample_idle.return_value:
            publisher.live, publisher.interval = True, 3
        else:
            stop.set()
    publisher.hardware.side_effect = heartbeat
    agent.hardware_heartbeats(publisher, sampler, listener, stop, hint)
    sampler.sample_idle.assert_called_once_with()
    sampler.sample.assert_called_once_with()
    assert publisher.hardware.call_count == 2


@pytest.mark.parametrize(("frame", "wake_after"), [(": keepalive", 25), (": viewer", 20), (None, 20)],
                         ids=["keepalive", "viewer", "disconnect"])
def test_idle_heartbeat_wakes_at_deadline_or_on_stream_hint(monkeypatch, frame, wake_after):
    publisher, sampler, listener = Mock(), Mock(), Mock()
    publisher.live, publisher.interval = False, 25
    stopped, stream_stopped, hint = Event(), Event(), Event()
    clock = Mock(return_value=0)
    monkeypatch.setattr(agent, "monotonic", clock)
    sample_times = []

    def sample(*_):
        sample_times.append(clock.return_value)
        if len(sample_times) == 2:
            stopped.set()

    def server(_):
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=": connected\n\n")

    config = SimpleNamespace(device_id="mac", client=lambda **kwargs: httpx.Client(
        base_url="https://fixture.test", transport=httpx.MockTransport(server), **kwargs))
    monkeypatch.setattr(stream_stopped, "wait", lambda _: stream_stopped.set())

    def wait(timeout):
        if stopped.is_set():
            return
        clock.return_value = 20
        if frame is None:
            agent.listen_commands(config, stream_stopped, Queue(), hint)
        else:
            assert list(agent.command_events([frame, ""], hint)) == []
        if not hint.is_set():
            clock.return_value = timeout

    publisher.hardware.side_effect = sample
    monkeypatch.setattr(hint, "wait", wait)
    agent.hardware_heartbeats(publisher, sampler, listener, stopped, hint)
    assert sample_times == [0, wake_after]


def test_audio_list_ttl_and_default_change_and_no_player_shortcut(monkeypatch):
    inventory = macos.AudioInventory()
    native = Mock()
    native.default_devices.return_value = (1, 2)
    with patch.object(macos, "core_audio", return_value=native), patch.object(macos, "audio_device_snapshot") as probe, \
            patch.object(macos, "monotonic", return_value=100) as clock:
        inventory.devices("tool")
        inventory.devices("tool")
        assert probe.call_count == 2
        native.default_devices.return_value = (4, 2)
        inventory.devices("tool")
        assert probe.call_count == 4
        clock.return_value += 30
        inventory.devices("tool")
        assert probe.call_count == 6

    applications = Mock()
    applications.runningApplicationsWithBundleIdentifier_.return_value = []
    monkeypatch.setitem(sys.modules, "AppKit", SimpleNamespace(NSRunningApplication=applications))
    with patch.object(playback, "read_playback", side_effect=AssertionError):
        assert playback.Playback().sample() is None
