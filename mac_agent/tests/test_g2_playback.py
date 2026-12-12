from concurrent.futures import ThreadPoolExecutor
import json
import shutil
import subprocess
import sys
from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from mac_agent import agent, macos, playback
from mac_agent.quick_controls import QuickControls, ScriptError


def run_script(script, *args, music="paused", spotify="paused", music_id=None, stall_spotify=False):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is needed to exercise JXA on this host")
    fixture = """
const [args, music, spotify, musicId, stallSpotify] = JSON.parse(process.argv[1]);
const ObjC = {import() {}};
const $ = {NSRunningApplication: {runningApplicationsWithBundleIdentifier: () => ({count: 1})}};
const console = {log: message => process.stderr.write(message + '\\n')};
function Application(id) {
    const apple = id === "com.apple.Music";
    return {
        running: () => true,
        playerState: () => apple ? music : spotify,
        playpause: () => process.stdout.write(id),
        get currentTrack() {
            if (!apple && stallSpotify) process.exit(42);
            if (apple && musicId) return {name: () => "", artist: () => "", persistentID: () => musicId};
            return {name: () => "title", artist: () => "artist"};
        }
    };
}
"""
    return subprocess.run([node, "-e", fixture + script + "\nprocess.stdout.write(run(args) ?? '');",
                           json.dumps([args, music, spotify, music_id, stall_spotify])],
                          capture_output=True, check=True, timeout=5)


def stalled_spotify_probe(command, **kwargs):
    process = MagicMock(returncode=0)
    process.__enter__.return_value = process
    try:
        result = run_script(*command[4:], music_id="one", stall_spotify=True)
        process.communicate.return_value = result.stdout, result.stderr
    except subprocess.CalledProcessError as exc:
        assert exc.returncode == 42
        process.communicate.side_effect = subprocess.TimeoutExpired("osascript", 3, stderr=exc.stderr)
    return process


def test_matching_music_pause_survives_stalled_spotify_metadata(monkeypatch):
    clock = Mock(return_value=0)
    monkeypatch.setattr(playback, "monotonic", clock)
    monkeypatch.setattr(playback, "Timer", Mock())
    monkeypatch.setitem(sys.modules, "AppKit", SimpleNamespace(
        NSRunningApplication=Mock(runningApplicationsWithBundleIdentifier_=lambda _: [object()])))
    player = playback.Playback()
    raw = dict(player="Apple Music", source="music", status="paused", identity="one", title="cached")
    player.hold.apply(playback.ActiveTrack(playback.normalize_track(raw), raw), 0, 1)
    monkeypatch.setattr(playback, "Popen", stalled_spotify_probe)
    monkeypatch.setattr(playback, "javascript", Mock(side_effect=AssertionError("unexpected peer read")))
    for now in (0, 15, 36):
        clock.return_value = now
        player.sample(force=True)
    media = player.current()
    assert media and media["title"] == "cached" and media["status"] == "paused"
    assert player.hold.uncertain_since is None
    playback.Timer.assert_not_called()


@pytest.mark.parametrize("elapsed", [2.25, 3.0])
def test_unmatched_music_pause_only_spends_remaining_budget_on_spotify(monkeypatch, elapsed):
    previous = playback.normalize_track(dict(
        player="Apple Music", source="music", status="paused", identity="old", title="cached"))
    monkeypatch.setattr(playback, "monotonic", Mock(side_effect=[0, elapsed]))

    monkeypatch.setattr(playback, "Popen", stalled_spotify_probe)
    peer = Mock(side_effect=lambda script, *args, timeout: run_script(script, *args).stdout)
    monkeypatch.setattr(playback, "javascript", peer)
    result = playback.read_playback(dual_player=True, current=lambda: previous)
    if elapsed < 3:
        peer.assert_called_once_with(playback.MEDIA_SCRIPT, "probe", "spotify", timeout=3 - elapsed)
        assert result.raw["source"] == "spotify"
    else:
        peer.assert_not_called()
        assert result == playback.ReadFailed("timeout")


@pytest.mark.parametrize("fallback,music,spotify,expected", [
    (False, "paused", "paused", "com.spotify.client"),
    (False, "playing", "playing", "com.spotify.client"),
    (False, "playing", "paused", "com.apple.Music"),
    (False, "paused", "stopped", "com.apple.Music"),
    (True, "paused", "paused", "com.spotify.client"),
    (True, "playing", "paused", "com.apple.Music"),
    (True, "playing", "playing", "com.spotify.client"),
])
def test_commands_use_displayed_player_and_recheck_priority(
        tmp_path, monkeypatch, fallback, music, spotify, expected):
    quick = QuickControls.__new__(QuickControls)
    quick.running = lambda bundle: [Mock(processIdentifier=lambda: bundle)]
    denied = ScriptError({"NSAppleScriptErrorNumber": -1743})
    states = [music, spotify]
    if fallback:
        states[1 if spotify == "playing" else 0] = denied
    quick.player_state = Mock(side_effect=states)
    quick.send_media_event = Mock()
    dispatched = []

    def dispatch(script, *args):
        dispatched.append(run_script(script, *args, music=music, spotify=spotify).stdout.decode())
        return ""

    monkeypatch.setattr(macos, "javascript", dispatch)
    publisher = Mock(snapshot={"media": {"player": "Spotify"}})
    command = {"id": "test", "action": "media_play_pause", "payload": {}}
    client = Mock()
    agent.process_commands(client, SimpleNamespace(device_id="mac"), [command], tmp_path, None, quick,
                           publisher, Event())
    assert client.post.call_args.kwargs["json"]["ok"]
    if fallback:
        quick.send_media_event.assert_not_called()
        assert dispatched == [expected]
    else:
        assert dispatched == []
        assert quick.send_media_event.call_count == 1
        assert quick.send_media_event.call_args.args[0] == expected


