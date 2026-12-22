"""Local desktop media actions and an on-demand, non-blocking metadata cache."""

import asyncio
import json
import os
import subprocess
import sys
from threading import Lock, Thread

from backend.deck_plugin_targets import open_windows_playlist, playlist_uri as _valid_uri
from mac_agent import desktop_input, keyboard_policy
from mac_agent.scene_clock import scene_now


TRANSPORT = {"play-pause": ("toggle", "playpause", 16), "next-track": ("next", "nextTrack", 17),
             "previous-track": ("previous", "previousTrack", 18)}
PLAYER_NAMES = {"spotify": "Spotify", "apple-music": "Apple Music"}
MAC_SOURCES = {"auto": "", "spotify": "spotify", "apple-music": "music"}
MAC_BUNDLES = {"spotify": "com.spotify.client", "music": "com.apple.Music"}
PLAYING_TTL = 5
IDLE_TTL = 15
MAX_AGE = 30
_settings = {"default_player": "auto", "playlist_uri": ""}
_io_lock = Lock()

UNAVAILABLE = "播放器暂不可用，请检查播放器或系统权限。 / Player unavailable. Check the player and system permissions."
UNSUPPORTED = "当前播放器不支持该操作。 / This player does not support this action."
UNCONFIRMED = "指令已发送，但无法确认是否生效。 / Command sent, but the change could not be confirmed."
FOREGROUND = "请先切换到 Spotify"

# Fixed script and positional arguments; no user-entered data becomes script source.
MAC_EXTRA = """
function setAndConfirm(target, property, wanted) {
    target[property] = wanted;
    const deadline = Date.now() + 2500;
    do {
        if (target[property]() === wanted) return "ok";
        if (deadline - Date.now() < 100) break;
        delay(0.1);
    } while (Date.now() < deadline);
    return "unconfirmed";
}

function run(args) {
    ObjC.import("AppKit");
    const bundle = args[0] === "music" ? "com.apple.Music" : "com.spotify.client";
    if (!$.NSRunningApplication.runningApplicationsWithBundleIdentifier(bundle).count) return "unavailable";
    const app = Application(bundle);
    if (args[1] === "toggle-shuffle") {
        const property = args[0] === "music" ? "shuffleEnabled" : "shuffling";
        const enabled = app[property]();
        if (typeof enabled !== "boolean") return "unsupported";
        return setAndConfirm(app, property, !enabled);
    }
    if (args[1] === "like-track" && args[0] === "music") {
        const track = app.currentTrack;
        let property = "favorited";
        let favorite;
        try {
            favorite = track[property]();
        } catch (_) {
            property = "loved";
            favorite = track[property]();
        }
        if (typeof favorite !== "boolean") return "unsupported";
        return setAndConfirm(track, property, true);
    }
    return "unsupported";
}
"""

MAC_MEDIA_KEY = """
function run(args) {
    ObjC.import("AppKit");
    ObjC.import("CoreGraphics");
    const key = Number(args[0]);
    if (![16, 17, 18].includes(key)) return "unsupported";
    for (const flags of [0xA00, 0xB00]) {
        const event = $.NSEvent.otherEventWithTypeLocationModifierFlagsTimestampWindowNumberContextSubtypeData1Data2(
            14, $.NSMakePoint(0, 0), flags, 0, 0, null, 8, (key << 16) | flags, 0
        );
        $.CGEventPost(0, event.CGEvent);
    }
    return "ok";
}
"""


def _result(message=None):
    return {"ok": False, "message": message} if message else {"ok": True}


