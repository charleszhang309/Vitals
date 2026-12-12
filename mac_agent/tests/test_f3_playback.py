import json
import logging
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import httpx
import pytest

from mac_agent import agent, foreground, playback
from mac_agent.quick_controls import QuickControls, ScriptError


def active(identity="one"):
    raw = dict(player="Apple Music", source="music", status="paused", identity=identity,
               title="private title", artist="private artist", position=5, duration=300)
    return playback.ActiveTrack(playback.normalize_track(raw), raw)


@pytest.fixture
def player(monkeypatch):
    monkeypatch.setattr(playback, "monotonic", Mock(return_value=0))
    monkeypatch.setattr(playback, "Timer", Mock())
    monkeypatch.setattr(playback, "extract_artwork", Mock(return_value=None))
    return playback.Playback()


@pytest.mark.parametrize("error", [SyntaxError("private chunk"), httpx.InvalidURL("private url")])
def test_bad_artwork_preserves_normal_and_retry_samples(player, error, caplog):
    player._read = Mock(side_effect=[active(), playback.ReadFailed("timeout"), active("two"), active("three")])
    playback.extract_artwork.side_effect = [error, error, b"cover"]
    with caplog.at_level(logging.DEBUG, logger=playback.__name__):
        first = player.sample()
        assert first["title"] == "private title" and first["artwork_version"] is None
        player.sample(force=True)
        playback.Timer.call_args.args[1]()
        assert player.current()["track_id"] == active("two").track["track_id"]
        assert player.current()["artwork_version"] is None
        sampler = Mock(playback=player)
        sampler.sample.side_effect = lambda **_: {"media": player.sample()}
        publisher, stopped = Mock(live=True, interval=3), Mock()
        stopped.is_set.side_effect = [False, True]
        agent.hardware_heartbeats(publisher, sampler, Mock(), stopped, Mock())
        media = publisher.hardware.call_args.args[0]["media"]
        assert player.bytes_for(media["artwork_version"]) == b"cover"
    assert caplog.text.count(type(error).__name__) == 2
    assert "private" not in caplog.text


@pytest.mark.parametrize("bundle", ["com.apple.Music", "com.spotify.client"])
def test_quit_without_distributed_event_marks_idle_media_dirty(monkeypatch, player, bundle, caplog):
    workspace, timer, center = Mock(), Mock(), Mock()
    running = Mock(side_effect=lambda name: [object()] if name == bundle else [])
    monkeypatch.setitem(sys.modules, "AppKit", SimpleNamespace(
        NSWorkspace=Mock(sharedWorkspace=lambda: Mock(notificationCenter=lambda: workspace)),
        NSWorkspaceApplicationKey="app", NSWorkspaceDidTerminateApplicationNotification="quit",
        NSRunningApplication=SimpleNamespace(runningApplicationsWithBundleIdentifier_=running)))
    monkeypatch.setitem(sys.modules, "Foundation", SimpleNamespace(
        NSOperationQueue=Mock(), NSTimer=timer, NSDistributedNotificationCenter=Mock(defaultCenter=lambda: center)))
    monkeypatch.setattr(foreground, "player_observer_class", Mock())
    raw = active().raw
    if bundle == "com.spotify.client":
        raw.update(source="spotify", player="Spotify")
    script = Mock(return_value=json.dumps(raw))
    monkeypatch.setattr(playback, "javascript", script)
    deferred = Event()
    publisher = Mock(live=False, interval=25)
    sampler = Mock(playback=player)
    worker = ThreadPoolExecutor(max_workers=1)
    notifications = agent.PlaybackNotifications(worker, publisher, player, deferred)
    with worker, foreground.observe_controls(sampler, notifications.changed, Mock()), caplog.at_level(logging.DEBUG):
        assert player.sample()["status"] == "paused"
        running.side_effect = None
        running.return_value = []
        register = workspace.addObserverForName_object_queue_usingBlock_
        assert register.call_args.args[0] == "quit"
        notify = register.call_args.args[-1]
        schedule = timer.scheduledTimerWithTimeInterval_repeats_block_
        notify(Mock(userInfo=lambda: {"app": Mock(bundleIdentifier=lambda: "com.apple.Safari")}))
        schedule.assert_not_called()
        notify(Mock(userInfo=lambda: {"app": Mock(bundleIdentifier=lambda: bundle)}))
        schedule.call_args.args[-1](None)
        assert deferred.is_set()
        stopped = Mock()
        stopped.is_set.side_effect = [False, True]
        agent.hardware_heartbeats(publisher, sampler, Mock(), stopped, Mock(), media_refresh=notifications)
        notifications.pending.result(timeout=2)
        assert not deferred.is_set() and player.current()["status"] == "paused"
        playback.Timer.call_args.args[1]()
        worker.submit(player.current).result(timeout=2)
        assert player.current() is None
        playback.Timer.assert_called_once()
        script.assert_called_once()
    workspace.removeObserver_.assert_called_once_with(register.return_value)
    assert "reason=confirmed_stopped" in caplog.text and "private" not in caplog.text


