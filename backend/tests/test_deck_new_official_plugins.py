from contextlib import nullcontext
import json
from pathlib import Path
import subprocess
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from fastapi import HTTPException

from backend import media_desktop
from backend.media import MediaBridge
from backend.deck_plugin_manager import OFFICIAL, DeckPluginManager
from backend.deck_plugins import DeckPluginError, DeckPluginRegistry
from backend.scratchpad import Scratchpad
from mac_agent import desktop_input, keyboard_policy, playback


EDITOR = "vscode-cursor"
MUSIC = "music-plus"
PLUGINS = Path(__file__).resolve().parents[2] / "plugins"


@pytest.fixture
def registry():
    registry = DeckPluginRegistry(PLUGINS, enabled=[EDITOR, MUSIC])
    registry.load_enabled()
    yield registry
    for plugin_id in (EDITOR, MUSIC):
        registry.update(plugin_id, False, {})


def test_manifests_and_store_install(registry, tmp_path):
    assert {EDITOR, MUSIC} <= set(OFFICIAL)
    for plugin_id, actions in [(EDITOR, 10), (MUSIC, 6)]:
        plugin = registry.find(plugin_id)
        assert plugin.enabled and plugin.module is not None
        assert len(plugin.manifest.actions) == actions
        for item in (plugin.manifest, *plugin.manifest.actions, *plugin.manifest.feedbacks,
                     *plugin.manifest.variables, *plugin.manifest.config_schema):
            assert set(item.name) == {"en", "zh-CN"}
            for parameter in getattr(item, "parameters", []):
                assert set(parameter.name) == {"en", "zh-CN"}
    assert registry.find(EDITOR).module._settings == {"editor": "code", "workspace_path": ""}
    assert registry.find(MUSIC).module._settings == {"default_player": "auto", "playlist_uri": ""}

    store = Scratchpad(tmp_path / "data")
    store.initialize()
    managed = DeckPluginManager(DeckPluginRegistry(tmp_path / "legacy"), store.database.parent, PLUGINS, store.connect)
    managed.initialize()
    for plugin_id in (EDITOR, MUSIC):
        managed.install(managed.official_package(plugin_id))
    listing = managed.inventory(True)
    assert {item["id"] for item in listing["catalog"] if item["installed"]} == {EDITOR, MUSIC}
    assert all(managed.registry.find(plugin_id).module for plugin_id in (EDITOR, MUSIC))
    for script in ("build_windows.ps1", "build_macos.sh"):
        source = (PLUGINS.parent / "desktop" / "scripts" / script).read_text(encoding="utf-8")
        for plugin_id in (EDITOR, MUSIC):
            for filename in ("manifest.json", "plugin.py"):
                assert f"plugins/{plugin_id}/{filename}" in source

    managed.update(EDITOR, updates={"editor": "cursor", "workspace_path": str(tmp_path)})
    managed.update(MUSIC, updates={"default_player": "spotify", "playlist_uri": "spotify:playlist:example"})
    assert managed.registry.find(EDITOR).module._settings["editor"] == "cursor"
    assert managed.registry.find(MUSIC).module._settings["default_player"] == "spotify"
    for plugin_id, updates in [(EDITOR, {"editor": "cmd"}), (EDITOR, {"workspace_path": "x" * 501}),
                               (MUSIC, {"default_player": "vlc"}), (MUSIC, {"playlist_uri": "x" * 501})]:
        with pytest.raises(HTTPException) as error:
            managed.update(plugin_id, updates=updates)
        assert error.value.status_code == 422
    for plugin_id, action, params in [(EDITOR, "open-workspace", {"path": 42}),
                                      (MUSIC, "open-playlist", {"uri": True}),
                                      (MUSIC, "play-pause", {"uri": "https://example.com"})]:
        with pytest.raises(DeckPluginError, match="declared schema"):
            registry.execute_action(plugin_id, action, params)


