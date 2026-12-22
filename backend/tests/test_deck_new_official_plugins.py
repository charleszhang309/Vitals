from contextlib import nullcontext
import json
import os
import plistlib
import shutil
import sys
from pathlib import Path
import subprocess
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from fastapi import HTTPException

from backend import deck_plugin_targets as targets, media_desktop
from backend.media import MediaBridge
from backend.deck_plugin_manager import OFFICIAL, DeckPluginManager
from backend.deck_plugins import DeckPluginError, DeckPluginRegistry
from backend.scratchpad import Scratchpad
from mac_agent import desktop_input, keyboard_policy, playback, scene_clock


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
    for plugin_id, actions, version in [(EDITOR, 10, "1.0.1"), (MUSIC, 6, "1.0.2")]:
        plugin = registry.find(plugin_id)
        assert plugin.enabled and plugin.module is not None
        assert plugin.manifest.version == version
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
    managed.update(MUSIC, updates={"default_player": "spotify", "playlist_uri": "spotify:playlist:37i9dQZF1DXcBWIGoYBM5M"})
    assert managed.registry.find(EDITOR).module._settings["editor"] == "cursor"
    assert managed.registry.find(MUSIC).module._settings["default_player"] == "spotify"
    for plugin_id, updates in [(EDITOR, {"editor": "cmd"}), (EDITOR, {"workspace_path": "x" * 501}),
                               (MUSIC, {"default_player": "vlc"}), (MUSIC, {"playlist_uri": "x" * 501})]:
        with pytest.raises(HTTPException) as error:
            managed.update(plugin_id, updates=updates)
        assert error.value.status_code == 422
    for plugin_id, field, invalid in [(EDITOR, "workspace_path", str(tmp_path / "missing")),
                                      (MUSIC, "playlist_uri", "spotify:run:anything")]:
        plugin = managed.registry.find(plugin_id)
        previous = plugin.settings.copy()
        for enabled in (True, False):
            managed.update(plugin_id, enabled=enabled)
            with pytest.raises(HTTPException) as error:
                managed.update(plugin_id, updates={field: invalid})
            assert error.value.status_code == 422 and plugin.settings == previous
            assert (plugin.module is not None) == enabled
        managed.update(plugin_id, updates={field: ""})
    for plugin_id, action, params in [(EDITOR, "open-workspace", {"path": 42}),
                                      (MUSIC, "open-playlist", {"uri": True}),
                                      (MUSIC, "play-pause", {"uri": "https://example.com"})]:
        with pytest.raises(DeckPluginError, match="declared schema"):
            registry.execute_action(plugin_id, action, params)


@pytest.mark.parametrize(("platform", "native", "primary"), [("win32", "windows", "ctrl"), ("darwin", "macos", "cmd")])
def test_editor_all_shortcuts(registry, monkeypatch, platform, native, primary):
    module = registry.find(EDITOR).module
    monkeypatch.setattr(module, "sys", SimpleNamespace(platform=platform))
    send, require, audit = Mock(), Mock(), Mock()
    monkeypatch.setattr(desktop_input, "mac_input" if native == "macos" else "windows_input", send)
    monkeypatch.setattr(keyboard_policy, "require_enabled", require)
    monkeypatch.setattr(keyboard_policy, "audit", audit)
    checked = Mock(return_value=True)
    monkeypatch.setattr(desktop_input, "_foreground_matches", checked)
    send.side_effect = lambda *args, **kwargs: kwargs["check_fresh"]()
    for action in ("toggle-terminal", "toggle-sidebar", "command-palette", "quick-open", "split-editor", "run-task",
                   "format-document", "global-search", "toggle-comment"):
        assert registry.execute_action(EDITOR, action) == {"ok": True}
    expected = "Code.exe" if platform == "win32" else "com.microsoft.VSCode"
    assert checked.call_args_list == [call(native, expected)] * 9
    assert [c.args[:2] for c in send.call_args_list if c.args[1] in ("b", "p", "f")] == [
        ([primary], "b"), ([primary, "shift"], "p"), ([primary], "p"), ([primary, "shift"], "b"),
        (["shift", "alt"], "f"), ([primary, "shift"], "f")]
    if platform == "darwin":
        assert [c.kwargs["symbolic_binding"] for c in send.call_args_list if "symbolic_binding" in c.kwargs] == [
            (50, 1 << 18), (42, 1 << 20), (44, 1 << 20)]
        assert require.call_count == audit.call_count == 9
        require.side_effect = RuntimeError("permission denied")
        assert registry.execute_action(EDITOR, "toggle-terminal")["ok"] is False
        assert send.call_count == 9