@pytest.mark.parametrize("failure_first", [True, False])
def test_alternating_stop_and_failure_share_expiry(player, caplog, failure_first):
    player._read = Mock(return_value=active())
    player.sample()
    outcomes = (playback.ConfirmedStopped(), playback.ReadFailed("timeout"))
    with caplog.at_level(logging.DEBUG, logger=playback.__name__):
        for i in range(19):
            playback.monotonic.return_value = i * 5
            player._read.return_value = outcomes[(i + failure_first) % 2]
            if 1 <= i <= 5:
                playback.Timer.call_args.args[1]()
            else:
                player.sample(force=True)
            assert (player.current() is not None) == (i <= 6)
    assert playback.Timer.call_count == 5
    assert caplog.text.count("reason=expired") == 1 and "private" not in caplog.text


@pytest.mark.parametrize("reason", ["permission_denied", "incomplete_metadata"])
def test_empty_failure_never_schedules_idle_retry(player, reason):
    player._read = Mock(return_value=playback.ReadFailed(reason))
    assert player.sample() is None
    playback.Timer.assert_not_called()


def test_matching_pauses_reconstruct_and_clamp_beyond_failure_deadline(player, monkeypatch):
    raw = active().raw
    paused = dict(raw, title="", artist="", duration=None, position=305)
    monkeypatch.setattr(playback, "javascript", Mock(return_value=json.dumps(paused)))
    player._read = Mock(side_effect=[active(), playback.ReadFailed("timeout")] + [playback.read_playback()] * 4)
    player.sample()
    player.sample(force=True)
    for now in (5, 25, 45, 65):
        playback.monotonic.return_value = now
        media = player.sample(force=True)
        assert media["position_seconds"] == media["duration_seconds"] == 300
        assert media["title"] == raw["title"]
    playback.Timer.assert_called_once()
    playback.monotonic.return_value = 100
    assert player.current() == media


def test_busy_refresh_serves_cache_and_obsolete_timer_cannot_replace_newer_read(player):
    player._read = Mock(side_effect=[active(), playback.ReadFailed("timeout"), active("new")])
    playback.extract_artwork.return_value = b"cover"
    first = player.sample()
    player.sample(force=True)
    retry = playback.Timer.call_args.args[1]
    # The forced reader holds the lock while regular hardware publication consumes the cache.
    results = []
    reader = Thread(target=lambda: results.extend((player.sample(), player.bytes_for(first["artwork_version"]))))
    with player.lock:
        reader.start()
        reader.join(timeout=1)
        assert results == [first, b"cover"]
    latest = player.sample(force=True)
    retry()
    assert player.current() == latest and latest["track_id"] != first["track_id"]
    assert player._read.call_count == 3


@pytest.fixture
def scripts(monkeypatch):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is needed to exercise JXA on this host")
    fixture = """
const [players, args] = JSON.parse(process.argv[1]);
const ObjC = {import() {}};
const $ = {NSRunningApplication: {runningApplicationsWithBundleIdentifier: () => ({count: 1})}};
const console = {log: message => process.stderr.write(message + '\\n')};
function Application(id) {
    const player = players[id === 'com.apple.Music' ? 'music' : 'spotify'];
    return {
        playerState() {
            if (player.state === 'hang') process.exit(42);
            if (player.state === 'error') throw Error('Unavailable');
            return player.state;
        },
        currentTrack: {
            name: () => player.title, artist: () => '',
            id: () => player.identity ?? player.title, persistentID: () => player.identity ?? player.title
        }
    };
}
"""
    players = {name: dict(state="paused", title=name) for name in ("music", "spotify")}

    def run(script, *args, timeout=3):
        result = subprocess.run([node, "-e", fixture + script + "\nprocess.stdout.write(run(args));",
                                 json.dumps([players, args])], capture_output=True, timeout=5)
        if result.returncode == 42:
            playback.monotonic.return_value += timeout + 0.05
            raise subprocess.TimeoutExpired("osascript", timeout, stderr=result.stderr)
        assert result.returncode == 0, result.stderr
        return result.stdout

    monkeypatch.setattr(playback, "javascript", Mock(side_effect=run))

    def start_probe(command, **kwargs):
        process = MagicMock(returncode=0)
        process.communicate.side_effect = lambda timeout: (playback.javascript(*command[4:], timeout=timeout), b"")
        process.__enter__.return_value = process
        return process

    monkeypatch.setattr(playback, "Popen", start_probe)
    monkeypatch.setitem(sys.modules, "AppKit", SimpleNamespace(
        NSRunningApplication=Mock(runningApplicationsWithBundleIdentifier_=lambda _: [object()])))
    return players


