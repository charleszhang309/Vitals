import json
from pathlib import Path
from queue import Queue
from types import SimpleNamespace
from unittest.mock import Mock

import httpcore
import httpx
import pytest

from mac_agent import agent, api, clipboard, reminders


def test_default_identity_persists_and_is_distinct_per_install(tmp_path):
    ids = []
    for name in ("a", "b"):
        path = tmp_path / name
        path.write_text(json.dumps({"server_url": "https://hub.test", "token": "shared"}))
        ids.append(api.Config.load(path).device_id)
        assert api.Config.load(path).device_id == ids[-1]
    assert ids[0] != ids[1] and all(i.startswith("mac-") for i in ids)


def test_legacy_duplicate_surfaces_pairing_conflict(tmp_path, monkeypatch):
    monkeypatch.setenv("VITALS_DESKTOP_HOME", str(tmp_path))
    (tmp_path / "desktop-language.json").write_text('"en"')
    path = tmp_path / "settings"
    path.write_text(json.dumps({"server_url": "https://hub.test", "token": "shared", "device_id": "macbook",
                               "device_token": "a" * 43, "device_token_scope": ["https://hub.test", "macbook"]}))
    auth = api.Config.load(path).auth
    with httpx.Client(auth=auth, transport=httpx.MockTransport(lambda _: httpx.Response(401))) as client:
        with pytest.raises(ValueError, match="macbook pairing conflict"):
            client.get("https://hub.test/api/agents/macbook/heartbeat")


def test_revoked_desktop_stops_without_enrollment():
    rejected, revoked = Mock(), Mock()
    auth = api.DesktopAuth("token", rejected, revoked)
    with httpx.Client(auth=auth, transport=httpx.MockTransport(
            lambda _: httpx.Response(403, headers={"X-Vitals-Pairing": "device_revoked"}))) as client:
        client.get("https://hub.test/heartbeat")
    revoked.assert_called_once()
    rejected.assert_not_called()


@pytest.mark.parametrize("storage", ["credentials", "legacy_credentials"])
def test_rotated_bearer_retries_only_the_receipt(tmp_path, storage):
    path = tmp_path / "settings"
    scope = ["https://hub.test", "studio"]
    path.write_text(json.dumps({"server_url": scope[0], "device_id": scope[1], "token": "shared",
                                "device_token": "a"*43, "device_token_scope": scope}))
    auth = api.Config.load(path).auth
    getattr(auth, storage).write_text(json.dumps({"device_token": "b"*43, "device_token_scope": scope}))
    seen = []
    def reply(request):
        seen.append((request.url.path, request.headers["Authorization"]))
        return httpx.Response(401 if len(seen) == 1 else 200)
    with httpx.Client(auth=auth, transport=httpx.MockTransport(reply)) as client:
        assert client.post("https://hub.test/result").status_code == 200
    assert seen == [("/result", "Bearer " + c*43) for c in "ab"]


def test_pinned_connections_try_remaining_eligible_addresses(monkeypatch):
    monkeypatch.setattr(api.socket, "getaddrinfo", lambda *a, **k: [
        (0, 0, 0, "", (ip, 443)) for ip in ("100.64.1.1", "192.0.2.8", "100.64.1.2")])
    connect = Mock(side_effect=[httpcore.ConnectTimeout("first unavailable"), Mock()])
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect)
    api.TailnetBackend(httpx.URL("https://hub.test")).connect_tcp("hub.test", 443, 4)
    assert [c.args[0] for c in connect.call_args_list] == ["100.64.1.1", "100.64.1.2"]


def test_idle_foreground_updates_coalesce_until_heartbeat():
    client = Mock()
    publisher = agent.SnapshotPublisher(client, SimpleNamespace(device_id="mac", device_name="Mac"), None, Queue())
    publisher.live = False
    publisher.control({"foreground_app": "one"}, passive=True)
    publisher.control({"foreground_app": "two"}, passive=True)
    assert publisher.snapshot["foreground_app"] == "two"
    client.post.assert_not_called()


def test_expired_tcp_slice_skips_tls_and_tries_next_address(monkeypatch):
    first, second = Mock(), Mock()
    monkeypatch.setattr(api, "monotonic", lambda: 3)
    stream = api.CandidateStream(iter([(second, 5)]), (first, 3), None)
    assert stream.start_tls("context", "hub.test", 4) is second.start_tls.return_value
    first.start_tls.assert_not_called()
    first.close.assert_called_once()
    second.start_tls.assert_called_once_with(ssl_context="context", server_hostname="hub.test", timeout=2)


def test_passive_media_waits_for_idle_heartbeat():
    from threading import Event
    publisher, playback, dirty = Mock(live=False), Mock(), Event()
    agent.publish_notified_media(publisher, playback, dirty)
    assert dirty.is_set()
    playback.sample.assert_not_called()
    publisher.control.assert_not_called()
    publisher.live = True
    agent.publish_notified_media(publisher, playback, dirty)
    playback.sample.assert_called_once_with(force=True)
    publisher.control.assert_called_once_with({"media": playback.sample.return_value}, passive=True)