def test_editor_workspace_launch_and_validation(registry, monkeypatch, tmp_path):
    module = registry.find(EDITOR).module
    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="darwin"))
    run = Mock()
    monkeypatch.setenv("VSCODE_IPC_HOOK_CLI", "other")
    monkeypatch.setenv("VSCODE_DEV", "1")
    monkeypatch.setenv("NODE_OPTIONS", "other")
    monkeypatch.setenv("ELECTRON_RUN_AS_NODE", "1")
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
    assert not {"VSCODE_IPC_HOOK_CLI", "VSCODE_DEV", "NODE_OPTIONS", "ELECTRON_RUN_AS_NODE"} & run.call_args.kwargs["env"].keys()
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
    monkeypatch.setenv("VSCODE_IPC_HOOK_CLI", "other")
    monkeypatch.setenv("VSCODE_DEV", "1")
    monkeypatch.setenv("NODE_OPTIONS", "other")
    monkeypatch.setenv("ELECTRON_RUN_AS_NODE", "1")
    monkeypatch.setattr(module.subprocess, "run", run)
    monkeypatch.delenv("VITALS_DESKTOP_JOB", raising=False)
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000, raising=False)
    assert registry.execute_action(EDITOR, "open-workspace", {"path": str(folder)}) == {"ok": True}
    assert run.call_args.kwargs["creationflags"] == 0x08000000
    assert not {"VSCODE_IPC_HOOK_CLI", "VSCODE_DEV", "NODE_OPTIONS"} & run.call_args.kwargs["env"].keys()
    monkeypatch.setenv("VITALS_DESKTOP_JOB", "1")
    run.reset_mock()
    run.side_effect = PermissionError("breakaway denied")
    assert not registry.execute_action(EDITOR, "open-workspace", {"path": str(folder)})["ok"]
    run.assert_called_once()
    assert run.call_args.kwargs["creationflags"] == 0x09000000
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
    registry.update(MUSIC, True, {"default_player": "spotify", "playlist_uri": "spotify:playlist:37i9dQZF1DXcBWIGoYBM5M"})
    valid = ["spotify:playlist:37i9dQZF1DXcBWIGoYBM5M", "music://playlist/pl.u-Example",
             "https://music.apple.com/us/playlist/a%20name/pl.abc", "http://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=abc"]
    assert registry.execute_action(MUSIC, "open-playlist") == {"ok": True}
    for uri in valid[1:]:
        assert registry.execute_action(MUSIC, "open-playlist", {"uri": uri}) == {"ok": True}
    for uri in ("https://example.com/playlist/pl.abc", "https://music.apple.com/album/pl.example",
                "https://open.spotify.com.evil.com/playlist/37i9dQZF1DXcBWIGoYBM5M", "spotify:playlist:x", "music:run",
                "spotify:track:37i9dQZF1DXcBWIGoYBM5M", "music://playlist/../x", "music://anything/p.abc",
                *("https://music.apple.com/us/playlist/x/pl.abc?q=" + escape for escape in
                  ("%22", "%27", "%5C", "%2522", "%0D", "%2F", "%3f", "%zz", "%ef%bb%bf")),
                "file:///etc/passwd", "javascript:alert(1)", "ftp://example.com", "https://", "https:missing-host",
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
    dispatch.assert_called_once_with("windows", foreground="Spotify.exe", shortcut="alt+shift+b")
    assert module._windows("spotify") == {"player": "Spotify", "status": "playing", "title": "Track", "artist": "Artist"}

    controls.is_shuffle_enabled = False
    assert registry.execute_action(MUSIC, "toggle-shuffle") == {"ok": True}
    dispatch.assert_called_with("windows", foreground="Spotify.exe", shortcut="ctrl+s")
    dispatch.side_effect = desktop_input.ForegroundMismatch
    assert registry.execute_action(MUSIC, "like-track")["ok"] is False
    controls.is_next_enabled = False
    assert registry.execute_action(MUSIC, "next-track")["ok"] is False
    assert dispatch.call_count == 3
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
    dispatch = Mock()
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
        assert run.call_args.kwargs["timeout"] == 5
    registry.update(MUSIC, True, {"default_player": "spotify"})
    assert registry.execute_action(MUSIC, "like-track") == {"ok": True}
    dispatch.assert_called_once_with("macos", foreground="com.spotify.client", shortcut="alt+shift+b")
    assert registry.execute_action(MUSIC, "toggle-shuffle") == {"ok": True}
    assert run.call_args.args[0][-2:] == ["spotify", "toggle-shuffle"]
    assert run.call_args.kwargs["timeout"] == 5
    dispatch.side_effect = desktop_input.ForegroundMismatch
    assert registry.execute_action(MUSIC, "like-track")["ok"] is False
    assert dispatch.call_count == 2
    run.side_effect = subprocess.TimeoutExpired("osascript", 5)
    assert registry.execute_action(MUSIC, "toggle-shuffle")["ok"] is False


def test_mac_extra_auto_probe_and_status(registry, monkeypatch):
    module = registry.find(MUSIC).module
    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="darwin"))
    run = Mock()
    monkeypatch.setattr(module.subprocess, "run", run)
    for status, message in [("unconfirmed", module.UNCONFIRMED), ("unsupported", module.UNSUPPORTED),
                            ("unavailable", module.UNAVAILABLE)]:
        run.reset_mock()
        run.side_effect = [SimpleNamespace(stdout='{"source":"music","status":"playing"}'), SimpleNamespace(stdout=status)]
        assert registry.execute_action(MUSIC, "toggle-shuffle") == {"ok": False, "message": message}
        assert [(c.args[0][4], c.kwargs["timeout"]) for c in run.call_args_list] == [
            (playback.MEDIA_SCRIPT, 3), (module.MAC_EXTRA, 5)]


