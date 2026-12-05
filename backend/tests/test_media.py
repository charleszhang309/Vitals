"""Windows 媒体会话、歌词缓存、Core Audio 和 Tailnet 路由。"""

import asyncio
from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from functools import wraps
from hashlib import sha256
import sys
from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

import httpx
import pytest
from fastapi import HTTPException

from backend import audio_windows, controls_windows
from backend.config import Settings
from backend.main import create_app
from backend.lyrics import LyricsCache, Track, candidate_score, parse_lrc, resolve_source, search_qq, fetch_qq, search_title
from backend.media import EMPTY_INPUT_VOLUME, MacMediaBridge, MediaAction, MediaBridge, SceneAudioChange, SceneMediaChange, VolumeChange
from backend.media_desktop import InteractiveMediaBridge, WindowsAudio, WindowsMedia
from backend.scratchpad import Scratchpad


def async_test(coroutine):
    @wraps(coroutine)
    def run(*args, **kwargs):
        return asyncio.run(coroutine(*args, **kwargs))
    return run


def session(app_id, title, status):
    info = SimpleNamespace(playback_status=status, playback_rate=1, controls=SimpleNamespace(
        is_play_enabled=True, is_pause_enabled=True, is_next_enabled=True, is_playback_position_enabled=True))
    timeline = SimpleNamespace(start_time=timedelta(seconds=10), end_time=timedelta(seconds=210),
                               position=timedelta(seconds=30), min_seek_time=timedelta(seconds=15),
                               max_seek_time=timedelta(seconds=180), last_updated_time=datetime.now(timezone.utc))
    return SimpleNamespace(source_app_user_model_id=app_id, get_playback_info=lambda: info,
                           get_timeline_properties=lambda: timeline, try_skip_next_async=AsyncMock(return_value=True),
                           try_change_playback_position_async=AsyncMock(return_value=True),
                           try_get_media_properties_async=AsyncMock(return_value=SimpleNamespace(
                               title=title, artist="Sample artist", album_title="Sample album", thumbnail=None)))


@async_test
async def test_smtc_session_choice_is_stable_and_uses_native_seek_positions():
    chrome, second_tab = session("Chrome.exe", "Fixture one", 4), session("Chrome.exe", "Fixture two", 5)
    apple = session("AppleInc.AppleMusicWin_8wekyb3d8bbwe!App", "Fixture three", 5)
    media = WindowsMedia()
    media.manager = SimpleNamespace(get_sessions=lambda: [chrome, second_tab, apple], get_current_session=lambda: apple)
    snapshot = await media.state()
    first, second, current = snapshot["sessions"]
    assert [item["player"] for item in snapshot["sessions"]] == ["Chrome", "Chrome", "Apple Music"]
    assert snapshot["current_session_id"] == current["session_id"]
    assert first["status"] == "playing" and second["status"] == "paused"
    assert second["position_seconds"] == 20 and second["duration_seconds"] == 200
    assert first["session_id"] != second["session_id"]

    await media.act(MediaAction(action="next", session_id=second["session_id"]))
    second_tab.try_skip_next_async.assert_awaited_once()
    chrome.try_skip_next_async.assert_not_awaited()
    assert (await media.state())["sessions"][1]["session_id"] == second["session_id"]
    await media.act(MediaAction(action="seek", session_id=second["session_id"], track_id=second["track_id"], position_seconds=35))
    second_tab.try_change_playback_position_async.assert_awaited_once_with(450000000)
    media.manager.get_sessions = lambda: [chrome, apple]
    with pytest.raises(HTTPException) as gone:
        await media.act(MediaAction(action="next", session_id=second["session_id"]))
    assert gone.value.status_code == 404


@async_test
async def test_smtc_keeps_late_artwork_for_the_same_track():
    native = session("Chrome.exe", "Fixture", 4)
    media = WindowsMedia()
    media.manager = SimpleNamespace(get_sessions=lambda: [native], get_current_session=lambda: native)
    original = (await media.state())["sessions"][0]
    native.try_get_media_properties_async.return_value.thumbnail = object()
    media.refresh_after = 0
    with patch("backend.media_desktop.artwork_bytes", new=AsyncMock(return_value=b"webp")) as read:
        updated = (await media.state())["sessions"][0]
        assert updated["track_id"] == original["track_id"]
        assert updated["has_artwork"]
        assert await media.artwork(updated["session_id"], updated["artwork_version"]) == b"webp"
        read.assert_awaited_once()


@pytest.mark.parametrize("native_current", [True, False])
@async_test
async def test_scene_media_rechecks_track_and_paused_state_at_play_time(native_current):
    native = session("Chrome.exe", "First", 5)
    native.try_play_async = AsyncMock(return_value=True)
    media = WindowsMedia()
    media.manager = SimpleNamespace(get_sessions=lambda: [native], get_current_session=lambda: native if native_current else None)
    track, = (await media.state())["sessions"]
    change = SceneMediaChange(session_id=track["session_id"], track_id=track["track_id"], expected="paused", value="playing")
    first = native.try_get_media_properties_async.return_value
    changed = SimpleNamespace(title="Second", artist=first.artist, album_title=first.album_title, thumbnail=None)
    native.try_get_media_properties_async.side_effect = [first, changed]
    assert not await media.scene_media(change)
    native.try_get_media_properties_async.side_effect = None
    native.get_playback_info().playback_status = 4
    assert not await media.scene_media(change)
    native.try_play_async.assert_not_awaited()
    native.get_playback_info().playback_status = 5
    with pytest.raises(HTTPException, match="unconfirmed"):
        await media.scene_media(change)
    def play():
        native.get_playback_info().playback_status = 4
        return True
    native.try_play_async.side_effect = play
    assert await media.scene_media(change)
    assert native.try_play_async.await_count == 2