def _open_playlist(params):
    try:
        uri = _valid_uri(params.get("uri") or _settings["playlist_uri"])
    except ValueError:
        return _result("请填写有效的歌单链接。 / Enter a valid playlist link.")
    if sys.platform == "win32":
        open_windows_playlist(uri)
    else:
        subprocess.run(["/usr/bin/open", uri], shell=False, timeout=5, check=True,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return _result()


def _spotify_shortcut(action_id):
    windows = sys.platform == "win32"
    shortcut = "alt+shift+b" if action_id == "like-track" else ("ctrl+s" if windows else "alt+s")
    try:
        desktop_input.dispatch_input("windows" if windows else "macos", shortcut=shortcut,
                                     foreground="Spotify.exe" if windows else MAC_BUNDLES["spotify"])
    except desktop_input.ForegroundMismatch:
        return _result(FOREGROUND)
    return _result()


async def _windows_session(preferred):
    from backend.media_desktop import WindowsMedia, player_name

    manager = await WindowsMedia().manager_for_desktop()
    current = manager.get_current_session()
    if preferred == "auto" and current is not None:
        return current
    candidates = [session for session in manager.get_sessions()
                  if preferred == "auto" or player_name(session.source_app_user_model_id) == PLAYER_NAMES[preferred]]
    if current in candidates:
        return current
    return next((session for session in candidates if int(session.get_playback_info().playback_status) == 4),
                candidates[0] if candidates else None)


async def _windows_bridge(preferred, action_id):
    # The legacy Windows host may run outside the interactive desktop. Use its existing loopback media bridge.
    import httpx
    from backend.media import MediaAction, MediaBridge

    bridge = MediaBridge()
    async with httpx.AsyncClient(timeout=1.5, trust_env=False) as client:
        state = await bridge.state(client)
        candidates = [session for session in state.get("sessions", [])
                      if preferred == "auto" or session.get("player") == PLAYER_NAMES[preferred]]
        session = next((item for item in candidates if item["session_id"] == state.get("current_session_id")),
                       next((item for item in candidates if item.get("status") == "playing"), candidates[0] if candidates else None))
        if action_id is None:
            return session or {}
        if not session:
            if preferred == "spotify" and action_id in {"like-track", "toggle-shuffle"}:
                return _spotify_shortcut(action_id)
            return _result(UNAVAILABLE)
        if action_id in TRANSPORT:
            await bridge.action(client, MediaAction(session_id=session["session_id"], action=TRANSPORT[action_id][0]))
            return _result()
        if session.get("player") == "Spotify":
            return _spotify_shortcut(action_id)
        return _result(UNSUPPORTED)


async def _windows_operation(preferred, action_id=None):
    from backend.media_desktop import ACTIONS, NATIVE_ERRORS, player_name, track_metadata, wait_native

    try:
        session = await _windows_session(preferred)
        info = session.get_playback_info() if session is not None else None
    except NATIVE_ERRORS:
        session = info = None
    if session is None:
        return await _windows_bridge(preferred, action_id)

    player = player_name(session.source_app_user_model_id)
    if action_id is None:
        status = {4: "playing", 5: "paused"}.get(int(info.playback_status), "stopped")
        try:
            props = await wait_native(session.try_get_media_properties_async(), 0.65)
            (title, artist, _), _ = track_metadata(props, session.source_app_user_model_id)
        except NATIVE_ERRORS:
            title = artist = ""
        return {"player": player, "status": status, "title": title, "artist": artist}
    if action_id in TRANSPORT:
        flag, method = ACTIONS[TRANSPORT[action_id][0]]
        if not getattr(info.controls, flag, False):
            return _result(UNSUPPORTED)
        accepted = await wait_native(getattr(session, method)(), 1.1)
        return _result(None if accepted else UNSUPPORTED)
    if action_id == "toggle-shuffle":
        shuffle = getattr(info, "is_shuffle_active", None)
        if getattr(info.controls, "is_shuffle_enabled", False) and type(shuffle) is bool:
            accepted = await wait_native(session.try_change_shuffle_active_async(not shuffle), 1.1)
            return _result(None if accepted else UNSUPPORTED)
    if player == "Spotify":
        return _spotify_shortcut(action_id)
    return _result(UNSUPPORTED)


def _windows(preferred, action_id=None):
    from backend.media_desktop import media_apartment

    with media_apartment():
        return asyncio.run(_windows_operation(preferred, action_id))


def _jxa(script, *args, timeout=3):
    result = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", script, *args],
                            shell=False, timeout=timeout, check=True, capture_output=True, text=True, encoding="utf-8",
                            stdin=subprocess.DEVNULL, env={**os.environ, "LC_ALL": "en_US.UTF-8"})
    return result.stdout.strip()


def _mac_probe(preferred):
    from mac_agent.playback import MEDIA_SCRIPT

    raw = json.loads(_jxa(MEDIA_SCRIPT, "probe", MAC_SOURCES[preferred]))
    if raw is None:
        return {}
    if not isinstance(raw, dict) or raw.get("source") not in MAC_BUNDLES or raw.get("status") not in {"playing", "paused", "stopped"}:
        raise RuntimeError("Cannot read player")
    return raw


def _mac_media_key(action_id):
    with desktop_input.INPUT_LOCK:
        keyboard_policy.require_enabled()
        keyboard_policy.audit("local", "hub", {"hotkey": "media-" + action_id})
        return _result(None if _jxa(MAC_MEDIA_KEY, str(TRANSPORT[action_id][2])) == "ok" else UNSUPPORTED)