def test_mac_extra_confirms_one_write_with_a_wall_clock_deadline(registry):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node required for JXA fixture")
    fixture = """
const vm = require("node:vm");
const assert = require("node:assert/strict");
const source = require("node:fs").readFileSync(0, "utf8");
function check(player, property, initial, latency, readMs, expected) {
    let now = 0;
    const writes = [], reads = [];
    const track = {};
    const app = {currentTrack: track};
    const like = property === "favorited" || property === "loved";
    Object.defineProperty(like ? track : app, property, {
        get: () => () => {
            if (!writes.length) return initial;
            reads.push(now);
            now += readMs;
            return now >= latency ? writes[0] : initial;
        },
        set: value => writes.push(value),
    });
    const args = [player, like ? "like-track" : "toggle-shuffle"];
    const status = vm.runInNewContext(source + "run(args)", {
        args, Application: () => app, ObjC: {import() {}},
        $: {NSRunningApplication: {runningApplicationsWithBundleIdentifier: () => ({count: 1})}},
        Date: {now: () => now}, delay(seconds) { now += seconds * 1000; },
    }, {timeout: 1000});
    assert.equal(status, expected);
    assert.deepEqual(writes, expected === "unsupported" ? [] : [like || !initial]);
    if (writes.length) assert.equal(reads[0], 0);
    if (reads.length > 1) assert.equal(reads[1], readMs + 100);
    if (expected === "unconfirmed") assert.ok(now >= 2400 && now <= 2500 + readMs);
    if (expected === "ok") assert.ok(now >= latency && now < latency + 100 + readMs);
}
check("music", "shuffleEnabled", false, 1234, 0, "ok");
check("spotify", "shuffling", true, 508, 0, "ok");
check("music", "favorited", false, 1234, 0, "ok");
check("music", "loved", true, 0, 0, "ok");
check("music", "shuffleEnabled", false, Infinity, 150, "unconfirmed");
check("music", "shuffleEnabled", false, 2600, 2700, "ok");
check("music", "shuffleEnabled", null, Infinity, 0, "unsupported");
"""
    subprocess.run([node, "-e", fixture], input=registry.find(MUSIC).module.MAC_EXTRA, text=True, check=True, timeout=5)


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
    monkeypatch.setattr(module, "scene_now", clock)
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