@pytest.mark.parametrize("replace_target", [False, True])
@async_test
async def test_scene_pause_only_observes_original_fallback_session(replace_target):
    other, target = session("Other.exe", "Other", 5), session("Music.exe", "Song", 4)
    players = [other, target]
    media = WindowsMedia()
    media.manager = SimpleNamespace(get_sessions=lambda: players, get_current_session=lambda: None)
    track = (await media.state())["sessions"][1]

    async def accept():
        # An unrelated player must not consume any of the post-command deadline.
        other.try_get_media_properties_async.reset_mock()
        other.try_get_media_properties_async.side_effect = AssertionError("unrelated metadata read")
        if replace_target:
            players[1] = session("Music.exe", "Song", 5)
        else:
            asyncio.get_running_loop().call_later(0.08, setattr, target.get_playback_info(), "playback_status", 5)
        return True

    target.try_pause_async = accept
    change = SceneMediaChange(session_id=track["session_id"], track_id=track["track_id"],
                              expected="playing", value="paused")
    if replace_target:
        with pytest.raises(HTTPException, match="unconfirmed"):
            await media.scene_media(change)
    else:
        assert await media.scene_media(change)
    other.try_get_media_properties_async.assert_not_awaited()


@async_test
async def test_scene_readback_rejects_a_new_native_current_player():
    target, other = session("Music.exe", "Song", 4), session("Browser.exe", "Song", 5)
    media = WindowsMedia()
    media.manager = SimpleNamespace(get_sessions=lambda: [target, other], get_current_session=lambda: target)
    track = (await media.state())["sessions"][0]
    async def pause():
        target.get_playback_info().playback_status = 5
        media.manager.get_current_session = lambda: other
        return True
    target.try_pause_async = pause
    with pytest.raises(HTTPException, match="unconfirmed"):
        await media.scene_media(SceneMediaChange(session_id=track["session_id"], track_id=track["track_id"],
                                                expected="playing", value="paused"))


def test_scene_audio_guards_native_endpoint_and_value():
    endpoint = Mock()
    endpoint.GetMasterVolumeLevelScalar.return_value = .35
    speakers = SimpleNamespace(id="speakers", EndpointVolume=endpoint)
    headphones = SimpleNamespace(id="headphones", EndpointVolume=Mock())
    cache = SimpleNamespace(render=0, endpoints=Mock(), default_device=Mock(return_value=speakers))
    change = SceneAudioChange(field="percent", expected={"identity": audio_windows.device_key("speakers"), "value": 34}, value=10)
    assert WindowsAudio._scene_audio(cache, change.field, change) is None
    change.expected.value = 35
    cache.default_device.side_effect = [speakers, headphones]
    assert WindowsAudio._scene_audio(cache, change.field, change) is None
    endpoint.SetMasterVolumeLevelScalar.assert_not_called()
    headphones.EndpointVolume.SetMasterVolumeLevelScalar.assert_not_called()
    cache.default_device.side_effect = None
    endpoint.GetMasterVolumeLevelScalar.side_effect = [.35, .35, .11]
    assert WindowsAudio._scene_audio(cache, change.field, change) == 11
    endpoint.SetMasterVolumeLevelScalar.assert_called_once_with(.10, None)


@async_test
async def test_scene_bridge_read_and_write_propagate_unavailable():
    bridge = MediaBridge()
    bridge.call = AsyncMock(return_value=None)
    assert (await bridge.volume(None))["available"] is False
    with pytest.raises(HTTPException) as read_error:
        await bridge.read_scene_audio(None, "muted")
    with pytest.raises(HTTPException) as write_error:
        await bridge.scene_audio(None, SceneAudioChange(field="muted", expected={"identity": "out", "value": True}, value=False))
    assert read_error.value.status_code == write_error.value.status_code == 503


@async_test
async def test_interactive_bridge_uses_native_scene_audio_and_media(monkeypatch):
    bridge = InteractiveMediaBridge()
    bridge.audio = WindowsAudio()
    endpoint = Mock()
    endpoint.GetMute.return_value = False
    endpoint.SetMute.side_effect = lambda value, _: setattr(endpoint.GetMute, "return_value", value)
    device = SimpleNamespace(id="speakers", EndpointVolume=endpoint)
    cache = SimpleNamespace(render=0, endpoints=Mock(), default_device=lambda *_: device)
    monkeypatch.setattr("backend.media_desktop.run_audio", lambda operation, *args: operation(cache, *args))
    reading = await bridge.read_scene_audio(None, "muted")
    assert reading == {"identity": audio_windows.device_key(device.id), "value": False}
    assert await bridge.scene_audio(None, SceneAudioChange(field="muted", expected=reading, value=True)) is True

    native = session("Chrome.exe", "Song", 4)
    def pause():
        native.get_playback_info().playback_status = 5
        return True
    native.try_pause_async = AsyncMock(side_effect=pause)
    bridge.player.manager = SimpleNamespace(get_sessions=lambda: [native], get_current_session=lambda: native)
    track, = (await bridge.state(None))["sessions"]
    assert await bridge.scene_media(None, SceneMediaChange(session_id=track["session_id"], track_id=track["track_id"],
                                                           expected="playing", value="paused"))
    native.try_pause_async.assert_awaited_once()


@pytest.fixture
def wasapi(monkeypatch):
    audio_windows.close_audio()
    devices = {0: [], 1: []}
    defaults = {}
    threads = []

    def record(name):
        return Mock(side_effect=lambda *args: threads.append((name, get_ident())))

    initialize, uninitialize = record("initialize"), record("uninitialize")
    enumerator = SimpleNamespace(
        GetDefaultAudioEndpoint=Mock(side_effect=lambda flow, _: defaults.get(flow)),
        RegisterEndpointNotificationCallback=record("register"), UnregisterEndpointNotificationCallback=record("unregister"),
    )

    def switch(native_id, _roles):
        for flow, endpoints in devices.items():
            if any(device.id == native_id for device in endpoints):
                defaults[flow] = SimpleNamespace(GetId=lambda: native_id)
                return
        raise OSError("unplugged")

    utilities = SimpleNamespace(
        GetAllDevices=Mock(side_effect=lambda flow, _: devices[flow]), GetDeviceEnumerator=Mock(return_value=enumerator),
        SetDefaultDevice=Mock(side_effect=switch), CreateDevice=Mock(),
    )
    value = lambda n: SimpleNamespace(value=n)
    modules = {
        "comtypes": SimpleNamespace(CoInitializeEx=initialize, CoUninitialize=uninitialize, COINIT_MULTITHREADED=0),
        "pycaw.utils": SimpleNamespace(AudioUtilities=utilities, AudioSession=lambda control: control),
        "pycaw.api.audiopolicy": SimpleNamespace(IAudioSessionControl2=object()),
        "pycaw.constants": SimpleNamespace(EDataFlow=SimpleNamespace(eRender=value(0), eCapture=value(1)),
                                           ERole=SimpleNamespace(eMultimedia=value(1), eConsole=value(0)),
                                           DEVICE_STATE=SimpleNamespace(ACTIVE=value(1))),
        "pycaw.callbacks": SimpleNamespace(MMNotificationClient=object),
    }
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    with audio_windows.audio_session():
        yield SimpleNamespace(devices=devices, defaults=defaults, utilities=utilities, enumerator=enumerator,
                              initialize=initialize, uninitialize=uninitialize, threads=threads)


