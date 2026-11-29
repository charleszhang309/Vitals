import sys
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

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
