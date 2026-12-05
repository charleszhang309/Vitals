import ctypes as C
from collections import deque
import json
import logging
import subprocess
import sys
from threading import Event, Lock
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mac_agent import agent, foreground, macos, native, playback
from mac_agent.core_audio import AudioPropertyError, OutputListener, fourcc


def track(status="playing", title="private title"):
    return playback.ActiveTrack(
        {"title": title, "status": status, "track_id": None, "position_seconds": 5, "duration_seconds": 300}, {})


def test_failed_reads_hold_advance_expire_and_recover(caplog):
    hold = playback.MediaHold()
    hold.apply(track(), 0, 1)
    with caplog.at_level(logging.DEBUG, logger=playback.__name__):
        for t in (3, 6, 12, 33):
            media = hold.apply(playback.ReadFailed("timeout"), t, 3001)
            assert media["position_seconds"] == 5 + t
        assert hold.current(33.1) is None
        assert hold.apply(track(title="next"), 34, 4)["title"] == "next"
        assert hold.apply(playback.ReadFailed("script_error"), 35, 6)["title"] == "next"
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.INFO] == [
        "Playback read failed reason=timeout duration_ms=3001", "Playback read failed reason=script_error duration_ms=6"]
    assert "private title" not in caplog.text


def test_only_consecutive_stops_clear_playing_and_paused_clears_immediately():
    hold = playback.MediaHold()
    stop = playback.ConfirmedStopped()
    hold.apply(track(), 1, 1)
    assert hold.apply(stop, 2, 1)
    assert hold.apply(playback.ReadFailed("script_error"), 3, 1)
    assert hold.apply(stop, 4, 1)
    assert hold.apply(stop, 5, 1) is None
    hold.apply(track("paused"), 6, 1)
    assert hold.apply(playback.ReadFailed("timeout"), 7, 1)["position_seconds"] == 5
    assert hold.apply(stop, 8, 1) is None


@pytest.mark.parametrize("response,reason", [
    (subprocess.TimeoutExpired("osascript", 3), "timeout"),
    (native.NativeCommandError("osascript", 1, "error -1743"), "permission_denied"),
    ('{"failure":"permission_denied"}', "permission_denied"),
    (native.NativeCommandError("osascript", 1, "execution error"), "script_error"),
    ("invalid json", "script_error"),
    (json.dumps(dict(status="playing", player="Music", source="music", title="", artist="")), "incomplete_metadata"),
    ('{"failure":"incomplete_metadata"}', "incomplete_metadata"),
])
def test_read_failure_classification(monkeypatch, response, reason):
    script = Mock(side_effect=response) if isinstance(response, Exception) else Mock(return_value=response)
    monkeypatch.setattr(playback, "javascript", script)
    assert playback.read_playback() == playback.ReadFailed(reason)


@pytest.mark.parametrize("response", ["null", '{"status":"stopped"}'])
def test_successful_stopped_read(monkeypatch, response):
    monkeypatch.setattr(playback, "javascript", Mock(return_value=response))
    assert playback.read_playback() == playback.ConfirmedStopped()


def test_playback_cadence_and_registration_fallback(monkeypatch):
    player = playback.Playback()
    clock = Mock(return_value=0)
    monkeypatch.setattr(playback, "monotonic", clock)
    player._read = Mock(side_effect=[track(), track("paused"), playback.ConfirmedStopped(), track(), track()])
    player.observing = True
    assert player.sample()["status"] == "playing"
    clock.return_value = 14
    assert player.sample()["position_seconds"] == 19
    clock.return_value = 15
    assert player.sample()["status"] == "paused"
    clock.return_value = 74
    assert player.sample()["status"] == "paused"
    clock.return_value = 75
    assert player.sample() is None
    player.observing = False
    player.sample()
    player.sample()
    assert player._read.call_count == 5


def test_output_rebinds_stereo_properties_and_releases_callbacks():
    audio = Mock()
    current = 21
    active = set()

    def read(device, selector, scope, kind, element=0):
        if selector == "dOut":
            return current
        if element == 0 and device == 21:
            raise AudioPropertyError("no master element")
        return 0.4 if isinstance(kind, C.c_float) else 1

    def listener(add):
        def change(device, ptr, proc, context):
            address = ptr._obj
            key = device, address.selector, address.element
            (active.add if add else active.remove)(key)
            return 0
        return change

    audio.read.side_effect = read
    audio.add_listener.side_effect = listener(True)
    audio.remove_listener.side_effect = listener(False)
    changed = Mock()
    watcher = OutputListener(audio, changed)
    assert watcher.snapshot() == {"percent": 40, "muted": True}
    default = {(1, fourcc("dOut"), 0)}
    assert active == default | {(21, fourcc(s), el) for s in ("volm", "mute") for el in (1, 2)}
    current = 22
    assert watcher.callback(1, 1, None, None) == 0
    changed.assert_called_once()
    watcher.snapshot()
    assert active == default | {(22, fourcc(s), 0) for s in ("volm", "mute")}
    watcher.close()
    assert not active


