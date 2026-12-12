import ctypes as C
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import shutil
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


def test_only_consecutive_stops_clear_playing_and_paused():
    hold = playback.MediaHold()
    stop = playback.ConfirmedStopped()
    hold.apply(track(), 1, 1)
    assert hold.apply(stop, 2, 1)
    assert hold.apply(playback.ReadFailed("script_error"), 3, 1)
    assert hold.apply(stop, 4, 1)
    assert hold.apply(stop, 5, 1) is None
    hold.apply(track("paused"), 6, 1)
    assert hold.apply(playback.ReadFailed("timeout"), 7, 1)["position_seconds"] == 5
    assert hold.apply(stop, 8, 1)["status"] == "paused"
    assert hold.apply(track("paused"), 9, 1)["status"] == "paused"
    assert hold.apply(stop, 10, 1)["status"] == "paused"
    assert hold.apply(stop, 11, 1) is None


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


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is needed to exercise JXA on this host")
@pytest.mark.parametrize("source,missing", [("music", "artist"), ("spotify", "title")])
def test_jxa_reads_paused_player_when_the_other_player_fails(monkeypatch, source, missing):
    fixture = """
const [source, missing] = process.argv.slice(1);
const ObjC = {import() {}};
const $ = {NSRunningApplication: {runningApplicationsWithBundleIdentifier: () => ({count: 1})}};
function unavailable() { throw Error("Read failed"); }
function Application(id) {
    const player = id === "com.apple.Music" ? "music" : "spotify";
    if (player !== source) return {playerState: unavailable};
    return {
        playerState: () => "paused",
        currentTrack: {
            name: missing === "title" ? unavailable : () => "Track",
            artist: missing === "artist" ? unavailable : () => "Artist",
            persistentID: () => "track-id",
            id: () => "track-id"
        }
    };
}
"""

    def javascript(script):
        result = subprocess.run([shutil.which("node"), "-e", fixture + script + "\nconsole.log(run([]));",
                                 source, missing], capture_output=True, text=True, timeout=5, check=True)
        return result.stdout

    monkeypatch.setattr(playback, "javascript", javascript)
    observed = playback.read_playback()
    assert isinstance(observed, playback.ActiveTrack)
    assert observed.raw["source"] == source
    assert observed.raw["identity"] == "track-id"
    assert observed.track["status"] == "paused"
    assert observed.track["title"] == ("" if missing == "title" else "Track")
    assert observed.track["artist"] == ("" if missing == "artist" else "Artist")


@pytest.mark.parametrize("title,position,expected_position", [("", None, 7), ("Track", 6, 6)])
def test_incomplete_same_track_pause_preserves_metadata_and_freezes_position(monkeypatch, title, position,
                                                                        expected_position):
    raw = dict(source="music", player="Apple Music", status="playing", identity="track-id", title="Track",
               artist="Artist", album="Album", position=5, duration=300)
    hold = playback.MediaHold()
    first = playback.normalize_track(raw)
    first["artwork_version"] = "cover"
    hold.apply(playback.ActiveTrack(first, raw), 0, 1)
    paused = dict(raw, status="paused", title=title, artist="", album="", position=position, duration=None)
    monkeypatch.setattr(playback, "javascript", Mock(return_value=json.dumps(paused)))

    media = hold.apply(playback.read_playback(), 2, 1)
    assert media == {**first, "status": "paused", "position_seconds": expected_position,
                     "updated_at": media["updated_at"]}
    assert hold.current(20) == media


@pytest.mark.parametrize("source,player,identity", [
    ("music", "Apple Music", "another-track"),
    ("music", "Apple Music", ""),
    ("spotify", "Spotify", "track-id"),
])
def test_incomplete_pause_does_not_reuse_unverified_track(monkeypatch, source, player, identity):
    raw = dict(source="music", player="Apple Music", status="playing", identity="track-id", title="Track",
               artist="Artist", position=5, duration=300)
    hold = playback.MediaHold()
    hold.apply(playback.ActiveTrack(playback.normalize_track(raw), raw), 0, 1)
    paused = dict(raw, source=source, player=player, status="paused", identity=identity, title="", artist="")
    monkeypatch.setattr(playback, "javascript", Mock(return_value=json.dumps(paused)))

    assert hold.apply(playback.read_playback(), 2, 1) is None