@pytest.mark.parametrize(("platform", "native", "primary"), [("win32", "windows", "ctrl"), ("darwin", "macos", "cmd")])
def test_editor_all_shortcuts(registry, monkeypatch, platform, native, primary):
    module = registry.find(EDITOR).module
    monkeypatch.setattr(module, "sys", SimpleNamespace(platform=platform))
    dispatch, win, mac, require, audit = Mock(), Mock(), Mock(), Mock(), Mock()
    monkeypatch.setattr(desktop_input, "dispatch_input", dispatch)
    monkeypatch.setattr(module, "_windows_punctuation", win)
    monkeypatch.setattr(desktop_input, "mac_input", mac)
    monkeypatch.setattr(keyboard_policy, "require_enabled", require)
    monkeypatch.setattr(keyboard_policy, "audit", audit)

    for action in ("toggle-terminal", "toggle-sidebar", "command-palette", "quick-open", "split-editor", "run-task",
                   "format-document", "global-search", "toggle-comment"):
        assert registry.execute_action(EDITOR, action) == {"ok": True}
    assert dispatch.call_args_list == [call(native, shortcut=value) for value in (
        f"{primary}+b", f"{primary}+shift+p", f"{primary}+p", f"{primary}+shift+b", "shift+alt+f", f"{primary}+shift+f",
    )]
    if platform == "win32":
        assert win.call_args_list == [call(["ctrl"], 0xC0), call(["ctrl"], 0xDC), call(["ctrl"], 0xBF)]
        mac.assert_not_called()
    else:
        assert mac.call_args_list == [call([], None, None, symbolic_binding=(50, 1 << 18)),
                                      call([], None, None, symbolic_binding=(42, 1 << 20)),
                                      call([], None, None, symbolic_binding=(44, 1 << 20))]
        assert require.call_count == 3
        assert audit.call_args_list == [call("local", "hub", {"hotkey": name}) for name in ("ctrl+`", "cmd+\\", "cmd+/")]
        win.assert_not_called()
        require.side_effect = RuntimeError("permission denied")
        assert registry.execute_action(EDITOR, "toggle-terminal")["ok"] is False
        assert mac.call_count == 3


def test_editor_workspace_launch_and_validation(registry, monkeypatch, tmp_path):
    module = registry.find(EDITOR).module
    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="darwin"))
    run = Mock()
    monkeypatch.setattr(module.subprocess, "run", run)
    monkeypatch.setattr(module, "_mac_cli", Mock(return_value=["/mock/bin/cursor"]))
    folder = tmp_path / "project & notes"
    folder.mkdir()
    other = tmp_path / "another"
    other.mkdir()
    registry.update(EDITOR, True, {"editor": "cursor", "workspace_path": str(folder)})
    assert registry.execute_action(EDITOR, "open-workspace") == {"ok": True}
    assert registry.execute_action(EDITOR, "open-workspace", {"path": str(other)}) == {"ok": True}
    module._mac_cli.assert_called_with("cursor")
    assert [args.args[0] for args in run.call_args_list] == [["/mock/bin/cursor", str(folder.resolve())],
                                                           ["/mock/bin/cursor", str(other.resolve())]]
    assert all(args.kwargs["shell"] is False and args.kwargs["timeout"] == 10 for args in run.call_args_list)
    file = tmp_path / "file.txt"
    file.touch()
    for invalid in (str(file), str(tmp_path / "missing"), "--new-window", "relative", "a\0b", "a\nb", "x" * 501):
        assert registry.execute_action(EDITOR, "open-workspace", {"path": invalid})["ok"] is False
    assert run.call_count == 2
    run.side_effect = subprocess.TimeoutExpired("cursor", 10)
    assert registry.execute_action(EDITOR, "open-workspace")["ok"] is False
    module._mac_cli.side_effect = FileNotFoundError("missing CLI")
    assert registry.execute_action(EDITOR, "open-workspace")["ok"] is False
    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="linux"))
    assert registry.execute_action(EDITOR, "quick-open")["ok"] is False