@pytest.mark.parametrize("editor,expected,other,label", [
    ("code", "Code.exe", "Code - Insiders.exe", "VS Code"),
    ("code-insiders", "Code - Insiders.exe", "Code.exe", "VS Code Insiders"),
    ("cursor", "Cursor.exe", "Code.exe", "Cursor"),
    ("spotify", "Spotify.exe", "Cursor.exe", "Spotify"),
])
def test_windows_foreground_image_checked_inside_lock_through_send(registry, monkeypatch, editor, expected, other, label):
    import psutil

    user = Mock()
    monkeypatch.setattr(desktop_input.c, "WinDLL", Mock(return_value=user), raising=False)
    image = Mock()
    monkeypatch.setattr(psutil, "Process", Mock(return_value=SimpleNamespace(exe=image)))
    user.SendInput.side_effect = lambda count, *args: count

    def identify(window, pid):
        assert desktop_input.INPUT_LOCK.locked()
        pid._obj.value = 42
        return 1

    user.GetWindowThreadProcessId.side_effect = identify
    if editor == "spotify":
        module = registry.find(MUSIC).module
        monkeypatch.setattr(module, "sys", SimpleNamespace(platform="win32"))
        invoke = lambda: module._spotify_shortcut("like-track")
    else:
        module = registry.find(EDITOR).module
        monkeypatch.setattr(module, "sys", SimpleNamespace(platform="win32"))
        registry.update(EDITOR, True, {"editor": editor})
        invoke = lambda: registry.execute_action(EDITOR, "toggle-comment" if editor == "cursor" else "quick-open")

    for windows, process in [([0], expected), ([7], other), ([7, 8], expected)]:
        user.GetForegroundWindow.side_effect = windows
        image.return_value = "C:\\apps\\" + process
        assert invoke() == {"ok": False, "message": "请先切换到 " + label}
        user.SendInput.assert_not_called()
    user.GetForegroundWindow.side_effect = [7, 7]
    image.return_value = "C:\\apps\\" + expected.swapcase()
    assert invoke() == {"ok": True}
    user.SendInput.assert_called_once()


@pytest.mark.parametrize("action,bundle", [("toggle-terminal", "com.todesktop.230313mzl4w4u92"),
                                            ("quick-open", "com.todesktop.230313mzl4w4u92"),
                                            ("like-track", "com.spotify.client")])
def test_mac_focus_change_before_first_event_posts_nothing(registry, monkeypatch, action, bundle):
    workspace, app, quartz = Mock(), Mock(), Mock()
    app.bundleIdentifier.return_value = bundle
    monkeypatch.setitem(sys.modules, "AppKit", SimpleNamespace(NSWorkspace=Mock(sharedWorkspace=lambda: workspace)))
    monkeypatch.setattr(desktop_input.c, "CDLL", Mock(return_value=quartz))
    monkeypatch.setattr(keyboard_policy, "require_enabled", Mock())
    monkeypatch.setattr(keyboard_policy, "audit", Mock())
    spotify = action == "like-track"
    module = registry.find(MUSIC if spotify else EDITOR).module
    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="darwin"))
    registry.update(EDITOR, True, {"editor": "cursor"})

    def invoke():
        return module._spotify_shortcut(action) if spotify else registry.execute_action(EDITOR, action)

    def focused():
        assert desktop_input.INPUT_LOCK.locked()
        assert quartz.CGEventSetFlags.called
        return next(focus)

    workspace.frontmostApplication.side_effect = focused
    for focus in (iter([None]), iter([Mock(bundleIdentifier=lambda: "com.microsoft.VSCode")]), iter([app, Mock()])):
        assert invoke() == {"ok": False, "message": "请先切换到 " + ("Spotify" if spotify else "Cursor")}
        quartz.CGEventPost.assert_not_called()
    focus = iter([app, app])
    assert invoke() == {"ok": True}
    assert quartz.CGEventPost.called


