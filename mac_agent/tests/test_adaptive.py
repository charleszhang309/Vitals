import json
import sys
from queue import Queue
from threading import Event, Lock
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest

from mac_agent import agent, macos, playback


def test_idle_sample_reads_counters_without_shell_or_detailed_probes(monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("idle heartbeat ran an expensive probe")

    for name in ("default_audio_devices", "audio_tool", "volume", "top_memory_processes", "native",
                 "apple", "active_interfaces", "battery_details"):
        monkeypatch.setattr(macos, name, unexpected)
    sampler = macos.Sampler.__new__(macos.Sampler)
    sampler.cpu_name, sampler.cpu_cores = "test", {}
    sampler.playback = Mock()
    publisher = Mock(live=False, interval=25)
    stopped = Mock()
    stopped.is_set.side_effect = [False, True]
    agent.hardware_heartbeats(publisher, sampler, SimpleNamespace(ident=1), stopped, Mock(), agent.AudioRefresh())
    assert set(publisher.hardware.call_args.args[0]) == {"cpu", "memory"}


def test_audio_notification_defers_identity_reads_until_viewed():
    sampler = Mock()
    publisher = agent.SnapshotPublisher(Mock(), SimpleNamespace(device_id="mac", device_name="Mac"), None, Queue())
    publisher.live = False
    publisher.control = Mock()
    agent.publish_notified_volume(publisher, sampler)
    sampler.invalidate_volume.assert_called_once_with()
    sampler.sample_volume_update.assert_not_called()
    publisher.control.assert_not_called()

    publisher.live = True
    update = {"volume": {"percent": 40}, "volume_checked_at": "2026-12-01T12:00:00Z"}
    sampler.sample_volume_update.return_value = update, frozenset()
    agent.publish_notified_volume(publisher, sampler)
    sampler.sample_volume_update.assert_called_once_with(force=True)
    publisher.control.assert_called_once_with(update)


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
    sampler.sample.assert_called_once_with(include_volume=True)
    sampler.invalidate_volume.assert_called_once_with()
    assert publisher.hardware.call_count == 2


def test_viewer_after_idle_device_change_publishes_fresh_volume_first(monkeypatch):
    monkeypatch.setattr(agent.keyboard_policy, "status", dict)
    monkeypatch.setattr(agent.screenshot, "screen_recording_allowed", lambda: False)
    stopped, hint = Event(), Event()
    old = {"device_id": "speakers", "percent": 35}
    fresh = {"device_id": "headphones", "percent": 70}
    published = []

    def post(request):
        published.append(json.loads(request.content))
        if len(published) == 3:
            stopped.set()
        return httpx.Response(200, json={"commands": []}, headers={
            "X-Vitals-Sample-Detail": "live" if len(published) > 1 else "idle",
        })

    sampler = macos.Sampler.__new__(macos.Sampler)
    sampler.audio_lock = Lock()
    sampler.volume_expires = float("inf")
    sampler.cached_volume, sampler.volume_refresh_scopes = old, frozenset()
    sampler.playback = Mock()
    sampler.playback.sample.return_value = None
    sampler.sample_hardware = sampler.sample_idle = dict
    sampler._read_volume = Mock(return_value=(fresh, frozenset()))
    sampler.volume_checked_at = "2026-12-01T12:00:00Z"
    config = SimpleNamespace(device_id="mac", device_name="Mac")
    with httpx.Client(base_url="http://fixture", transport=httpx.MockTransport(post)) as client:
        publisher = agent.SnapshotPublisher(client, config, None, Queue())
        publisher.control({"volume": old})
        agent.publish_notified_volume(publisher, sampler)
        sampler._read_volume.assert_not_called()
        list(agent.command_events([": viewer"], hint))
        agent.hardware_heartbeats(publisher, sampler, SimpleNamespace(ident=1), stopped, hint)

    assert published[-1]["volume_checked_at"] == sampler.volume_checked_at
    assert [payload["volume"] for payload in published[1:] if "volume" in payload] == [fresh]
    sampler._read_volume.assert_called_once_with()


def test_idle_heartbeat_retries_mic_refresh_after_output_update(monkeypatch):
    monkeypatch.setattr(agent.keyboard_policy, "status", lambda: {})
    monkeypatch.setattr(agent.screenshot, "screen_recording_allowed", lambda: False)
    published = []

    def hub(request):
        published.append(json.loads(request.content)["volume"])
        return httpx.Response(200, json={"commands": []}, headers={"X-Vitals-Sample-Detail": "idle"})

    config = SimpleNamespace(device_id="mac", device_name="Mac")
    listener = SimpleNamespace(ident=1)
    sampler = Mock()
    sampler.sample_idle.side_effect = dict
    audio_refresh = agent.AudioRefresh()
    mic_a = {"input_device_id": "mic-a", "input_percent": 40, "input_muted": True}
    mic_b = {"input_device_id": "mic-b", "input_percent": 55, "input_muted": False}

    with httpx.Client(base_url="http://hub", transport=httpx.MockTransport(hub)) as client:
        publisher = agent.SnapshotPublisher(client, config, None, Queue())
        publisher.control({"volume": {"percent": 35, **mic_a}})
        assert not publisher.live
        audio_refresh.request()
        request = audio_refresh.pending()

        def sample_during_output_change(*, force):
            assert force
            sampled = {"percent": 35, **mic_b}
            publisher.control({"volume": {"percent": 45}})
            return {"volume": sampled}, frozenset()

        sampler.sample_volume_update.side_effect = sample_during_output_change
        stopped = Mock()
        stopped.is_set.side_effect = [False, True]
        agent.hardware_heartbeats(publisher, sampler, listener, stopped, Mock(), audio_refresh)
        assert published[1:] == [{"percent": 45, **mic_a}] * 2
        assert audio_refresh.pending() is request

        sampler.sample_volume_update.side_effect = None
        sampler.sample_volume_update.return_value = {"volume": {"percent": 45, **mic_b}}, frozenset()
        stopped.is_set.side_effect = [False, False, True]
        agent.hardware_heartbeats(publisher, sampler, listener, stopped, Mock(), audio_refresh)
        assert published[3:] == [{"percent": 45, **mic_b}] * 2
        assert audio_refresh.pending() is None
        assert sampler.sample_volume_update.call_count == 2
        sampler.sample.assert_not_called()


@pytest.mark.parametrize(("scope", "unstable_attempts", "recovers"), [
    ("output", 1, True), ("input", 2, True), ("input", 3, False),
], ids=["output-switch", "input-switch", "input-exhausted"])
def test_idle_heartbeat_retries_unstable_audio(monkeypatch, caplog, scope, unstable_attempts, recovers):
    monkeypatch.setattr(agent.keyboard_policy, "status", lambda: {})
    monkeypatch.setattr(agent.screenshot, "screen_recording_allowed", lambda: False)
    published = []
    baseline = {"device_id": "speakers-a", "percent": 45, "muted": False,
                "input_device_id": "mic-a", "input_percent": 40, "input_muted": True}
    if scope == "output":
        switched = (3, 2)
        replacement = {"device_id": "speakers-b", "percent": 0, "muted": True}
    else:
        switched = (1, 3)
        replacement = {"input_device_id": "mic-b", "input_percent": 0, "input_muted": False}
    updated = baseline | replacement
    cleared = baseline | dict.fromkeys(replacement)
    original = (1, 2)
    identities = [original, switched, switched, original] * unstable_attempts
    readings = [baseline, updated] * unstable_attempts
    if recovers:
        identities.extend([switched, switched])
        readings.append(updated)
    defaults = Mock(side_effect=identities)
    samples = iter(readings)
    read_volume = Mock(side_effect=lambda *_: next(samples).copy())
    monkeypatch.setattr(macos, "default_audio_devices", defaults)
    monkeypatch.setattr(macos, "volume", read_volume)
    monkeypatch.setattr(macos, "native", lambda *_: "")

    def hub(request):
        published.append(json.loads(request.content)["volume"])
        return httpx.Response(200, json={"commands": []}, headers={"X-Vitals-Sample-Detail": "idle"})

    config = SimpleNamespace(device_id="mac", device_name="Mac")
    listener = SimpleNamespace(ident=1)
    sampler = macos.Sampler()
    monkeypatch.setattr(sampler, "sample_idle", dict)
    audio_refresh = agent.AudioRefresh()
    audio_refresh.request()
    expected = [cleared] * unstable_attempts + ([updated, updated] if recovers else [cleared])
    stopped = Mock()
    stopped.is_set.side_effect = [False] * len(expected) + [True]

    with httpx.Client(base_url="http://hub", transport=httpx.MockTransport(hub)) as client:
        publisher = agent.SnapshotPublisher(client, config, None, Queue())
        publisher.live = False
        agent.hardware_heartbeats(publisher, sampler, listener, stopped, Mock(), audio_refresh)

    assert defaults.call_count == len(identities)
    assert read_volume.call_count == len(readings)
    assert published == expected
    assert audio_refresh.pending() is None
    warnings = [message for message in caplog.messages if "Scene audio refresh" in message]
    assert len(warnings) == (0 if recovers else 1)


@pytest.mark.parametrize("before,after,needs_retry", [
    ((1, 2), (None, 2), True),
    ((None, None), (None, None), False),
], ids=["unverified-output", "stable-unknown-without-tool"])
def test_idle_heartbeat_publishes_controls_when_device_identity_is_unknown(monkeypatch, before, after, needs_retry):
    monkeypatch.setattr(macos, "native", lambda *_: "")
    monkeypatch.setattr(macos, "audio_tool", lambda: None)
    monkeypatch.setattr(macos, "default_audio_devices", Mock(side_effect=[before, after, (1, 2), (1, 2)]))
    monkeypatch.setattr(macos, "input_level", lambda device=None: 40)
    monkeypatch.setattr(macos, "core_audio", Mock(return_value=Mock(input_mute=Mock(return_value=False))))
    sampler = macos.Sampler()
    sampler.output_listener = Mock(device=1, snapshot=Mock(return_value={"percent": 70, "muted": False}))
    monkeypatch.setattr(sampler, "sample_idle", dict)
    publisher = Mock(live=False, interval=25, hardware=Mock(return_value=True))
    listener = SimpleNamespace(ident=1)
    stopped, hint = Mock(), Mock()
    audio_refresh = agent.AudioRefresh()
    audio_refresh.request()
    request = audio_refresh.pending()

    stopped.is_set.side_effect = [False, True]
    agent.hardware_heartbeats(publisher, sampler, listener, stopped, hint, audio_refresh)

    volume = publisher.hardware.call_args.args[0]["volume"]
    assert (volume["percent"], volume["muted"]) == (70, False)
    assert (volume["input_percent"], volume["input_muted"]) == (40, False)
    assert audio_refresh.pending() is (request if needs_retry else None)

    if needs_retry:
        stopped.is_set.side_effect = [False, True]
        agent.hardware_heartbeats(publisher, sampler, listener, stopped, hint, audio_refresh)
        assert audio_refresh.pending() is None


def test_idle_heartbeat_completes_refresh_with_two_missing_defaults(monkeypatch, caplog):
    monkeypatch.setattr(agent.keyboard_policy, "status", lambda: {})
    monkeypatch.setattr(agent.screenshot, "screen_recording_allowed", lambda: False)
    monkeypatch.setattr(macos, "native", lambda *_: "")
    monkeypatch.setattr(macos, "apple", lambda *_: "")
    monkeypatch.setattr(macos, "read_input_mute", lambda: None)
    monkeypatch.setattr(macos, "audio_tool", lambda: None)
    monkeypatch.setattr(macos, "default_audio_devices", lambda: (0, 0))
    published = []

    def hub(request):
        published.append(json.loads(request.content)["volume"])
        return httpx.Response(200, json={"commands": []}, headers={"X-Vitals-Sample-Detail": "idle"})

    sampler = macos.Sampler()
    monkeypatch.setattr(sampler, "sample_idle", dict)
    audio_refresh = agent.AudioRefresh()
    config = SimpleNamespace(device_id="mac", device_name="Mac")
    previous = {"device_id": "speakers", "percent": 45, "muted": False,
                "input_device_id": "mic", "input_percent": 40, "input_muted": True}
    stopped = Mock()
    stopped.is_set.side_effect = [False, True]

    with httpx.Client(base_url="http://hub", transport=httpx.MockTransport(hub)) as client:
        publisher = agent.SnapshotPublisher(client, config, None, Queue())
        publisher.control({"volume": previous})
        assert not publisher.live
        audio_refresh.request()
        agent.hardware_heartbeats(publisher, sampler, SimpleNamespace(ident=1), stopped, Mock(), audio_refresh)

    assert audio_refresh.pending() is None
    assert published == [previous, dict.fromkeys(previous)]
    assert not any("Scene audio refresh" in message for message in caplog.messages)


@pytest.mark.parametrize("settles", [True, False], ids=["settles", "switches-again"])
def test_volume_sample_retries_once_on_mic_switch(monkeypatch, settles):
    sampler = macos.Sampler.__new__(macos.Sampler)
    sampler.audio_lock = Lock()
    sampler.audio_inventory = Mock()
    sampler.output_listener = None
    sampler.volume_expires = 0
    defaults = Mock(side_effect=[(1, 2), (1, 3), (1, 3), (1, 3 if settles else 4)])
    monkeypatch.setattr(macos, "default_audio_devices", defaults)
    mic_a = {"input_device_id": "mic-a", "input_percent": 40, "input_muted": True}
    mic_b = {"input_device_id": "mic-b", "input_percent": 55, "input_muted": False}
    read_volume = Mock(side_effect=[{"percent": 45, **mic_a}, {"percent": 45, **mic_b}])
    monkeypatch.setattr(macos, "volume", read_volume)

    expected_input = mic_b if settles else dict.fromkeys(mic_b)
    update, unstable_scopes = sampler.sample_volume_update()
    assert update["volume"] == {"percent": 45, **expected_input}
    assert unstable_scopes == (set() if settles else {"input"})
    assert read_volume.call_count == 2
    assert defaults.call_count == 4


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