def test_audio_uses_one_apartment_and_preserves_unspecified_settings(wasapi):
    endpoint = SimpleNamespace(SetMasterVolumeLevelScalar=Mock(), SetMute=Mock(),
                               GetMasterVolumeLevelScalar=lambda: .73, GetMute=lambda: 1)
    audio = WindowsAudio()
    speakers = SimpleNamespace(id="native-speakers", FriendlyName="Speakers", EndpointVolume=endpoint)
    headphones_endpoint = SimpleNamespace(GetMasterVolumeLevelScalar=lambda: .26, GetMute=lambda: 0)
    headphones = SimpleNamespace(id="native-headphones", FriendlyName="Headphones", EndpointVolume=headphones_endpoint)
    wasapi.devices[0] = [speakers, headphones]
    wasapi.defaults[0] = SimpleNamespace(GetId=lambda: speakers.id)
    speakers_id, headphones_id = map(audio_windows.device_key, (speakers.id, headphones.id))
    assert audio.volume(VolumeChange(percent=73)) == {
        "available": True, "percent": 73, "muted": True, "device_id": speakers_id,
        "devices": [{"id": speakers_id, "name": "Speakers"}, {"id": headphones_id, "name": "Headphones"}],
        **EMPTY_INPUT_VOLUME,
    }
    endpoint.SetMasterVolumeLevelScalar.assert_called_once_with(.73, None)
    endpoint.SetMute.assert_not_called()
    audio.volume(VolumeChange(muted=False))
    endpoint.SetMute.assert_called_once_with(0, None)
    assert wasapi.utilities.GetAllDevices.call_args_list == [call(0, 1), call(1, 1)]
    assert wasapi.enumerator.GetDefaultAudioEndpoint.call_args_list == [call(0, 1), call(1, 1)] * 2
    switched = audio.volume(VolumeChange(device_id=headphones_id))
    assert (switched["device_id"], switched["percent"], switched["muted"]) == (headphones_id, 26, False)
    with pytest.raises(HTTPException) as disconnected:
        audio.volume(VolumeChange(device_id="e" * 64))
    assert disconnected.value.status_code == 409
    assert wasapi.utilities.SetDefaultDevice.call_args.args[0] == "native-headphones"
    del wasapi.defaults[0]
    wasapi.enumerator.RegisterEndpointNotificationCallback.call_args.args[0].on_device_state_changed(headphones.id, "disabled", 2)
    snapshot = audio.volume()
    assert not snapshot["available"] and len(snapshot["devices"]) == 2
    audio_windows.close_audio()
    assert [name for name, _ in wasapi.threads] == ["initialize", "register", "unregister", "uninitialize"]
    owner = {thread for _, thread in wasapi.threads}
    assert len(owner) == 1 and get_ident() not in owner
    wasapi.enumerator.UnregisterEndpointNotificationCallback.assert_called_once_with(
        wasapi.enumerator.RegisterEndpointNotificationCallback.call_args.args[0])


def test_windows_audio_switches_default_capture_and_changes_only_microphone_controls(wasapi):
    audio = WindowsAudio()
    endpoint = Mock(GetMasterVolumeLevelScalar=Mock(return_value=.17), GetMute=Mock(return_value=1))
    usb = SimpleNamespace(id="native-usb-mic", FriendlyName="USB mic", EndpointVolume=endpoint)
    built_in = SimpleNamespace(id="native-mic", FriendlyName="Microphone")
    wasapi.devices[1] = [built_in, usb]
    wasapi.defaults[1] = SimpleNamespace(GetId=lambda: built_in.id)

    def enumerate_devices(flow, _state):
        if flow == 0:
            raise OSError("render endpoints unavailable")
        return wasapi.devices[flow]

    wasapi.utilities.GetAllDevices.side_effect = enumerate_devices
    usb_id = audio_windows.device_key(usb.id)
    result = audio.volume(VolumeChange(input_device_id=usb_id, input_percent=17, input_muted=True))
    assert not result["available"]
    assert result["input_devices"] == [{"id": audio_windows.device_key(built_in.id), "name": "Microphone"},
                                       {"id": usb_id, "name": "USB mic"}]
    assert result["input_device_id"] == usb_id and result["input_percent"] == 17 and result["input_muted"] is True
    assert wasapi.enumerator.GetDefaultAudioEndpoint.call_args_list == [call(1, 1)] * 3
    assert wasapi.utilities.SetDefaultDevice.call_args.args[0] == "native-usb-mic"
    endpoint.SetMasterVolumeLevelScalar.assert_called_once_with(.17, None)
    endpoint.SetMute.assert_called_once_with(1, None)