def test_audio_cache_and_registration_failure(monkeypatch):
    sampler = macos.Sampler.__new__(macos.Sampler)
    sampler.audio_lock = Lock()
    sampler.audio_inventory = Mock()
    sampler.output_listener = Mock(device=1)
    sampler.volume_expires = 0
    clock = Mock(return_value=100)
    monkeypatch.setattr(macos, "monotonic", clock)
    input_level = Mock(return_value=40)
    monkeypatch.setattr(macos, "input_level", input_level)
    monkeypatch.setattr(macos, "default_audio_devices", Mock(side_effect=[(1, 2)] * 2 + [(None, None)] * 2))
    monkeypatch.setattr(macos, "core_audio", Mock(return_value=Mock(input_mute=Mock(return_value=False))))
    monkeypatch.setattr(macos, "read_input_mute", lambda: False)
    monkeypatch.setattr(macos, "audio_tool", lambda: None)
    sampler.audio_inventory.devices.return_value = ((None, []), (None, []))
    sampler.output_listener.snapshot.side_effect = [{"percent": 70, "muted": False}, AudioPropertyError()]
    script = Mock(return_value="output volume:35, output muted:true")
    monkeypatch.setattr(macos, "apple", script)
    update, _ = sampler.sample_volume_update()
    assert update["volume"]["percent"] == 70
    assert update["volume_checked_at"]
    clock.return_value += 27
    cached, _ = sampler.sample_volume_update()
    assert cached["volume"]["input_percent"] == 40
    assert cached["volume_checked_at"] == update["volume_checked_at"]
    input_level.assert_called_once_with(2)
    script.assert_not_called()
    clock.return_value += 3
    assert sampler.sample_volume()["percent"] == 35
    script.assert_called_once_with("get volume settings")


def test_distributed_notifications_debounce_one_read_and_heartbeat(monkeypatch):
    observer, center, timer = Mock(), Mock(), Mock()
    schedule = Mock(side_effect=lambda *args: timer)
    monkeypatch.setitem(sys.modules, "Foundation", SimpleNamespace(
        NSOperationQueue=Mock(), NSTimer=SimpleNamespace(scheduledTimerWithTimeInterval_repeats_block_=schedule),
        NSDistributedNotificationCenter=SimpleNamespace(defaultCenter=lambda: center)))
    monkeypatch.setattr(foreground, "player_observer_class", lambda: Mock(alloc=lambda: Mock(init=lambda: observer)))
    sampler = Mock()
    requested, stopped = Event(), Event()
    publisher = Mock()
    publisher.control.side_effect = lambda _: stopped.set()
    with foreground.observe_controls(sampler, requested.set, Mock()):
        assert [c.args[2] for c in center.addObserver_selector_name_object_.call_args_list] == [
            "com.apple.Music.playerInfo", "com.spotify.client.PlaybackStateChanged"]
        observer.changed()
        observer.changed()
        timer.invalidate.assert_called_once()
        delay, repeats, deliver = schedule.call_args.args
        assert (delay, repeats) == (0.15, False)
        assert not requested.is_set()
        deliver(None)
        agent.refresh_media(publisher, sampler.playback, requested, stopped)
    sampler.playback.sample.assert_called_once_with(force=True)
    publisher.control.assert_called_once_with({"media": sampler.playback.sample.return_value})
    center.removeObserver_.assert_called_once_with(observer)
    sampler.stop_audio.assert_called_once()


def test_partial_notification_registration_restores_polling(monkeypatch):
    center, sampler, cls = Mock(), Mock(), Mock()
    center.addObserver_selector_name_object_.side_effect = [None, RuntimeError()]
    monkeypatch.setitem(sys.modules, "Foundation", SimpleNamespace(
        NSOperationQueue=Mock(), NSTimer=Mock(), NSDistributedNotificationCenter=Mock(defaultCenter=lambda: center)))
    monkeypatch.setattr(foreground, "player_observer_class", lambda: cls)
    sampler.playback.observing = False
    with foreground.observe_controls(sampler, Mock(), Mock()):
        assert not sampler.playback.observing
        center.removeObserver_.assert_called_once()


def test_osascript_debug_metric_counts_only_script_launches_in_last_minute(monkeypatch, caplog):
    clock = Mock(return_value=0)
    monkeypatch.setattr(native, "monotonic", clock)
    monkeypatch.setattr(native, "_calls", deque())
    monkeypatch.setattr(native.subprocess, "run", Mock(return_value=SimpleNamespace(returncode=0, stdout="ok")))
    with caplog.at_level(logging.INFO, logger=native.__name__):
        native.apple("example")
        assert native.osascript_per_minute() == 0
    with caplog.at_level(logging.DEBUG, logger=native.__name__):
        native.apple("example")
        native.native("/usr/bin/example")
        clock.return_value = 20
        native.javascript("example")
        assert native.osascript_per_minute() == 2
        clock.return_value = 60
        assert native.osascript_per_minute() == 1