def test_native_reminder_timestamp():
    assert reminders.revision("2026-06-01T12:30:09.123Z").isoformat() == "2026-06-01T12:30:09.123000+00:00"


@pytest.mark.parametrize("pref,text", [("en", "Copied the latest scratchpad text"), ("zh-CN", "已复制中转站最新文字")])
def test_clipboard_uses_desktop_preference(tmp_path, monkeypatch, pref, text):
    monkeypatch.setenv("VITALS_DESKTOP_HOME", str(tmp_path))
    (tmp_path / "desktop-language.json").write_text(json.dumps(pref))
    apple = Mock()
    monkeypatch.setattr(clipboard, "apple", apple)
    clipboard.notify("pull")
    assert text in apple.call_args.args[0]


def test_enrollment_dns_deadline_includes_resolution(monkeypatch):
    from threading import Event
    release = Event()
    monkeypatch.setattr(api.socket, "getaddrinfo", lambda *a, **k: release.wait(2))
    try:
        with pytest.raises(httpcore.ConnectTimeout):
            api.resolve("hub.test", 443, api.monotonic() + 0.01)
    finally:
        release.set()


def test_seek_rechecks_identity_at_dispatch(monkeypatch):
    from fastapi import HTTPException
    from backend.media import MacMediaBridge, MediaAction
    from mac_agent import playback
    bridge = MacMediaBridge()
    raw = {"source":"music", "player":"Apple Music", "status":"playing", "title":"One",
           "identity":"native-one", "position":12, "duration":180}
    observed = playback.ActiveTrack(playback.normalize_track(raw), raw)
    read = Mock(return_value=observed)
    monkeypatch.setattr(playback, "read_playback", read)
    first = bridge._state(fresh=True)["sessions"][0]
    action = MediaAction(action="seek", position_seconds=23, session_id=first["session_id"], track_id=first["track_id"])
    dispatch = Mock(return_value="track_changed\n")
    monkeypatch.setattr("mac_agent.native.javascript", dispatch)
    with pytest.raises(HTTPException) as changed:
        bridge._action(action)
    assert changed.value.status_code == 409
    assert dispatch.call_args.args[-1] == "native-one"
    assert 'id !== args[3]' in dispatch.call_args.args[0]
    read.return_value = playback.ReadFailed("incomplete_metadata")
    with pytest.raises(HTTPException):
        bridge._action(action)
    dispatch.assert_called_once()


def test_release_scripts_stage_license_and_test_frozen_import():
    project = Path(__file__).resolve().parents[2]
    scripts = project / "desktop/scripts"
    mac = (scripts / "build_macos.sh").read_text(encoding="utf-8")
    win = (scripts / "build_windows.ps1").read_text(encoding="utf-8")
    for script in (mac, win):
        assert "glisse/LICENSE" in script and "glisse-LICENSE.txt" in script
    assert "--hidden-import caldav.davclient" in mac
    assert '"$build/frozen/vitals-hub" --check-caldav' in mac
    assert "from caldav import DAVClient" in (scripts / "sidecar_entry.py").read_text(encoding="utf-8")


def test_installer_only_targets_vitals_binaries():
    project = Path(__file__).resolve().parents[2]
    windows = project / "desktop/src-tauri/windows"
    hook = (windows / "installer-hooks.nsh").read_text(encoding="utf-8")
    assert "/T /PID" not in hook
    assert "CheckIfAppIsRunning" not in hook
    assert "ExecutablePath -eq" in hook
    version_gate = "GetVersionInfo($$desktop).ProductVersion"
    assert hook.index(version_gate) < hook.index(r'-File "$PLUGINSDIR\vitals-stop.ps1"')

    stop = (windows / "vitals-stop.ps1").read_text(encoding="utf-8")
    assert "/T /PID" not in stop
    path_check = "if ($path -eq $desktop -or $path -eq $hub)"
    assert stop.index(").ExecutablePath") < stop.index(path_check) < stop.index("$p.Kill()")


def test_live_playback_burst_keeps_only_one_trailing_read():
    from concurrent.futures import Future
    from threading import Event
    first, trailing = Future(), Future()
    sender = Mock()
    sender.submit.side_effect = [first, trailing]
    publisher = Mock(live=True)
    dirty = Event()
    notifications = agent.PlaybackNotifications(sender, publisher, Mock(), dirty)
    notifications.changed()
    first.set_running_or_notify_cancel()
    for _ in range(30):
        notifications.changed()
    assert sender.submit.call_count == 2
    publisher.live = False
    notifications.changed()
    assert dirty.is_set() and sender.submit.call_count == 2