@pytest.mark.parametrize("notifications", [True, False])
def test_default_microphone_is_rechecked_without_a_notification(wasapi, notifications):
    audio = WindowsAudio()
    first, second = [SimpleNamespace(id=name, FriendlyName=name, EndpointVolume=Mock(
        GetMasterVolumeLevelScalar=lambda: .25, GetMute=lambda: False)) for name in ("first", "second")]
    wasapi.devices[1] = [first, second]
    if not notifications:
        wasapi.enumerator.RegisterEndpointNotificationCallback.side_effect = OSError("registration failed")

    def default(device):
        wasapi.defaults[1] = SimpleNamespace(GetId=lambda: device.id)

    default(first)
    assert audio.current_volume(None)["input_device_id"] == audio_windows.device_key(first.id)
    default(second)
    assert audio.current_volume(None)["input_device_id"] == audio_windows.device_key(second.id)
    default(first)
    assert audio.current_volume(None)["input_device_id"] == audio_windows.device_key(first.id)
    default(second)  # No callback arrives before the write.
    audio.volume(VolumeChange(input_muted=True))
    first.EndpointVolume.SetMute.assert_not_called()
    second.EndpointVolume.SetMute.assert_called_once_with(1, None)
    assert wasapi.utilities.GetAllDevices.call_args_list == [call(0, 1), call(1, 1)]

    default(first)  # The most recent read or write saw the second device.
    second_id = audio_windows.device_key(second.id)
    assert audio.volume(VolumeChange(input_device_id=second_id))["input_device_id"] == second_id
    wasapi.utilities.SetDefaultDevice.assert_called_once()
    assert wasapi.utilities.SetDefaultDevice.call_args.args[0] == second.id


def test_combined_audio_write_stops_if_the_default_changes_mid_request(wasapi):
    first, second = [SimpleNamespace(id=name, FriendlyName=name, EndpointVolume=Mock()) for name in ("first", "second")]
    wasapi.devices[1] = [first, second]
    wasapi.defaults[1] = SimpleNamespace(GetId=lambda: first.id)
    first.EndpointVolume.SetMasterVolumeLevelScalar.side_effect = lambda *args: wasapi.defaults.update(
        {1: SimpleNamespace(GetId=lambda: second.id)})

    with pytest.raises(HTTPException, match="503"):
        WindowsAudio().volume(VolumeChange(input_percent=20, input_muted=True))
    first.EndpointVolume.SetMasterVolumeLevelScalar.assert_called_once_with(.2, None)
    first.EndpointVolume.SetMute.assert_not_called()
    second.EndpointVolume.SetMute.assert_not_called()


def test_switch_confirmation_maps_native_endpoint_not_found_to_503(wasapi):
    class MissingDefault(audio_windows.COMError):
        hresult = audio_windows.NOT_FOUND

    first, second = [SimpleNamespace(id=name, FriendlyName=name) for name in ("first", "second")]
    wasapi.devices[0] = [first, second]
    wasapi.enumerator.GetDefaultAudioEndpoint.side_effect = [
        SimpleNamespace(GetId=lambda: first.id), MissingDefault(audio_windows.NOT_FOUND, "endpoint not found", None),
    ]

    with pytest.raises(HTTPException) as unavailable:
        WindowsAudio().volume(VolumeChange(device_id=audio_windows.device_key(second.id)))
    assert (unavailable.value.status_code, unavailable.value.detail) == (503, "Windows 默认音频输出设备不可用")
    wasapi.utilities.SetDefaultDevice.assert_called_once()
    assert wasapi.enumerator.GetDefaultAudioEndpoint.call_args_list == [call(0, 1)] * 2


def test_audio_replaces_disconnected_enumerator_on_its_worker(wasapi):
    speaker = SimpleNamespace(id="speaker", FriendlyName="Speaker", EndpointVolume=Mock(
        GetMasterVolumeLevelScalar=lambda: .42, GetMute=lambda: False))
    wasapi.devices[0] = [speaker]
    wasapi.defaults[0] = SimpleNamespace(GetId=lambda: speaker.id)
    audio = WindowsAudio()
    assert audio.current_volume(None)["percent"] == 42
    owner = next(thread for name, thread in wasapi.threads if name == "initialize")

    def assert_owner(*args):
        assert get_ident() == owner

    replacement = SimpleNamespace(
        GetDefaultAudioEndpoint=Mock(side_effect=lambda flow, _: wasapi.defaults.get(flow)),
        RegisterEndpointNotificationCallback=Mock(side_effect=assert_owner),
        UnregisterEndpointNotificationCallback=Mock(side_effect=assert_owner),
    )
    def recreate():
        assert_owner()
        return replacement

    wasapi.utilities.GetDeviceEnumerator.side_effect = recreate
    wasapi.enumerator.GetDefaultAudioEndpoint.side_effect = OSError("enumerator disconnected")
    assert audio.current_volume(None)["percent"] == 42
    assert wasapi.utilities.GetDeviceEnumerator.call_count == 2
    wasapi.enumerator.UnregisterEndpointNotificationCallback.assert_called_once()
    replacement.RegisterEndpointNotificationCallback.assert_called_once()
    audio_windows.close_audio()
    replacement.UnregisterEndpointNotificationCallback.assert_called_once_with(
        replacement.RegisterEndpointNotificationCallback.call_args.args[0])


@pytest.mark.parametrize("public_error", [True, False])
def test_audio_rebuilds_worker_exceptions_without_native_tracebacks(wasapi, public_error):
    released = []

    class NativeObject:
        def __del__(self):
            released.append(get_ident())

    def fail(_cache):
        native = NativeObject()
        if public_error:
            raise HTTPException(409, "session gone")
        raise OSError(native)

    with pytest.raises(HTTPException if public_error else OSError) as caught:
        audio_windows.run_audio(fail)
    if public_error:
        assert (caught.value.status_code, caught.value.detail) == (409, "session gone")
    else:
        assert caught.value.args == ("Windows audio native operation failed",)
    assert [item.name for item in caught.traceback] == [
        "test_audio_rebuilds_worker_exceptions_without_native_tracebacks", "run_audio"]
    assert caught.value.__context__ is None
    assert released == [next(thread for name, thread in wasapi.threads if name == "initialize")]


def test_audio_shutdown_rejects_queued_work_and_releases_stuck_callers(wasapi, monkeypatch):
    entered, release = Event(), Event()
    monkeypatch.setattr(audio_windows, "AUDIO_SHUTDOWN_TIMEOUT", .05)

    def active(_cache):
        entered.set()
        release.wait(5)

    queued = Mock()
    with ThreadPoolExecutor(max_workers=2) as requests:
        first = requests.submit(audio_windows.run_audio, active)
        assert entered.wait(1)
        worker = audio_windows._worker
        second = requests.submit(audio_windows.run_audio, queued)
        try:
            with worker.condition:
                assert worker.condition.wait_for(lambda: bool(worker.pending), timeout=1)
            audio_windows.close_audio()
            assert worker.thread.daemon and worker.thread.is_alive()
            for request in (first, second):
                with pytest.raises(HTTPException, match="503"):
                    request.result(timeout=1)
            with pytest.raises(HTTPException, match="503"):
                audio_windows.run_audio(queued)
            queued.assert_not_called()
            wasapi.uninitialize.assert_not_called()
        finally:
            release.set()
            worker.thread.join(1)
    wasapi.uninitialize.assert_called_once()
    assert len({thread for _, thread in wasapi.threads}) == 1