@pytest.mark.skipif(os.name != "nt", reason="Windows drive and junction semantics")
def test_remote_drive_and_junction_rejected_before_resolution(tmp_path, monkeypatch):
    remote = "Z:\\" if tmp_path.anchor.upper() != "Z:\\" else "Y:\\"
    get_type = Mock(side_effect=lambda drive: 4 if drive == remote else 3)
    monkeypatch.setattr(targets.ctypes.windll.kernel32, "GetDriveTypeW", get_type)
    real_lstat = Path.lstat
    visited = []

    def inspect(path):
        visited.append(path)
        if path == tmp_path / "redirect":
            return SimpleNamespace(st_mode=targets.stat.S_IFDIR, st_file_attributes=targets.stat.FILE_ATTRIBUTE_REPARSE_POINT,
                                   st_reparse_tag=targets.stat.IO_REPARSE_TAG_MOUNT_POINT)
        return real_lstat(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "lstat", inspect)
        patch.setattr(Path, "resolve", Mock(side_effect=AssertionError("must not resolve remote target")))
        for raw in (remote + "share", r"\\host\share\folder"):
            with pytest.raises(ValueError):
                targets.workspace_path(raw)
        assert not visited
        for target in ("\\\\?\\" + remote + "folder", r"\\?\UNC\host\share", r"\\host\share"):
            patch.setattr(os, "readlink", Mock(return_value=target))
            with pytest.raises(ValueError):
                targets.workspace_path(str(tmp_path / "redirect" / "child"))
            assert visited[-1] == tmp_path / "redirect"


def test_mac_network_volume_checked_before_descending(tmp_path, monkeypatch):
    mount = tmp_path / "network"
    mount.mkdir()
    checked = []

    def url(path, directory):
        checked.append(Path(path))
        return Mock(resourceValuesForKeys_error_=lambda keys, error: ({"local": Path(path) != mount}, None))

    monkeypatch.setitem(sys.modules, "Foundation", SimpleNamespace(
        NSURL=SimpleNamespace(fileURLWithPath_isDirectory_=url), NSURLVolumeIsLocalKey="local"))
    monkeypatch.setattr(targets, "sys", SimpleNamespace(platform="darwin"))
    with pytest.raises(ValueError, match="local workspace volume"):
        targets.workspace_path(str(mount / "unreachable"))
    assert checked[-1] == mount


@pytest.fixture
def mac_editor(registry, monkeypatch, tmp_path):
    resolve = Path.resolve

    def isolated(path, **kwargs):
        if path.parts[:2] == ("/", "Applications"):
            raise FileNotFoundError()
        return resolve(path, **kwargs)

    monkeypatch.setattr(Path, "resolve", isolated)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return registry.find(EDITOR).module


@pytest.mark.parametrize("editor,identifier,filename", [
    ("code-insiders", "com.microsoft.VSCodeInsiders", "code"),
    ("cursor", "com.todesktop.230313mzl4w4u92", "cursor"),
])
def test_mac_cli_uses_bundle_id_and_checks_path_owner(mac_editor, tmp_path, monkeypatch, editor, identifier, filename):
    module = mac_editor
    app = tmp_path / "Renamed Editor.app"
    cli = app / "Contents/Resources/app/bin" / filename
    cli.parent.mkdir(parents=True)
    cli.touch()
    plist = app / "Contents/Info.plist"
    plist.write_bytes(plistlib.dumps({"CFBundleIdentifier": identifier}))
    lookup = Mock(return_value=str(app) + "\n")
    which = Mock(return_value=None)
    monkeypatch.setattr(module, "javascript", lookup)
    monkeypatch.setattr(shutil, "which", which)
    assert module._mac_cli(editor) == [str(cli.resolve())]
    lookup.assert_called_once_with(module.MAC_APP, identifier, timeout=2)
    assert "URLForApplicationWithBundleIdentifier" in module.MAC_APP

    lookup.return_value = ""
    which.return_value = str(cli)
    assert module._mac_cli(editor) == [str(cli.resolve())]
    which.assert_called_with(editor)
    plist.write_bytes(plistlib.dumps({"CFBundleIdentifier": "com.microsoft.VSCode"}))
    with pytest.raises(FileNotFoundError):
        module._mac_cli(editor)