@pytest.mark.parametrize("stalled,other", [("spotify", "music"), ("music", "spotify")])
def test_hanging_peer_leaves_paused_player_within_original_budget(player, scripts, stalled, other):
    scripts[stalled]["state"] = "hang"
    assert player.sample()["title"] == other
    first, second = playback.javascript.call_args_list
    assert first.args[1:] == ("probe",) and second.args[1:] == ("probe", other)
    assert first.kwargs["timeout"] + 0.05 + second.kwargs["timeout"] <= 3
    playback.Timer.assert_not_called()


@pytest.mark.parametrize("music,spotify,count", [
    ("stopped", "stopped", 1), ("stopped", "hang", 1), ("hang", "stopped", 2), ("hang", "hang", 2)])
def test_dual_player_idle_and_timeout_are_distinct(player, scripts, music, spotify, count):
    scripts["music"]["state"], scripts["spotify"]["state"] = music, spotify
    expected = playback.ReadFailed("timeout") if "hang" in (music, spotify) else playback.ConfirmedStopped()
    assert player._read() == expected
    assert playback.javascript.call_count == count


@pytest.mark.parametrize("status", ["playing", "paused"])
def test_missing_first_candidate_uses_equal_priority_peer_only(player, scripts, status):
    scripts["music"] = dict(state=status, title="")
    scripts["spotify"]["state"] = status
    assert player.sample()["title"] == "spotify"
    playback.javascript.assert_called_once()
    assert playback.read_playback(allow_unidentified=True).raw["source"] == "music"
    if status == "playing":
        scripts["spotify"]["state"] = "paused"
        assert player._read() == playback.ReadFailed("incomplete_metadata")


@pytest.mark.parametrize("previous,expected", [(None, "spotify"), ("other", "spotify"), ("same", "private title")])
def test_identity_only_pause_needs_reconstructible_cache_before_winning(player, scripts, previous, expected):
    if previous:
        player.hold.apply(active(previous), 0, 1)
    scripts["music"].update(title="", identity="same")
    assert player.sample()["title"] == expected
    playback.javascript.assert_called_once()
    playback.Timer.assert_not_called()


def test_scene_read_still_rejects_ambiguous_pause(player, scripts):
    scripts["spotify"]["state"] = "error"
    assert player.sample()["title"] == "music"
    assert playback.read_playback(allow_unidentified=True) == playback.ReadFailed("script_error")


@pytest.mark.parametrize("music,spotify,winner", [
    (-1728, "paused", "spotify"), ("paused", -1728, "music"), ("paused", "playing", "spotify"),
    ("paused", "paused", "music"), ("playing", "playing", "music"), (-1743, "playing", "spotify")])
def test_quick_control_delivers_once_to_best_readable_player(music, spotify, winner):
    controls = QuickControls.__new__(QuickControls)
    controls.running = lambda bundle: [Mock(processIdentifier=lambda: bundle)]
    controls.player_state = Mock(side_effect=[
        ScriptError({"NSAppleScriptErrorNumber": state}) if isinstance(state, int) else state
        for state in (music, spotify)])
    controls.send_media_event = Mock()
    controls.media("media_play_pause")
    bundle = "com.apple.Music" if winner == "music" else "com.spotify.client"
    controls.send_media_event.assert_called_once_with(bundle, winner, "PlPs")


def test_quick_control_preserves_permission_fallback():
    controls = QuickControls.__new__(QuickControls)
    controls.running = Mock(return_value=[object()])
    controls.player_state = Mock(side_effect=[ScriptError({"NSAppleScriptErrorNumber": n}) for n in (-1743, -1728)])
    controls.send_media_event = Mock()
    with pytest.raises(ScriptError) as exc:
        controls.media("media_next")
    assert exc.value.number == -1743
    controls.send_media_event.assert_not_called()