def test_audio_callback_refreshes_shared_render_devices_and_default(wasapi):
    sessions = Mock(GetCount=Mock(return_value=0))
    speaker = SimpleNamespace(id="first", FriendlyName="First", EndpointVolume=Mock(
        GetMasterVolumeLevelScalar=lambda: .4, GetMute=lambda: False), AudioSessionManager=Mock(
        GetSessionEnumerator=Mock(return_value=sessions)))
    wasapi.devices[0] = [speaker]
    wasapi.defaults[0] = SimpleNamespace(GetId=lambda: speaker.id)
    audio = WindowsAudio()
    assert audio.current_volume(None)["percent"] == 40
    assert controls_windows.app_audio() == {"sessions": []}
    assert controls_windows.app_audio() == {"sessions": []}
    assert wasapi.utilities.GetAllDevices.call_args_list == [call(0, 1), call(1, 1)]
    assert speaker.AudioSessionManager.GetSessionEnumerator.call_count == 2

    replacement = SimpleNamespace(id="second", FriendlyName="Second", EndpointVolume=Mock(
        GetMasterVolumeLevelScalar=lambda: .6, GetMute=lambda: True))
    wasapi.devices[0] = [replacement]
    wasapi.defaults[0] = SimpleNamespace(GetId=lambda: replacement.id)
    notification = wasapi.enumerator.RegisterEndpointNotificationCallback.call_args.args[0]
    notification.on_default_device_changed("eRender", 0, "eMultimedia", 1, replacement.id)
    snapshot = audio.current_volume(None)
    assert snapshot["percent"] == 60 and snapshot["muted"]
    assert snapshot["devices"] == [{"id": audio_windows.device_key(replacement.id), "name": "Second"}]


def test_audio_ttl_applies_when_notification_registration_fails(wasapi, monkeypatch):
    clock = 100
    monkeypatch.setattr(audio_windows, "monotonic", lambda: clock)
    wasapi.enumerator.RegisterEndpointNotificationCallback.side_effect = OSError("registration failed")
    audio = WindowsAudio()
    audio.current_volume(None)
    clock = 109.9
    audio.current_volume(None)
    assert wasapi.utilities.GetAllDevices.call_count == 2
    clock = 110
    audio.current_volume(None)
    assert wasapi.utilities.GetAllDevices.call_args_list == [call(0, 1), call(1, 1)] * 2
    wasapi.enumerator.RegisterEndpointNotificationCallback.assert_called_once()


def test_audio_retries_stale_endpoint_and_cached_session_manager(wasapi):
    stale_endpoint = Mock(GetMasterVolumeLevelScalar=lambda: .2, GetMute=Mock(return_value=False))
    first = SimpleNamespace(id="speaker", FriendlyName="Speaker", EndpointVolume=stale_endpoint)
    wasapi.devices[0] = [first]
    wasapi.defaults[0] = SimpleNamespace(GetId=lambda: first.id)
    audio = WindowsAudio()
    assert audio.current_volume(None)["percent"] == 20
    stale_endpoint.GetMute.side_effect = OSError("stale cached endpoint")
    stale_manager = Mock(GetSessionEnumerator=Mock(side_effect=OSError("stale session manager")))
    wasapi.devices[0] = [SimpleNamespace(id=first.id, FriendlyName=first.FriendlyName, AudioSessionManager=stale_manager,
                                         EndpointVolume=Mock(GetMasterVolumeLevelScalar=lambda: .8, GetMute=lambda: False))]
    assert audio.current_volume(None)["percent"] == 80
    assert stale_endpoint.GetMute.call_count == 2
    assert wasapi.utilities.GetAllDevices.call_args_list == [call(0, 1), call(1, 1)] * 2

    refreshed_manager = Mock(GetSessionEnumerator=Mock(return_value=Mock(GetCount=lambda: 0)))
    wasapi.devices[0] = [SimpleNamespace(id=first.id, FriendlyName=first.FriendlyName, AudioSessionManager=refreshed_manager)]
    assert controls_windows.app_audio() == {"sessions": []}
    stale_manager.GetSessionEnumerator.assert_called_once()
    refreshed_manager.GetSessionEnumerator.assert_called_once()
    assert wasapi.utilities.GetAllDevices.call_args_list[-1] == call(0, 1)


@pytest.mark.parametrize("notification", [False, True])
def test_bad_session_manager_is_quarantined_without_flushing_other_caches(wasapi, monkeypatch, notification):
    clock = 100
    monkeypatch.setattr(controls_windows, "monotonic", lambda: clock)
    empty_sessions = Mock(GetCount=lambda: 0)
    unavailable = Mock(side_effect=OSError("cannot access this endpoint"))
    healthy = Mock(return_value=empty_sessions)
    wasapi.devices[0] = [SimpleNamespace(id=name, FriendlyName=name, AudioSessionManager=SimpleNamespace(
        GetSessionEnumerator=read)) for name, read in [("bad", unavailable), ("good", healthy)]]
    audio = WindowsAudio()
    audio.current_volume(None)

    for _ in range(3):
        assert controls_windows.app_audio() == {"sessions": []}
    audio.current_volume(None)
    assert unavailable.call_count == 2
    assert healthy.call_count == 3
    assert wasapi.utilities.GetAllDevices.call_args_list == [call(0, 1), call(1, 1), call(0, 1)]

    unavailable.side_effect = None
    unavailable.return_value = empty_sessions
    if notification:
        callback = wasapi.enumerator.RegisterEndpointNotificationCallback.call_args.args[0]
        callback.on_device_state_changed("bad", "active", 1)
    else:
        clock += controls_windows.SESSION_MANAGER_RETRY
    assert controls_windows.app_audio() == {"sessions": []}
    assert unavailable.call_count == 3


