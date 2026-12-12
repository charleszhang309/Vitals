from concurrent.futures import Future, ThreadPoolExecutor
from queue import Queue
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from mac_agent import agent, macos, playback


@pytest.mark.parametrize("error", [SyntaxError, httpx.InvalidURL])
def test_heartbeat_recovers_from_unexpected_sample_failure(error, caplog):
    sampler = Mock()
    sampler.sample.side_effect = [error("private title"), {"cpu": {}}]
    publisher = Mock(live=True, interval=3)
    stopped = Mock()
    stopped.is_set.side_effect = [False, False, True]
    agent.hardware_heartbeats(publisher, sampler, SimpleNamespace(ident=1), stopped, Event())
    assert publisher.hardware.call_args.args[0] == {"cpu": {}}
    assert error.__name__ in caplog.text and "private title" not in caplog.text


def test_failed_artwork_does_not_discard_successful_heartbeat(caplog):
    cfg = SimpleNamespace(device_id="mac", device_name="Mac")
    artwork = Mock()
    artwork.bytes_for.side_effect = SyntaxError("private image")
    snapshot = {"media": {"title": "track", "artwork_version": "v1"}, "volume": {}}
    with ThreadPoolExecutor(max_workers=1) as worker:
        publisher = agent.SnapshotPublisher(Mock(), cfg, None, Queue(), media_worker=worker)
        publisher._post = Mock(return_value=True)
        assert publisher.hardware(snapshot, 0, artwork)
    assert publisher.snapshot["media"]["title"] == "track"
    assert "SyntaxError" in caplog.text and "private image" not in caplog.text


def test_timer_sample_failure_is_contained_and_next_read_recovers(monkeypatch, caplog):
    timer = Mock()
    monkeypatch.setattr(playback, "Timer", timer)
    player = macos.AgentPlayback()
    track = {"title": "next", "track_id": None, "status": "paused"}
    player._read = Mock(side_effect=[playback.ActiveTrack({**track, "title": "old"}, {}),
                                     playback.ReadFailed("timeout"), SyntaxError("private title"),
                                     playback.ActiveTrack(track, {})])
    player.sample()
    player.sample(force=True)
    timer.call_args.args[1]()
    assert "SyntaxError" in caplog.text and "private title" not in caplog.text
    assert player.current()["title"] == "old"
    assert player.sample(force=True)["title"] == "next"


def test_media_notification_and_refresh_survive_bad_samples(caplog):
    publisher, player = Mock(live=True), Mock()
    player.sample.side_effect = [SyntaxError("private"), httpx.InvalidURL("private"), {"title": "next"}]
    agent.publish_notified_media(publisher, player, Event())
    with ThreadPoolExecutor(max_workers=1) as worker:
        refresh = agent.PlaybackNotifications(worker, publisher, player, Event())
        refresh.set()
        refresh.pending.result(timeout=2)
        refresh.set()
    publisher.control.assert_called_once_with({"media": {"title": "next"}})
    assert "SyntaxError" in caplog.text and "InvalidURL" in caplog.text and "private" not in caplog.text


def test_audio_timer_contains_unexpected_sample_failure(caplog):
    publisher, sampler = Mock(), Mock()
    publisher.defer_idle_volume.return_value = False
    sampler.sample_volume_update.side_effect = SyntaxError("private")
    agent.publish_notified_volume(publisher, sampler)
    publisher.control.assert_not_called()
    assert "SyntaxError" in caplog.text and "private" not in caplog.text


def test_heartbeat_future_restarts_after_backoff_but_not_on_stop(monkeypatch, caplog):
    workers, stopped = Mock(), Event()
    first, second, last = Future(), Future(), Future()
    workers.submit.side_effect = [first, second, last]
    heartbeat = Mock()
    monkeypatch.setattr(agent, "hardware_heartbeats", heartbeat)
    monkeypatch.setattr(stopped, "wait", Mock(return_value=False))
    agent.start_heartbeats(workers, Mock(), Mock(), Mock(), stopped, Event(), None, None)
    first.set_exception(ArithmeticError("private"))
    assert "ArithmeticError" in caplog.text and "private" not in caplog.text
    run, restart = workers.submit.call_args.args
    run(restart)
    stopped.wait.assert_called_once_with(agent.HEARTBEAT_SECONDS)
    heartbeat.assert_called_once()
    second.set_result(None)
    assert workers.submit.call_count == 3
    stopped.set()
    last.set_result(None)
    assert workers.submit.call_count == 3