def _mac(preferred, action_id=None):
    from mac_agent.playback import MEDIA_SCRIPT

    if action_id is None:
        # Skip osascript entirely on the common idle path when Objective-C can inspect running apps.
        try:
            from AppKit import NSRunningApplication

            bundles = [MAC_BUNDLES[MAC_SOURCES[preferred]]] if preferred != "auto" else MAC_BUNDLES.values()
            if not any(NSRunningApplication.runningApplicationsWithBundleIdentifier_(bundle) for bundle in bundles):
                return {}
        except ImportError:
            pass
        return _mac_probe(preferred)
    source = MAC_SOURCES[preferred]
    if not source:
        active = _mac_probe(preferred)
        if active.get("status") in {"playing", "paused"}:
            source = active["source"]
    if not source:
        return _mac_media_key(action_id) if action_id in TRANSPORT else _result(UNSUPPORTED)
    if action_id in TRANSPORT:
        _jxa(MEDIA_SCRIPT, TRANSPORT[action_id][1], source)
        return _result()
    if action_id == "like-track" and source == "spotify":
        return _spotify_shortcut(action_id)
    status = _jxa(MAC_EXTRA, source, action_id, timeout=5)
    if status == "unavailable":
        return _result(UNAVAILABLE)
    if status == "unconfirmed":
        return _result(UNCONFIRMED)
    return _result(None if status == "ok" else UNSUPPORTED)


def _read_media(preferred):
    with _io_lock:
        if sys.platform == "win32":
            return _windows(preferred)
        if sys.platform == "darwin":
            return _mac(preferred)
    return {}


class MediaCache:
    def __init__(self):
        self.lock = Lock()
        self.snapshot = {}
        self.expires_at = 0.0
        self.stale_at = 0.0
        self.generation = 0
        self.refreshing = False
        self.closed = False

    def invalidate(self, *, clear=False, close=False):
        with self.lock:
            self.generation += 1
            self.expires_at = 0.0
            if clear:
                self.snapshot = {}
            self.closed = close

    def read(self, preferred):
        with self.lock:
            now = scene_now()
            if now >= self.stale_at:
                self.snapshot = {}
            if not self.closed and not self.refreshing and now >= self.expires_at:
                self.refreshing = True
                try:
                    Thread(target=self.refresh, args=(preferred, self.generation), daemon=True).start()
                except RuntimeError:
                    self.refreshing = False
                    self.expires_at = scene_now() + IDLE_TTL
            return self.snapshot.copy()

    def refresh(self, preferred, generation):
        try:
            raw = _read_media(preferred)
            snapshot = {"status": raw.get("status")}
            for key, source in (("track", "title"), ("artist", "artist"), ("player", "player")):
                value = raw.get(source)
                if isinstance(value, str) and value:
                    snapshot[key] = value[:300].encode("utf-8", errors="replace").decode("utf-8")
        except Exception:
            # Native player and Automation errors must not escape a daemon or a Deck poll.
            snapshot = {}
        with self.lock:
            if not self.closed and generation == self.generation:
                self.snapshot = snapshot
                now = scene_now()
                self.stale_at = now + MAX_AGE
                self.expires_at = now + (PLAYING_TTL if snapshot.get("status") == "playing" else IDLE_TTL)
            self.refreshing = False


_cache = MediaCache()


def configure(settings):
    global _settings
    _settings = {"default_player": settings.get("default_player", "auto"), "playlist_uri": settings.get("playlist_uri", "")}
    _cache.invalidate(clear=True)


def shutdown():
    _cache.invalidate(clear=True, close=True)


def execute_action(action_id, params):
    if sys.platform not in {"win32", "darwin"}:
        return _result("仅支持 Windows 和 macOS。 / Supported on Windows and macOS.")
    try:
        if action_id == "open-playlist":
            result = _open_playlist(params)
        else:
            with _io_lock:
                operation = _windows if sys.platform == "win32" else _mac
                result = operation(_settings["default_player"], action_id)
    except Exception:
        # OS/player APIs can fail for missing players, permissions, or expired sessions.
        result = _result(UNAVAILABLE)
    _cache.invalidate(clear=not result["ok"])
    return result


def get_state(feedback_id, params):
    return _cache.read(_settings["default_player"]).get("status") == "playing"


def get_variables():
    snapshot = _cache.read(_settings["default_player"])
    return {key: snapshot[key] for key in ("track", "artist", "player") if key in snapshot}