@async_test
async def test_mac_media_hashes_input_ids_and_resolves_commands_in_device_order():
    input_id = sha256(b"native-mic").hexdigest()
    output_id = sha256(b"native-speakers").hexdigest()
    native = {"percent": 20, "muted": False, "device_id": "native-speakers",
              "devices": [{"id": "native-speakers", "name": "Speakers"}],
              "input_percent": 47, "input_muted": True, "input_device_id": "native-mic",
              "input_devices": [{"id": "native-mic", "name": "Microphone"}]}
    bridge = MacMediaBridge()
    with (patch("mac_agent.macos.volume", return_value=native), patch("mac_agent.macos.execute_command") as command):
        snapshot = await bridge.volume(None)
        assert snapshot["device_id"] == output_id and snapshot["input_device_id"] == input_id
        assert snapshot["input_devices"] == [{"id": input_id, "name": "Microphone"}]
        assert await bridge.set_volume(None, VolumeChange(input_device_id=input_id, input_percent=47,
                                                         input_muted=True)) == snapshot
        assert command.call_args_list == [call("input_audio_device_set", {"device_id": "native-mic"}),
                                          call("input_volume_set", {"percent": 47}),
                                          call("input_volume_mute", {"muted": True})]
        with pytest.raises(HTTPException) as rejected:
            await bridge.set_volume(None, VolumeChange(input_device_id=output_id))
        assert rejected.value.status_code == 404
        assert command.call_count == 3


def test_lrc_offsets_multiple_timestamps_and_empty_lines():
    assert parse_lrc("[ti:测试]\n[01:02.300]第二行\n[00:00.100][00:12.45]第一行\n[00:23.3]\n[offset:-200]") == [
        {"time": 0.0, "text": "第一行"}, {"time": 12.25, "text": "第一行"},
        {"time": 23.1, "text": ""}, {"time": 62.1, "text": "第二行"},
    ]


@async_test
async def test_lrclib_matches_precisely_and_caches_hits_and_misses(tmp_path):
    store = Scratchpad(tmp_path)
    store.initialize()
    cache = LyricsCache(store)
    track = {"title": "Test Song", "artist": "Test Artist", "album": "Test Album", "duration_seconds": 190.2}
    paths = []

    def provider(request):
        for host, contents in {
            "c.y.qq.com": {"data": {"song": {"list": []}}},
            "mobileservice.kugou.com": {"data": {"info": []}},
            "music.163.com": {"code": 200, "result": {"songs": []}},
        }.items():
            if request.url.host == host:
                return httpx.Response(200, json=contents)
        paths.append(request.url.path)
        assert request.headers["user-agent"].startswith("Vitals/")
        if request.url.params["track_name"] == "Missing":
            return httpx.Response(200, json=[])
        return httpx.Response(200, json=[
            {"trackName": "Test Song", "artistName": "Wrong Artist", "duration": 190, "plainLyrics": "incorrect"},
            {"trackName": "Test Song", "artistName": "Test Artist", "duration": 220, "plainLyrics": "incorrect"},
            {"trackName": "Test Song", "artistName": "Test Artist", "duration": 190, "syncedLyrics": "[00:12.34]正确"},
        ])

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        first, second = await asyncio.gather(cache.get(client, track), cache.get(client, {**track, "title": "Ｔｅｓｔ Song"}))
        assert paths == ["/api/search"]
        assert first == second and first["lines"] == [{"time": 12.34, "text": "正确"}]
        assert first["source"] == "lrclib"
        assert await LyricsCache(store).get(client, track, refresh=True) == first
        missing = {**track, "title": "Missing"}
        assert (await cache.get(client, missing))["status"] == "missing"
        assert (await LyricsCache(store).get(client, missing))["status"] == "missing"
        assert paths == ["/api/search"] * 3


def test_lyrics_search_terms_and_candidate_versions():
    assert search_title("Ｓｏ Far Away (feat. Jamie Scott & Romy Dya) [2017 Remastered]") == "So Far Away"
    assert search_title("So Far Away — 2017 Remaster") == "So Far Away"
    assert search_title("So Far Away - feat. Jamie Scott") == "So Far Away"
    assert search_title("Armageddon （Live）") == "Armageddon (Live)"
    studio = Track.from_state({"title": "Armageddon [Remastered]", "artist": "aespa", "album": "Armageddon - Single",
                               "duration_seconds": 196})
    assert candidate_score(studio, Track("Armageddon (世界末日)", "aespa (에스파)", "Armageddon", 197)) >= 95
    assert candidate_score(studio, Track("Armageddon (Live)", "aespa", "Armageddon", 196)) == 0
    assert candidate_score(studio, Track("Armageddon", "aespa", "Live at Wembley", 196)) == 0
    assert candidate_score(Track("Armageddon - Live", "aespa", "", 196), studio) == 0
    assert candidate_score(studio, Track("Armageddon", "Wrong Artist", "Armageddon", 196)) < 80
    assert candidate_score(studio, Track("Armageddon", "aespa", "Other Album", 208)) < 80
    assert candidate_score(studio, Track("Armageddon", "aespa", "Armageddon", 203)) in range(80, 95)
    assert candidate_score(Track("Live Forever", "Oasis"), Track("Live Forever", "Oasis")) == 100