@pytest.mark.parametrize("music,expected", [("paused", "music"), ("stopped", "spotify")])
def test_metadata_in_progress_keeps_original_process_and_deadline(monkeypatch, music, expected):
    result = run_script(playback.MEDIA_SCRIPT, "probe", music=music)
    assert result.stderr.rstrip().endswith(f"vitals-metadata-{expected}".encode())
    process = MagicMock(returncode=0)
    process.__enter__.return_value = process
    process.communicate.side_effect = [
        subprocess.TimeoutExpired("osascript", 1.5, stderr=result.stderr), (result.stdout, result.stderr)]
    launch = Mock(return_value=process)
    monkeypatch.setattr(playback, "Popen", launch)
    monkeypatch.setattr(playback, "monotonic", Mock(side_effect=[0, 1.625]))
    monkeypatch.setattr(playback, "javascript", Mock(side_effect=AssertionError("metadata restarted")))
    assert playback.read_playback(dual_player=True).raw["source"] == expected
    launch.assert_called_once()
    assert [c.kwargs["timeout"] for c in process.communicate.call_args_list] == [1.5, 1.375]
    process.kill.assert_not_called()


@pytest.mark.parametrize("live", [True, False])
@pytest.mark.parametrize("blocked", ["player", "artwork"])
def test_heartbeat_publishes_cache_during_single_background_refresh(monkeypatch, live, blocked):
    started, release, stopped = Event(), Event(), Event()
    threads = []

    def work(stage):
        threads.append(get_ident())
        if stage == blocked:
            started.set()
            release.wait(3)

    def read():
        work("player")
        raw = dict(player="Apple Music", source="music", status="paused", title="new", identity="new")
        return playback.ActiveTrack(playback.normalize_track(raw), raw)

    def artwork(*args):
        work("artwork")
        return b"image"

    monkeypatch.setattr(playback, "extract_artwork", artwork)
    sampler = macos.Sampler.__new__(macos.Sampler)
    sampler.sample_hardware = sampler.sample_idle = dict
    sampler.sample_volume_update = lambda: ({}, ())
    player = sampler.playback = macos.AgentPlayback()
    player._read = Mock(side_effect=read)
    player.hold.track = playback.normalize_track(dict(
        player="Apple Music", source="music", status="paused", title="cached", identity="old"))
    player.observing = not live
    player.next_read = float("inf")
    publisher = Mock(live=live, interval=3)
    published = []

    def publish(snapshot, revision, cache):
        published.append(cache.current()["title"])
        stopped.set()

    publisher.hardware.side_effect = publish
    with ThreadPoolExecutor(max_workers=1) as worker:
        refresh = agent.PlaybackNotifications(worker, publisher, player, Event())
        if not live:
            refresh.heartbeat(False)
            assert refresh.pending is None
            refresh.changed()
            assert refresh.pending is None
        try:
            agent.hardware_heartbeats(publisher, sampler, Mock(), stopped, Event(), media_refresh=refresh)
            assert started.wait(1)
            assert published == ["cached"] and not refresh.pending.done()
            for _ in range(10):
                refresh.heartbeat(live)
        finally:
            release.set()
        refresh.pending.result(timeout=2)
        refresh.close()
    assert len(set(threads)) == 1 and get_ident() not in threads
    assert player.current()["title"] == "new"
    player._read.assert_called_once()
    publisher.control.assert_not_called()


def test_busy_artwork_upload_does_not_hold_up_or_duplicate_heartbeat_work():
    cfg = SimpleNamespace(device_id="mac", device_name="Mac")
    client, artwork = Mock(), Mock()
    started, release = Event(), Event()

    def upload(*args, **kwargs):
        started.set()
        release.wait(3)
        return Mock(status_code=200)

    client.post.side_effect = upload
    artwork.bytes_for.return_value = b"cover"
    with ThreadPoolExecutor(max_workers=1) as worker:
        publisher = agent.SnapshotPublisher(client, cfg, None, None, media_worker=worker)
        publisher._post = Mock(return_value=True)
        try:
            publisher.hardware({"media": {"artwork_version": "v1"}}, 0, artwork)
            assert started.wait(1)
            publisher.hardware({}, 0, artwork)
            assert publisher._post.call_count == 2 and not publisher.pending_artwork.done()
        finally:
            release.set()
    client.post.assert_called_once()