def test_windows_editor_uses_executable_and_cli_script_without_batch_shell(registry, monkeypatch, tmp_path):
    module = registry.find(EDITOR).module
    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="win32"))
    root = tmp_path / "editor"
    wrapper = root / "bin" / "code.cmd"
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text(r'"%~dp0..\Code.exe" "%~dp0..\0123456789\resources\app\out\cli.js" %*', encoding="utf-8")
    binary = root / "Code.exe"
    binary.touch()
    cli = root / "0123456789" / "resources" / "app" / "out" / "cli.js"
    cli.parent.mkdir(parents=True)
    cli.touch()
    folder = tmp_path / "workspace"
    folder.mkdir()
    monkeypatch.setattr(module.shutil, "which", lambda name: str(wrapper) if name == "code.cmd" else None)
    run = Mock()
    monkeypatch.setattr(module.subprocess, "run", run)
    assert registry.execute_action(EDITOR, "open-workspace", {"path": str(folder)}) == {"ok": True}
    assert run.call_args.args[0] == [str(binary), str(cli), str(folder.resolve())]
    assert run.call_args.kwargs["env"]["ELECTRON_RUN_AS_NODE"] == "1"
    assert run.call_args.kwargs["shell"] is False
    assert run.call_args.kwargs["timeout"] == 10


@pytest.mark.parametrize("platform", ["win32", "darwin"])
def test_playlist_uri_validation_and_launch(registry, monkeypatch, platform):
    module = registry.find(MUSIC).module
    monkeypatch.setattr(module, "sys", SimpleNamespace(platform=platform))
    open_windows, run = Mock(), Mock()
    monkeypatch.setattr(module.os, "startfile", open_windows, raising=False)
    monkeypatch.setattr(module.subprocess, "run", run)
    registry.update(MUSIC, True, {"default_player": "spotify", "playlist_uri": "spotify:playlist:example"})
    valid = ["spotify:playlist:example", "music://playlist/example", "https://music.example/playlist", "http://music.example/list"]
    assert registry.execute_action(MUSIC, "open-playlist") == {"ok": True}
    for uri in valid[1:]:
        assert registry.execute_action(MUSIC, "open-playlist", {"uri": uri}) == {"ok": True}
    for uri in ("file:///etc/passwd", "javascript:alert(1)", "ftp://example.com", "https://", "https:missing-host",
                "https://user:password@example.com", "https://example.com:abc", "https://example.com/with space",
                "music:\nplaylist", "spotify:\0playlist", "spotify:", "https://example.com/%0a", "https://example.com/%zz",
                "https://example.com\\x", "https://example.com/\u200b", "https://example.com/" + "x" * 500):
        assert registry.execute_action(MUSIC, "open-playlist", {"uri": uri})["ok"] is False
    if platform == "win32":
        assert open_windows.call_args_list == [call(uri) for uri in valid]
        run.assert_not_called()
        open_windows.side_effect = OSError("unavailable handler")
    else:
        assert [args.args[0] for args in run.call_args_list] == [["/usr/bin/open", uri] for uri in valid]
        assert all(args.kwargs["shell"] is False and args.kwargs["timeout"] == 5 for args in run.call_args_list)
        open_windows.assert_not_called()
        run.side_effect = subprocess.TimeoutExpired("open", 5)
    assert registry.execute_action(MUSIC, "open-playlist")["ok"] is False