def test_mac_cli_belongs_to_selected_bundle(mac_editor, tmp_path, monkeypatch):
    module = mac_editor
    monkeypatch.setattr(module, "javascript", Mock(side_effect=subprocess.TimeoutExpired("osascript", 2)))
    bundle = tmp_path / "Applications/Cursor.app/Contents"
    cli = bundle / "Resources/app/bin/cursor"
    cli.parent.mkdir(parents=True)
    cli.touch()
    monkeypatch.setattr(shutil, "which", lambda _: str(tmp_path / "fake"))
    (tmp_path / "fake").touch()
    for identifier in ("com.microsoft.VSCode", "com.todesktop.230313mzl4w4u92"):
        (bundle / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": identifier}))
        if identifier == "com.microsoft.VSCode":
            with pytest.raises(FileNotFoundError):
                module._mac_cli("cursor")
        else:
            assert module._mac_cli("cursor") == [str(cli.resolve())]


def test_stalled_shell_is_bounded_and_cannot_spawn_more_workers(monkeypatch):
    started, release = Event(), Event()
    shell = Mock(side_effect=lambda uri: (started.set(), release.wait(3)))
    monkeypatch.setattr(os, "startfile", shell, raising=False)
    try:
        with pytest.raises(TimeoutError):
            targets.open_windows_playlist("test", timeout=0.01)
        assert started.wait(1)
        with pytest.raises(RuntimeError, match="busy"):
            targets.open_windows_playlist("test")
        shell.assert_called_once()
    finally:
        release.set()
    assert targets._shell_slot.acquire(timeout=1)
    targets._shell_slot.release()


def test_auto_ignores_stopped_but_uses_paused_before_media_keys(registry, monkeypatch):
    module = registry.find(MUSIC).module
    probe, key, send = Mock(), Mock(return_value={"ok": True}), Mock()
    monkeypatch.setattr(module, "_mac_probe", probe)
    monkeypatch.setattr(module, "_mac_media_key", key)
    monkeypatch.setattr(module, "_jxa", send)
    probe.return_value = {"source": "music", "status": "stopped"}
    assert module._mac("auto", "next-track")["ok"]
    key.assert_called_once_with("next-track")
    send.assert_not_called()
    probe.return_value["status"] = "paused"
    assert module._mac("auto", "play-pause")["ok"]
    send.assert_called_once_with(playback.MEDIA_SCRIPT, "playpause", "music")


def test_explicit_transport_only_contacts_requested_player_and_scene_still_compares_both():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node required for JXA fixture")
    fixture = """
const ObjC = {import() {}};
const queried = [];
const $ = {NSRunningApplication: {runningApplicationsWithBundleIdentifier(id) {
    queried.push(id);
    return {count: 1};
}}};
function Application(id) {
    return {playerState: () => id === "com.apple.Music" ? "playing" : "paused",
            running: () => true, playpause: () => {}, nextTrack: () => {}};
}
"""
    checks = """
run(["playpause", "spotify"]);
const spotify = queried.splice(0);
run(["nextTrack", "music"]);
const music = queried.splice(0);
const scene = run(["scene", "spotify", "paused", "", "playing"]);
process.stdout.write(JSON.stringify([spotify, music, queried, scene]));
"""
    out = subprocess.run([node, "-e", fixture + playback.MEDIA_SCRIPT + checks], capture_output=True, check=True, timeout=5)
    assert json.loads(out.stdout) == [["com.spotify.client"], ["com.apple.Music"],
                                      ["com.apple.Music", "com.spotify.client"], "skipped"]


def test_music_long_idle_and_failed_actions_clear_metadata(registry, monkeypatch):
    module = registry.find(MUSIC).module
    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(module, "Thread", Mock())
    monkeypatch.setattr(module, "_read_media", lambda _: {"title": "Old", "status": "playing"})
    clock = Mock(return_value=10)
    assert module.scene_now is scene_clock.scene_now
    monkeypatch.setattr(module, "scene_now", clock)
    cache = module._cache
    cache.refresh("auto", cache.generation)
    clock.return_value += 3600  # The machine slept, without a poll or timer.
    assert module.get_variables() == {} and not module.get_state("is-playing", {})
    module.Thread.assert_called_once()
    for failure in (Mock(return_value={"ok": False}), Mock(side_effect=OSError())):
        cache.refresh("auto", cache.generation)
        assert module.get_variables() == {"track": "Old"}
        monkeypatch.setattr(module, "_mac", failure)
        assert not registry.execute_action(MUSIC, "next-track")["ok"]
        assert module.get_variables() == {}


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Objects")
def test_real_workspace_child_breaks_away_from_callers_job(tmp_path):
    # Assign only an isolated test parent to a new job. The child opens the same job
    # by name, so unrelated jobs (e.g. a CI sandbox) do not affect the assertion.
    child = """
import ctypes as c, os, sys
from pathlib import Path
k = c.WinDLL("kernel32", use_last_error=True)
k.OpenJobObjectW.restype = c.c_void_p
job = k.OpenJobObjectW(4, False, os.environ["TEST_JOB"])
member = c.c_int()
assert job and k.IsProcessInJob(c.c_void_p(-1), c.c_void_p(job), c.byref(member))
Path(sys.argv[1], "member").write_text(str(member.value))
"""
    parent = """
import ctypes as c, os, runpy, subprocess, sys, uuid
from pathlib import Path
plugin = runpy.run_path(sys.argv[1])
k = c.WinDLL("kernel32", use_last_error=True)
k.CreateJobObjectW.restype = c.c_void_p
name = "vitals-test-" + uuid.uuid4().hex
job = c.c_void_p(k.CreateJobObjectW(None, None, name))
class Limits(c.Structure):
    _fields_ = [("process_time", c.c_int64), ("job_time", c.c_int64), ("flags", c.c_ulong),
                ("min_ws", c.c_size_t), ("max_ws", c.c_size_t), ("active", c.c_ulong),
                ("affinity", c.c_size_t), ("priority", c.c_ulong), ("scheduling", c.c_ulong)]
limits = Limits(flags=0x800)  # JOB_OBJECT_LIMIT_BREAKAWAY_OK
if not (job and k.SetInformationJobObject(job, 2, c.byref(limits), c.sizeof(limits))
        and k.AssignProcessToJobObject(job, c.c_void_p(-1))):
    sys.exit(77)
member = c.c_int()
assert k.IsProcessInJob(c.c_void_p(-1), job, c.byref(member)) and member.value
os.environ.update(TEST_JOB=name, VITALS_DESKTOP_JOB="1")
try:
    subprocess.run([sys.executable, "-c", "pass"], creationflags=subprocess.CREATE_BREAKAWAY_FROM_JOB,
                   timeout=5, check=True)
except PermissionError:
    sys.exit(77)
launch = plugin["_open_workspace"]
launch.__globals__["_windows_cli"] = lambda editor: [sys.executable, "-c", sys.argv[3]]
assert launch("windows", {"path": sys.argv[2]})["ok"]
"""
    result = subprocess.run([sys.executable, "-c", parent, str(PLUGINS / EDITOR / "plugin.py"), str(tmp_path), child],
                            capture_output=True, timeout=25)
    if result.returncode == 77:
        pytest.skip("This runner disallows a nested job or breakaway")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "member").read_text() == "0"