@pytest.fixture
def retry_timers(monkeypatch):
    timers = Mock(side_effect=lambda delay, callback: Mock())
    monkeypatch.setattr(playback, "Timer", timers, raising=False)
    return timers


@pytest.mark.parametrize("quit_app", [False, True])
def test_paused_track_clears_after_stop_confirmation(monkeypatch, retry_timers, quit_app):
    clock = Mock(return_value=0)
    monkeypatch.setattr(playback, "monotonic", clock)
    is_running = Mock(return_value=[object()])
    monkeypatch.setitem(sys.modules, "AppKit", SimpleNamespace(NSRunningApplication=SimpleNamespace(
        runningApplicationsWithBundleIdentifier_=is_running)))
    read = Mock(side_effect=[track("paused"), playback.ConfirmedStopped(), playback.ConfirmedStopped()])
    monkeypatch.setattr(playback, "read_playback", read)
    player = playback.Playback()
    player.observing = True

    assert player.sample()["status"] == "paused"
    retry_timers.assert_not_called()
    if quit_app:
        is_running.return_value = []
    clock.return_value = 1
    assert player.sample(force=True)["status"] == "paused"
    delay, confirm = retry_timers.call_args.args
    assert 0 < delay <= 15
    clock.return_value += delay
    confirm()
    assert player.current() is None
    assert read.call_count == (1 if quit_app else 3)
    retry_timers.assert_called_once()


def test_failed_paused_read_retries_while_idle_and_stops_after_recovery(monkeypatch, retry_timers):
    clock = Mock(return_value=0)
    monkeypatch.setattr(playback, "monotonic", clock)
    player = playback.Playback()
    player.observing = True
    player._read = Mock(side_effect=[track("paused"), playback.ReadFailed("timeout"), track("paused")])

    assert player.sample()["status"] == "paused"
    retry_timers.assert_not_called()
    clock.return_value = 1
    assert player.sample(force=True)["position_seconds"] == 5
    delay, retry = retry_timers.call_args.args
    assert 0 < delay < 30
    clock.return_value += delay
    retry()
    clock.return_value = 32
    assert player.current()["status"] == "paused"
    assert player.sample()["position_seconds"] == 5
    assert player._read.call_count == 3
    retry_timers.assert_called_once()


def test_repeated_failures_stop_scheduling_retries_at_hold_expiry(monkeypatch, retry_timers):
    clock = Mock(return_value=0)
    monkeypatch.setattr(playback, "monotonic", clock)
    player = playback.Playback()
    player.observing = True
    player._read = Mock(return_value=track("paused"))
    player.sample()
    player._read.return_value = playback.ReadFailed("timeout")
    player.sample(force=True)

    for attempt in range(1, 6):
        assert retry_timers.call_count == attempt
        delay, retry = retry_timers.call_args.args
        clock.return_value += delay
        retry()
    assert retry_timers.call_count == 5
    clock.return_value = 31
    assert player.sample() is None
    assert player._read.call_count == 7


def test_playback_cadence_and_registration_fallback(monkeypatch, retry_timers):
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
    assert player.sample()["status"] == "paused"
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
    publisher = Mock(live=True)
    with ThreadPoolExecutor(max_workers=1) as worker:
        requested = agent.PlaybackNotifications(worker, publisher, sampler.playback, Event())
        with foreground.observe_controls(sampler, requested.changed, Mock()):
            assert [c.args[2] for c in center.addObserver_selector_name_object_.call_args_list] == [
                "com.apple.Music.playerInfo", "com.spotify.client.PlaybackStateChanged"]
            observer.changed()
            observer.changed()
            timer.invalidate.assert_called_once()
            delay, repeats, deliver = schedule.call_args.args
            assert (delay, repeats) == (0.15, False)
            assert requested.pending is None
            deliver(None)
    sampler.playback.sample.assert_called_once_with(force=True)
    publisher.control.assert_called_once_with({"media": sampler.playback.sample.return_value}, passive=True)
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