def test_windows_media_actions_and_preferred_player(registry, monkeypatch):
    module = registry.find(MUSIC).module
    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(media_desktop, "media_apartment", nullcontext)
    controls = SimpleNamespace(is_play_pause_toggle_enabled=True, is_next_enabled=True, is_previous_enabled=True,
                               is_shuffle_enabled=True)
    info = SimpleNamespace(playback_status=4, controls=controls, is_shuffle_active=False)
    spotify = Mock(source_app_user_model_id="Spotify.exe")
    spotify.get_playback_info.return_value = info
    for method in ("try_toggle_play_pause_async", "try_skip_next_async", "try_skip_previous_async", "try_change_shuffle_active_async"):
        setattr(spotify, method, AsyncMock(return_value=True))
    spotify.try_get_media_properties_async = AsyncMock(return_value=SimpleNamespace(title="Track", artist="Artist", album_title="Album"))
    local = Mock(source_app_user_model_id="vlc.exe")
    local.get_playback_info.return_value = info
    local.try_skip_next_async = AsyncMock(return_value=True)
    manager = Mock()
    manager.get_current_session.return_value = local
    manager.get_sessions.return_value = [local, spotify]
    monkeypatch.setattr(media_desktop.WindowsMedia, "manager_for_desktop", AsyncMock(return_value=manager))
    foreground = Mock(return_value=True)
    monkeypatch.setattr(module, "_spotify_is_foreground", foreground)
    dispatch = Mock()
    monkeypatch.setattr(desktop_input, "dispatch_input", dispatch)

    assert registry.execute_action(MUSIC, "next-track") == {"ok": True}
    local.try_skip_next_async.assert_awaited_once()
    registry.update(MUSIC, True, {"default_player": "spotify"})
    for action in ("play-pause", "next-track", "previous-track", "toggle-shuffle", "like-track"):
        assert registry.execute_action(MUSIC, action) == {"ok": True}
    spotify.try_toggle_play_pause_async.assert_awaited_once()
    spotify.try_skip_next_async.assert_awaited_once()
    spotify.try_skip_previous_async.assert_awaited_once()
    spotify.try_change_shuffle_active_async.assert_awaited_once_with(True)
    dispatch.assert_called_once_with("windows", shortcut="alt+shift+b")
    assert module._windows("spotify") == {"player": "Spotify", "status": "playing", "title": "Track", "artist": "Artist"}

    controls.is_shuffle_enabled = False
    assert registry.execute_action(MUSIC, "toggle-shuffle") == {"ok": True}
    dispatch.assert_called_with("windows", shortcut="ctrl+s")
    foreground.return_value = False
    assert registry.execute_action(MUSIC, "like-track")["ok"] is False
    controls.is_next_enabled = False
    assert registry.execute_action(MUSIC, "next-track")["ok"] is False
    assert dispatch.call_count == 2
    registry.update(MUSIC, True, {"default_player": "auto"})
    assert registry.execute_action(MUSIC, "like-track")["ok"] is False


def test_windows_legacy_media_bridge_fallback(registry, monkeypatch):
    module = registry.find(MUSIC).module
    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(media_desktop, "media_apartment", nullcontext)
    monkeypatch.setattr(media_desktop.WindowsMedia, "manager_for_desktop", AsyncMock(side_effect=OSError("no session")))
    session = {"session_id": "a" * 32, "player": "Apple Music", "status": "playing", "title": "Song", "artist": "Artist"}
    state = AsyncMock(return_value={"sessions": [session], "current_session_id": session["session_id"]})
    action = AsyncMock(return_value={"accepted": True})
    monkeypatch.setattr(MediaBridge, "state", state)
    monkeypatch.setattr(MediaBridge, "action", action)
    registry.update(MUSIC, True, {"default_player": "apple-music"})
    assert module._windows("apple-music") == session
    assert registry.execute_action(MUSIC, "play-pause") == {"ok": True}
    assert action.call_args.args[1].action == "toggle"
    assert action.call_args.args[1].session_id == session["session_id"]
    assert registry.execute_action(MUSIC, "toggle-shuffle")["ok"] is False
    state.return_value = {"sessions": [], "current_session_id": None}
    assert registry.execute_action(MUSIC, "next-track")["ok"] is False


def test_mac_music_actions_and_spotify_fallback(registry, monkeypatch):
    module = registry.find(MUSIC).module
    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="darwin"))
    run = Mock(return_value=SimpleNamespace(stdout=""))
    monkeypatch.setattr(module.subprocess, "run", run)
    dispatch, foreground = Mock(), Mock(return_value=True)
    monkeypatch.setattr(module, "_spotify_is_foreground", foreground)
    monkeypatch.setattr(desktop_input, "dispatch_input", dispatch)
    registry.update(MUSIC, True, {"default_player": "apple-music"})
    for action in ("play-pause", "next-track", "previous-track"):
        assert registry.execute_action(MUSIC, action) == {"ok": True}
    assert [args.args[0][-2:] for args in run.call_args_list] == [["playpause", "music"], ["nextTrack", "music"], ["previousTrack", "music"]]
    assert all(args.args[0][4] == playback.MEDIA_SCRIPT and args.kwargs["shell"] is False and args.kwargs["timeout"] == 3
               for args in run.call_args_list)
    run.return_value.stdout = "ok"
    for action in ("like-track", "toggle-shuffle"):
        assert registry.execute_action(MUSIC, action) == {"ok": True}
        assert run.call_args.args[0][-3:] == [module.MAC_EXTRA, "music", action]
    registry.update(MUSIC, True, {"default_player": "spotify"})
    assert registry.execute_action(MUSIC, "like-track") == {"ok": True}
    dispatch.assert_called_once_with("macos", shortcut="alt+shift+b")
    assert registry.execute_action(MUSIC, "toggle-shuffle") == {"ok": True}
    assert run.call_args.args[0][-2:] == ["spotify", "toggle-shuffle"]
    foreground.return_value = False
    assert registry.execute_action(MUSIC, "like-track")["ok"] is False
    dispatch.assert_called_once()
    run.side_effect = subprocess.TimeoutExpired("osascript", 3)
    assert registry.execute_action(MUSIC, "toggle-shuffle")["ok"] is False