@async_test
async def test_lyrics_title_only_fallback_checks_cross_script_identity():
    track = Track("玉蝴蝶", "Nicholas Tse", "玉蝴蝶", 290)
    studio = Track("玉蝴蝶", "谢霆锋", "玉蝴蝶", 288)
    assert 80 <= candidate_score(track, studio) < 95
    assert candidate_score(track, Track("玉蝴蝶", "謝霆鋒", "容祖兒演唱會 世界巡迴", 290)) == 0
    assert candidate_score(track, Track("玉蝴蝶", "謝霆鋒", "玉蝴蝶", 300)) == 0
    assert candidate_score(track, Track("玉蝴蝶", "謝霆鋒", "Unrelated album", 290)) == 0
    assert candidate_score(track, Track("玉蝴蝶", "Unrelated Artist", "玉蝴蝶", 290)) == 0
    queries = []

    def provider(request):
        assert request.headers["referer"] == "https://y.qq.com/"
        if request.url.path.endswith("search_for_qq_cp"):
            query = request.url.params["w"]
            queries.append(query)
            items = [] if "nicholas tse" in query else [
                {"songname": "玉蝴蝶 (Live)", "singer": [{"name": "谢霆锋"}], "interval": 290, "songmid": "live"},
                {"songname": studio.title, "singer": [{"name": studio.artist}], "albumname": studio.album,
                 "interval": studio.duration, "songmid": "studio"},
            ]
            return httpx.Response(200, json={"data": {"song": {"list": items}}})
        assert request.url.params["songmid"] == "studio"
        return httpx.Response(200, json={"lyric": b64encode("[00:06.20]测试歌词".encode()).decode()})

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        result, failed = await resolve_source(client, track, search_qq, fetch_qq)
    assert queries == ["玉蝴蝶 nicholas tse", "玉蝴蝶"]
    assert not failed and result[1]["lines"] == [{"time": 6.2, "text": "测试歌词"}]


@async_test
async def test_lyrics_sources_start_in_parallel_and_apply_confidence_then_priority(tmp_path, monkeypatch):
    monkeypatch.setattr("backend.lyrics.SOURCE_TIMEOUT", .6)
    store = Scratchpad(tmp_path)
    store.initialize()
    cache = LyricsCache(store)
    started = set()
    ready = asyncio.Event()
    served = []
    qq_duration = 204
    slow = asyncio.Event()
    lrc = b64encode(b"[00:04.20]Synthetic line").decode()
    lookup = {"title": "Armageddon (feat. Guest)", "artist": "aespa", "album": "Armageddon", "duration_seconds": 196}

    async def provider(request):
        host, path = request.url.host, request.url.path
        if path in {"/soso/fcgi-bin/search_for_qq_cp", "/api/v3/search/song", "/api/cloudsearch/pc", "/api/search"}:
            assert "feat" not in str(request.url).casefold()
            started.add(host)
            if len(started) == 4:
                ready.set()
            await ready.wait()
        if host == "c.y.qq.com":
            if path.startswith("/soso"):
                return httpx.Response(200, json={"data": {"song": {"list": [
                    {"songname": "Armageddon (Live)", "singer": [{"name": "aespa"}], "interval": 196,
                     "albumname": "Armageddon", "songmid": "rejected"},
                    {"songname": "Armageddon", "singer": [{"name": "aespa"}], "interval": qq_duration,
                     "albumname": "Armageddon", "songmid": "acceptable"},
                ]}}})
            served.append(request.url.params["songmid"])
            assert request.url.params["songmid"] == "acceptable"
            return httpx.Response(200, json={"lyric": lrc})
        if host == "mobileservice.kugou.com":
            return httpx.Response(200, json={"data": {"info": [
                {"hash": "recording", "songname": "Armageddon", "singername": "aespa", "duration": 196},
            ]}})
        if host == "lyrics.kugou.com":
            if path == "/search":
                assert request.url.params["hash"] == "recording"
                return httpx.Response(200, json={"candidates": [
                    {"id": "42", "accesskey": "key", "song": "Armageddon", "singer": "aespa", "duration": 196000},
                ]})
            assert request.url.params["id"] == "42"
            if request.url.params["fmt"] == "krc":
                return httpx.Response(200, json={"content": "invalid KRC; fall back to LRC"})
            assert request.url.params["fmt"] == "lrc"
            served.append("kugou")
            return httpx.Response(200, json={"content": lrc})
        if host == "music.163.com":
            await slow.wait()
        return httpx.Response(200, json=[
            {"trackName": "Armageddon", "artistName": "aespa", "duration": 196, "syncedLyrics": "[00:00.00]Fallback"},
        ])

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        result = await cache.get(client, lookup)
        assert started == {"c.y.qq.com", "mobileservice.kugou.com", "music.163.com", "lrclib.net"}
        assert sorted(served) == ["acceptable", "kugou"]
        assert result["source"] == "kugou" and result["lines"] == [{"time": 4.2, "text": "Synthetic line"}]
        qq_duration = 196
        started.clear()
        ready.clear()
        assert (await cache.get(client, {**lookup, "duration_seconds": 197}))["source"] == "qqmusic"


@async_test
async def test_lyrics_negative_cache_retry_and_success_are_shared(tmp_path):
    store = Scratchpad(tmp_path)
    store.initialize()
    track = {"title": "Song", "artist": "Artist", "duration_seconds": 150}
    missing = {"status": "missing", "lines": [], "plain": None}
    found = {"status": "synced", "lines": [{"time": 0, "text": "Line"}], "plain": None, "source": "netease"}
    with patch("backend.lyrics.find_lyrics", new=AsyncMock(side_effect=[missing, found])) as find:
        cache = LyricsCache(store)
        assert await cache.get(None, track) == missing
        assert await LyricsCache(store).get(None, track) == missing
        assert find.await_count == 1
        assert await cache.get(None, track, refresh=True) == found
        assert await LyricsCache(store).get(None, track) == found
        assert await cache.get(None, track, refresh=True) == found
        assert find.await_count == 2


@async_test
async def test_lyrics_retry_endpoint_keeps_identity_and_origin_guard(tmp_path):
    session_id, track_id = "a" * 32, "b" * 64
    track = {"session_id": session_id, "track_id": track_id}
    bridge = MediaBridge()
    bridge.state = AsyncMock(return_value={"current_session_id": session_id, "sessions": [track]})
    cache = Mock(get=AsyncMock(return_value={"status": "missing", "lines": [], "plain": None}))
    with (patch("backend.main.host_identity", return_value={"platform": "windows", "name": "Fixture"}),
          patch("backend.main.MediaBridge", return_value=bridge), patch("backend.main.LyricsCache", return_value=cache)):
        app = create_app(Settings(), tmp_path, tailnet_listeners={"100.64.0.1"})
    external = object()
    app.state.external_client = external
    path = f"/api/media/lyrics?track_id={track_id}&refresh=1"
    origin = "https://100.64.0.1:3993"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=origin) as loopback:
        assert (await loopback.get(path)).status_code == 403
    transport = httpx.ASGITransport(app, client=("100.64.0.2", 41234))
    async with httpx.AsyncClient(transport=transport, base_url=origin) as client:
        assert (await client.get(path, headers={"Origin": "https://external.invalid"})).status_code == 403
        reply = await client.get(path, headers={"Origin": origin})
        assert reply.status_code == 200 and reply.json()["status"] == "missing"
        assert (await client.get(path.replace(track_id, "d" * 64))).json()["status"] == "missing"
    cache.get.assert_awaited_once_with(external, track, refresh=True)


@async_test
async def test_public_media_endpoints_cover_cache_and_volume_contract(tmp_path):
    identifier, version = "a" * 32, "b" * 64
    output_id = "c" * 64
    input_id = "d" * 64
    track = {"session_id": identifier, "track_id": version, "artwork_version": version, "has_artwork": True}
    bridge = MediaBridge()
    bridge.call = AsyncMock(side_effect=[
        httpx.Response(200, json={"available": True, "active": True, "current_session_id": identifier, "sessions": [track]}),
        httpx.Response(200, json={"available": True, "active": True, "current_session_id": identifier, "sessions": [track]}),
        httpx.Response(200, content=b"sample-webp"),
        httpx.Response(200, json={"available": True, "active": True, "current_session_id": identifier, "sessions": [track]}),
        httpx.Response(200, json={"available": True, "percent": 31, "muted": False}),
        httpx.Response(200, json={"available": True, "percent": 40, "muted": True, "device_id": output_id}),
        httpx.Response(200, json={"available": True, "percent": 40, "muted": True, "device_id": output_id,
                                  "input_devices": [{"id": input_id, "name": "Microphone"}],
                                  "input_device_id": input_id, "input_percent": 60, "input_muted": False}),
        httpx.Response(200, json={"accepted": True}),
    ])
    with (patch("backend.main.host_identity", return_value={"platform": "windows", "name": "Fixture"}),
          patch("backend.main.MediaBridge", return_value=bridge)):
        app = create_app(Settings(), tmp_path)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://localhost") as client:
        assert (await client.get("/api/media/state")).json()["active"]
        art_url = f"/api/media/artwork?session_id={identifier}&version={version}"
        image = await client.get(art_url)
        assert image.headers["content-type"] == "image/webp" and "immutable" in image.headers["cache-control"]
        unchanged = await client.get(art_url, headers={"If-None-Match": image.headers["etag"]})
        assert unchanged.status_code == 304
        initial = (await client.get("/api/media/volume")).json()
        assert initial["percent"] == 31
        assert {key: initial[key] for key in EMPTY_INPUT_VOLUME} == EMPTY_INPUT_VOLUME
        change = {"percent": 40, "muted": True, "device_id": output_id}
        switched = (await client.post("/api/media/volume", json=change)).json()
        assert switched["muted"] and switched["device_id"] == output_id
        assert bridge.call.await_args_list[-1].kwargs["json"] == change
        input_change = {"input_device_id": input_id, "input_percent": 60, "input_muted": False}
        microphone = (await client.post("/api/media/volume", json=input_change)).json()
        assert {key: microphone[key] for key in input_change} == input_change
        assert microphone["input_devices"] == [{"id": input_id, "name": "Microphone"}]
        assert bridge.call.await_args_list[-1].kwargs["json"] == input_change
        assert (await client.post("/api/media/action", json={"action": "toggle", "session_id": identifier})).json()["accepted"]
        assert (await client.post("/api/media/action", json={"action": "exec", "session_id": identifier})).status_code == 422
        assert (await client.post("/api/media/volume", json={"percent": 101})).status_code == 422
        assert (await client.post("/api/media/volume", json={"device_id": "device id"})).status_code == 422
        for invalid in ({"input_percent": -1}, {"input_muted": 0}, {"input_devices": []}, {"input_device_id": "wrong"}):
            assert (await client.post("/api/media/volume", json=invalid)).status_code == 422
        assert (await client.post("/api/media/volume", json={"percent": 40}, headers={"Origin": "https://other.test"})).status_code == 403
        assert bridge.call.await_count == 8


@async_test
async def test_media_idle_when_interactive_bridge_is_unavailable(tmp_path):
    with (patch("backend.main.host_identity", return_value={"platform": "windows", "name": "Fixture"}),
          patch("backend.main.MediaBridge", return_value=MediaBridge())):
        app = create_app(Settings(), tmp_path)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app),
                                 base_url="http://localhost") as client:
        assert (await client.get("/api/media/state")).json() == {
            "available": True, "active": False, "current_session_id": None, "sessions": [], "reason": "desktop_unavailable",
        }
        assert not (await client.get("/api/media/volume")).json()["available"]
        assert (await client.get("/api/media/lyrics")).json()["status"] == "missing"


@pytest.mark.parametrize("app_id, artist, album, expected", [
    ("AppleInc.AppleMusicWin_8wekyb3d8bbwe!App", "A — B", "", ("A", "B")),
    ("AppleInc.AppleMusicWin_8wekyb3d8bbwe!App", "A — B", "Album", ("A — B", "Album")),
    ("Chrome.exe", "A — B", "", ("A — B", "")),
])
@async_test
async def test_smtc_metadata_and_scene_identity_use_the_same_player_mapping(app_id, artist, album, expected):
    import json

    native = session(app_id, "Song", 5)
    def play():
        native.get_playback_info().playback_status = 4
        return True
    native.try_play_async = AsyncMock(side_effect=play)
    props = native.try_get_media_properties_async.return_value
    props.artist, props.album_title = artist, album
    media = WindowsMedia()
    media.manager = SimpleNamespace(get_sessions=lambda: [native], get_current_session=lambda: native)

    actual, = (await media.state())["sessions"]
    identity = sha256(json.dumps(("Song", *expected), ensure_ascii=False).encode()).hexdigest()
    assert (actual["artist"], actual["album"]) == expected and actual["track_id"] == identity
    assert await media.scene_media(SceneMediaChange(session_id=actual["session_id"], track_id=identity,
                                                   expected="paused", value="playing"))
    native.try_play_async.assert_awaited_once()