def test_mac_auto_metadata_and_local_media_key(registry, monkeypatch):
    module = registry.find(MUSIC).module
    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="darwin"))
    session = {"source": "spotify", "status": "playing", "player": "Spotify", "title": "Track", "artist": "Artist"}
    run = Mock(return_value=SimpleNamespace(stdout=json.dumps(session)))
    monkeypatch.setattr(module.subprocess, "run", run)
    assert module._mac_probe("auto") == session
    assert run.call_args.args[0][-2:] == ["probe", ""]
    assert module._mac_probe("spotify") == session
    assert run.call_args.args[0][-2:] == ["probe", "spotify"]
    run.side_effect = [SimpleNamespace(stdout="null"), SimpleNamespace(stdout="ok")]
    require, audit = Mock(), Mock()
    monkeypatch.setattr(keyboard_policy, "require_enabled", require)
    monkeypatch.setattr(keyboard_policy, "audit", audit)
    assert registry.execute_action(MUSIC, "next-track") == {"ok": True}
    assert run.call_args.args[0][-2:] == [module.MAC_MEDIA_KEY, "17"]
    require.assert_called_once()
    audit.assert_called_once_with("local", "hub", {"hotkey": "media-next-track"})


def test_music_cache_reads_nonblocking_and_discards_obsolete_refresh(registry, monkeypatch):
    module = registry.find(MUSIC).module
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(module, "monotonic", clock)
    started, release = Event(), Event()
    state = {"status": "playing", "title": "Song", "artist": "Artist", "player": "Spotify"}

    def read(preferred):
        started.set()
        assert release.wait(2)
        return state.copy()

    reader = Mock(side_effect=read)
    monkeypatch.setattr(module, "_read_media", reader)
    threads = []

    def worker(**kwargs):
        thread = Thread(**kwargs)
        threads.append(thread)
        return thread

    monkeypatch.setattr(module, "Thread", worker)
    assert registry.get_state(MUSIC, "is-playing") is False
    assert started.wait(1)
    for _ in range(5):
        assert registry.get_variables(MUSIC) == {}
    reader.assert_called_once_with("auto")
    release.set()
    threads[0].join(2)
    assert not threads[0].is_alive()
    assert registry.get_state(MUSIC, "is-playing") is True
    assert registry.get_variables(MUSIC) == {"track": "Song", "artist": "Artist", "player": "Spotify"}
    reader.assert_called_once()

    # Change preferences while a refresh is running; the old player result must be discarded.
    release.clear()
    started.clear()
    clock.return_value += 6
    registry.get_variables(MUSIC)
    assert started.wait(1)
    registry.update(MUSIC, True, {"default_player": "apple-music"})
    assert registry.get_variables(MUSIC) == {}
    release.set()
    threads[-1].join(2)
    assert module._cache.snapshot == {}
    state.update(status="paused", title="Other", player="Apple Music")
    assert registry.get_state(MUSIC, "is-playing") is False
    threads[-1].join(2)
    assert registry.get_variables(MUSIC) == {"track": "Other", "artist": "Artist", "player": "Apple Music"}
    reader.assert_called_with("apple-music")
    clock.return_value += 6
    assert registry.get_state(MUSIC, "is-playing") is False
    assert reader.call_count == 3  # idle 15-second TTL

    clock.return_value += 15
    reader.side_effect = OSError("player closed")
    registry.get_variables(MUSIC)
    threads[-1].join(2)
    assert registry.get_variables(MUSIC) == {}
    assert registry.get_state(MUSIC, "is-playing") is False
    module.shutdown()
    clock.return_value += 100
    assert module.get_variables() == {}
    assert reader.call_count == 4
