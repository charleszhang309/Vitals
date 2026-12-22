"""Read the active desktop player and cache its resized artwork."""

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
import json
import logging
from math import isfinite
import os
from pathlib import Path
import subprocess
from subprocess import Popen
from tempfile import TemporaryDirectory
from threading import Lock, Timer
from time import monotonic
from urllib.parse import urlsplit

import httpx

from .native import OSASCRIPT, NativeCommandError, apple, javascript, osascript_per_minute
from .scene_clock import JXA_EXPIRY

logger = logging.getLogger(__name__)
MEDIA_ACTIONS = {"media_play_pause": "playpause", "media_next": "nextTrack", "media_previous": "previousTrack"}
SCENE_MEDIA_DISPATCHED = "vitals-scene-media-dispatched"
MAX_SOURCE_BYTES = 10 * 1024 * 1024
MEDIA_HOLD_SECONDS = 30
MEDIA_RETRY_SECONDS = 5
SPOTIFY_ARTWORK_HOSTS = {"i.scdn.co", "mosaic.scdn.co", "image-cdn-ak.spotifycdn.com", "image-cdn-fa.spotifycdn.com"}
MEDIA_SCRIPT = JXA_EXPIRY + f'const sceneMediaDispatched = "{SCENE_MEDIA_DISPATCHED}";\n' + """
function read(getter, fallback) {
    try { return getter() ?? fallback; } catch (_) { return fallback; }
}
function reason(err, fallback) {
    return err.errorNumber === -1743 || /-1743|not authorized|not permitted/i.test(String(err))
        ? "permission_denied" : fallback;
}
function run(args) {
    const sceneWrite = args[0] === "scene";
    const probe = args[0] === "probe";
    const transport = ["play", "pause", "playpause", "nextTrack", "previousTrack"].includes(args[0]);
    const expired = expiry(args[0] === "seek" ? [] : args.slice(sceneWrite ? 5 : 3));
    if (expired()) return "expired";
    ObjC.import("AppKit");
    let failure = null;
    let fallback = "none";
    const players = [
        ["com.apple.Music", "Apple Music", "music"],
        ["com.spotify.client", "Spotify", "spotify"]
    ].flatMap(([id, player, source]) => {
        if ((probe || transport) && args[1] && args[1] !== source) return [];
        if (!$.NSRunningApplication.runningApplicationsWithBundleIdentifier(id).count) return [];
        try {
            // osascript writes console messages to stderr. Only mark the player, never its metadata.
            if (probe && !args[1]) console.log("vitals-retry-" + (source === "music" ? "spotify" : fallback));
            const app = Application(id);
            const status = app.playerState();
            if (!["playing", "paused", "stopped"].includes(status)) throw Error("Unknown state");
            if (source === "music" && status !== "stopped") fallback = "music";
            return [{app, player, source, status}];
        } catch (err) {
            failure = reason(err, "script_error");
            return [];
        }
    });
    // Only ordinary controls use the displayed source as a tie breaker.
    // Explicit scene/seek targets and the live playing-before-paused order stay authoritative.
    const preferred = !probe && !args[1] && players.find(p => p.source === args[2]);
    const best = state => preferred && preferred.status === state ? preferred : players.find(p => p.status === state);
    const target = args[1] ? players.find(p => p.source === args[1]) :
        best("playing") || best("paused") || best("stopped");
    const sceneRead = args[0] === "scene_read";
    if (args.length && !sceneRead && !probe) {
        if (!target || !target.app.running()) {
            if (args[0] === "scene" && !failure) return "skipped";
            throw new Error("Music / Spotify is not available");
        }
        if (!sceneWrite && expired()) return "expired";
        switch (args[0]) {
            case "scene": {
                const [expected, identity, action] = args.slice(2, 5);
                const {app, source} = target;
                const trackId = () => source === "music" ? app.currentTrack.persistentID() : app.currentTrack.id();
                const active = players.find(p => p.status === "playing") || players.find(p => p.status === "paused");
                if (active !== target) return "skipped";
                if (identity && read(trackId, "") !== identity) return "skipped";
                if (app.playerState() !== expected) return "skipped";
                if (expired()) return "expired";
                if (action === "playing") app.play();
                else if (action === "paused") app.pause();
                else throw new Error("Unknown scene media action");
                console.log(sceneMediaDispatched);
                const uptime = () => Number($.NSProcessInfo.processInfo.systemUptime) * 1000;
                const until = uptime() + 2000;
                while (!expired() && uptime() < until) {
                    try {
                        const observed = app.playerState();
                        if (expired() || uptime() >= until) break;
                        const currentId = identity ? trackId() : "";
                        if (expired() || uptime() >= until) break;
                        if (currentId && currentId !== identity) return "skipped";
                        if (currentId === identity && observed === action) return observed;
                    } catch (error) {
                        if (reason(error, "script_error") === "permission_denied") break;
                    }
                    const left = until - uptime();
                    const sleepMs = Math.min(100, left, expired.remaining());
                    if (sleepMs > 0) $.NSThread.sleepForTimeInterval(sleepMs / 1000);
                }
                return "unconfirmed";
            }
            case "play": target.app.play(); break;
            case "pause": target.app.pause(); break;
            case "playpause": target.app.playpause(); break;
            case "seek": {
                const position = Number(args[2]);
                if (!Number.isFinite(position) || position < 0) throw new Error("Invalid position");
                const id = read(() => target.source === "music" ? target.app.currentTrack.persistentID() : target.app.currentTrack.id(), "");
                if (!args[3] || id !== args[3]) return "track_changed";
                target.app.playerPosition = position;
                break;
            }
            case "nextTrack": target.app.nextTrack(); break;
            case "previousTrack": target.app.previousTrack(); break;
            default: throw new Error("Unknown media action");
        }
        return;
    }
    if (failure && (!target || target.status === "stopped" || (sceneRead && target.status !== "playing"))) {
        return JSON.stringify({failure});
    }
    if (!target) return "null";
    if (sceneRead || target.status === "stopped") {
        const {app, player, source, status} = target;
        const result = {player, source, status};
        if (sceneRead) {
            const track = app.currentTrack;
            result.identity = read(() => source === "music" ? track.persistentID() : track.id(), "");
        }
        return JSON.stringify(result);
    }
    let incomplete = null;
    for (const {app, player, source, status} of players) {
        if (status !== target.status) continue;
        if (probe && !args[1]) console.log("vitals-metadata-" + source);
        const result = {player, source, status};
        let metadataFailure = null;
        const metadata = getter => {
            try { return getter() ?? ""; } catch (err) {
                metadataFailure ??= reason(err, "incomplete_metadata");
                return "";
            }
        };
        const track = metadata(() => app.currentTrack);
        result.title = metadata(() => track.name());
        result.artist = metadata(() => track.artist());
        if (metadataFailure && status === "playing") {
            incomplete ??= {failure: metadataFailure};
            continue;
        }
        if (metadataFailure) result.failure = metadataFailure;
        result.album = read(() => track.album(), "");
        result.identity = read(() => source === "music" ? track.persistentID() : track.id(), "");
        if (!result.title.trim() && !result.artist.trim() && !(status === "paused" && result.identity)) {
            incomplete ??= result;
            continue;
        }
        result.position = read(() => app.playerPosition(), null);
        result.duration = read(() => track.duration(), null);
        if (!result.title.trim() && !result.artist.trim()) {
            const peer = players.find(p => p.source !== source && p.status === status);
            if (source !== "music" || !peer) return JSON.stringify(result);
            // A known cache miss can use the peer in this process. Let Python verify any possible hit first.
            if (probe && args.length > 2 && (!args[2] || args[2] === result.identity)) {
                return JSON.stringify({...result, peer: peer.source});
            }
            incomplete = result;
            continue;
        }
        if (source === "spotify") result.artwork_url = read(() => track.artworkUrl(), "");
        return JSON.stringify(result);
    }
    return JSON.stringify(incomplete);
}
"""
MUSIC_ARTWORK = """
on run argv
    if application id "com.apple.Music" is not running then return
    tell application id "com.apple.Music"
        set theTrack to current track
        if persistent ID of theTrack is not item 1 of argv then return
        if (count of artworks of theTrack) is 0 then return
        set coverData to raw data of artwork 1 of theTrack
        if coverData is missing value then return
        if persistent ID of current track is not item 1 of argv then return
    end tell
    set handle to open for access (POSIX file (item 2 of argv)) with write permission
    try
        write coverData to handle
        close access handle
    on error messageText number errorNumber
        close access handle
        error messageText number errorNumber
    end try
end run
"""


def seconds(value, *, scale=1):
    return round(value / scale, 3) if type(value) in (int, float) and isfinite(value) and value >= 0 else None


def normalize_track(raw):
    track = {key: (raw.get(key) or "")[:300] for key in ("title", "artist", "album")}
    identity = raw.get("identity") or [track["title"], track["artist"], track["album"], raw.get("duration")]
    track["track_id"] = None
    if raw.get("identity") or track["title"].strip():
        track["track_id"] = sha256(json.dumps([raw["source"], identity]).encode()).hexdigest()
    duration = seconds(raw.get("duration"), scale=1000 if raw["source"] == "spotify" else 1)
    position = seconds(raw.get("position"))
    if position is not None and duration:
        position = min(position, duration)
    track.update(player=raw["player"], position_seconds=position, duration_seconds=duration,
                 status=raw["status"] if raw["status"] in {"playing", "paused", "stopped"} else "unknown",
                 updated_at=datetime.now(timezone.utc).isoformat(), artwork_version=None)
    return track


@dataclass(frozen=True)
class ActiveTrack:
    track: dict
    raw: dict


@dataclass(frozen=True)
class ConfirmedStopped:
    pass


@dataclass(frozen=True)
class ReadFailed:
    reason: str
    paused: dict | None = None


def _dual_player_read(deadline, *cache_args):
    if logger.isEnabledFor(logging.DEBUG):
        osascript_per_minute(invocation=True)
    with Popen([OSASCRIPT, "-l", "JavaScript", "-e", MEDIA_SCRIPT, "probe", *cache_args],
               stdout=subprocess.PIPE, stderr=subprocess.PIPE,
               env={**os.environ, "LC_ALL": "en_US.UTF-8"}) as process:
        try:
            try:
                output, errors = process.communicate(timeout=1.5)
            except subprocess.TimeoutExpired as exc:
                # Resume the same metadata getters instead of restarting the script.
                if b"vitals-metadata-" not in (exc.stderr or b""):
                    raise
                output, errors = process.communicate(timeout=deadline - monotonic())
        finally:
            if process.returncode is None:
                process.kill()
        if process.returncode:
            raise NativeCommandError("osascript", process.returncode, errors.decode("utf-8", errors="replace"))
        return json.loads(output)


def _probe_players(deadline, *cache_args):
    try:
        return _dual_player_read(deadline, *cache_args)
    except subprocess.TimeoutExpired as exc:
        stderr = (exc.stderr or b"").decode("utf-8", errors="replace")
        other = stderr.rpartition("vitals-retry-")[2].strip()
        remaining = deadline - monotonic()
        if other not in ("music", "spotify") or remaining <= 0:
            raise
        raw = json.loads(javascript(MEDIA_SCRIPT, "probe", other, timeout=remaining))
        # A stopped or missing peer cannot confirm that the stalled player stopped.
        if (raw or {}).get("status") not in ("playing", "paused"):
            raise
        return raw


def read_playback(*, allow_unidentified=False, dual_player=False, current=None, music_identity=None):
    try:
        if allow_unidentified:
            raw = json.loads(javascript(MEDIA_SCRIPT, "scene_read"))
        else:
            # An empty ID rules out Music. With only a normalized cache (None), defer to the track hash.
            cache_args = ("", music_identity or "") if current and music_identity != "" else ()
            deadline = monotonic() + 3
            if dual_player:
                raw = _probe_players(deadline, *cache_args)
            else:
                args = ("probe", *cache_args) if cache_args else ()
                raw = json.loads(javascript(MEDIA_SCRIPT, *args))
            if current and raw and raw.get("peer"):
                pause = normalize_track(raw)
                if MediaHold._complete_pause(pause, current()) is not None:
                    return ReadFailed(raw.get("failure") or "incomplete_metadata", pause)
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return ReadFailed("timeout")
                peer = json.loads(javascript(MEDIA_SCRIPT, "probe", raw["peer"], timeout=remaining))
                if peer and peer.get("status") in ("paused", "playing"):
                    raw = peer
        failure = raw.get("failure") if isinstance(raw, dict) else None
        if (failure in ("script_error", "permission_denied", "incomplete_metadata")
                and raw.get("status") != "paused"):
            return ReadFailed(failure)
        if raw is None or raw["status"] == "stopped":
            return ConfirmedStopped()
        if raw["status"] not in ("playing", "paused"):
            return ReadFailed("script_error")
        track = normalize_track(raw)
        if not allow_unidentified and not (track["title"].strip() or track["artist"].strip()):
            return ReadFailed(failure or "incomplete_metadata", track if track["status"] == "paused" else None)
        return ActiveTrack(track, raw)
    except subprocess.TimeoutExpired:
        return ReadFailed("timeout")
    except NativeCommandError as exc:
        denied = any(token in exc.stderr.lower() for token in ("-1743", "not authorized", "not permitted"))
        return ReadFailed("permission_denied" if denied else "script_error")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return ReadFailed("script_error")


class MediaHold:
    def __init__(self):
        self.track = None
        self.music_identity = None
        self.sampled_at = 0
        self.uncertain_since = None
        self.stops = 0

    def _clear(self, reason):
        if self.track is not None:
            logger.debug("Playback cache cleared reason=%s", reason)
        self.track = self.uncertain_since = None
        self.music_identity = None
        self.stops = 0

    def current(self, now):
        if self.track and self.uncertain_since is not None and now - self.uncertain_since > MEDIA_HOLD_SECONDS:
            self._clear("expired")
        if not self.track or self.track["status"] != "playing" or self.track["position_seconds"] is None:
            return self.track
        position = self.track["position_seconds"] + now - self.sampled_at
        duration = self.track["duration_seconds"]
        return {**self.track, "position_seconds": round(min(position, duration) if duration else position, 3),
                "updated_at": datetime.now(timezone.utc).isoformat()}

    @staticmethod
    def _complete_pause(track, previous):
        if (not previous or not track["track_id"] or track["track_id"] != previous["track_id"]
                or track["player"] != previous["player"]):
            return None
        completed = track.copy()
        for key in ("title", "artist", "album"):
            if not track[key].strip():
                completed[key] = previous[key]
        for key in ("position_seconds", "duration_seconds", "artwork_version"):
            if track[key] is None:
                completed[key] = previous[key]
        if completed["position_seconds"] is not None and completed["duration_seconds"] is not None:
            completed["position_seconds"] = min(completed["position_seconds"], completed["duration_seconds"])
        return completed

    def apply(self, result, now, duration_ms):
        previous = self.current(now)
        outcome = result.reason if isinstance(result, ReadFailed) else type(result).__name__
        logger.debug("Playback read %s duration_ms=%d", outcome, duration_ms)
        if isinstance(result, ActiveTrack):
            track = result.track
            # Keep the native ID local, separate from the published track.
            self.music_identity = result.raw.get("identity") if track.get("player") == "Apple Music" else ""
            if track["status"] == "paused":
                track = self._complete_pause(track, previous) or track
        elif isinstance(result, ReadFailed) and result.paused is not None:
            track = self._complete_pause(result.paused, previous)
            if track is None:
                self._clear("unverified_pause")
                return None
        else:
            if self.uncertain_since is None:
                if isinstance(result, ReadFailed):
                    logger.info("Playback read failed reason=%s duration_ms=%d", result.reason, duration_ms)
                self.uncertain_since = now
            self.stops = self.stops + 1 if isinstance(result, ConfirmedStopped) else 0
            if self.stops >= 2:
                self._clear("confirmed_stopped")
            return self.current(now)
        self.track, self.sampled_at = track, now
        self.uncertain_since = None
        self.stops = 0
        return self.current(now)


def spotify_artwork(url):
    destination = urlsplit(url)
    if (destination.scheme != "https" or destination.hostname not in SPOTIFY_ARTWORK_HOSTS
            or destination.username is not None or destination.port not in (None, 443)):
        return None
    # The player's URL is a separate origin. Nothing from the Vitals session is sent.
    with httpx.stream("GET", url, timeout=2, trust_env=False) as response:
        response.raise_for_status()
        data = bytearray()
        for chunk in response.iter_bytes():
            data.extend(chunk)
            if len(data) > MAX_SOURCE_BYTES:
                return None
        return bytes(data)


def extract_artwork(raw, allow_download):
    from PIL import Image

    if raw["source"] == "music" and raw.get("identity"):
        with TemporaryDirectory(prefix="vitals-cover-") as directory:
            target = Path(directory) / "cover"
            apple(MUSIC_ARTWORK, raw["identity"], str(target))
            if not target.is_file() or target.stat().st_size > MAX_SOURCE_BYTES:
                return None
            data = target.read_bytes()
    elif allow_download and raw.get("artwork_url"):
        data = spotify_artwork(raw["artwork_url"])
    else:
        return None
    if not data:
        return None

    with Image.open(BytesIO(data)) as image:
        if image.width * image.height > 20_000_000:
            return None
        image.thumbnail((512, 512), Image.Resampling.LANCZOS)
        buffer = BytesIO()
        image.convert("RGB").save(buffer, "JPEG", quality=82, optimize=True)
        return buffer.getvalue()


class Playback:
    def __init__(self, *, allow_download=True):
        self.allow_download = allow_download
        self.track_id = self.artwork_version = self.artwork = None
        self.hold = MediaHold()
        self.lock = Lock()
        self.hold_lock = Lock()
        self.observing = False
        self.next_read = 0
        self._retry = None
        self.submit_retry = None

    def current(self):
        with self.hold_lock:
            return self.hold.current(monotonic())

    def sample(self, *, force=False):
        # A regular hardware sample can reuse the cache while a refresh is in flight.
        if not self.lock.acquire(blocking=force):
            return self.current()
        try:
            start = monotonic()
            if self.observing and not force and start < self.next_read:
                return self.current()
            return self._sample(start)
        finally:
            self.lock.release()

    def _sample(self, start):
        if self._retry is not None:
            self._retry.cancel()
            self._retry = None
        result = self._read()
        now = monotonic()
        if isinstance(result, ActiveTrack):
            self._artwork(result.track, result.raw)
        with self.hold_lock:
            media = self.hold.apply(result, now, (now - start) * 1000)
            uncertain_since = self.hold.uncertain_since
        self.next_read = now + (15 if media and media["status"] == "playing" else 60)
        retry_at = now + MEDIA_RETRY_SECONDS
        if media and uncertain_since is not None and retry_at < uncertain_since + MEDIA_HOLD_SECONDS:
            self.next_read = retry_at
            self._schedule_retry()
        return media

    def _schedule_retry(self):
        # Idle heartbeats only publish the cache, so a pending read needs its own wakeup.
        def retry():
            with self.lock:
                if self._retry is timer:
                    self._sample(monotonic())

        def trigger():
            if self.submit_retry is None:
                retry()
            else:
                self.submit_retry(retry)

        timer = Timer(MEDIA_RETRY_SECONDS, trigger)
        timer.daemon = True
        self._retry = timer
        timer.start()

    def _read(self):
        # Cocoa reports running applications without sending Apple Events or launching a player.
        try:
            from AppKit import NSRunningApplication
            running = sum(bool(NSRunningApplication.runningApplicationsWithBundleIdentifier_(bundle))
                          for bundle in ("com.apple.Music", "com.spotify.client"))
        except Exception:
            # The running-app shortcut is optional. Let JXA determine the authoritative state.
            running = 1
        if not running:
            return ConfirmedStopped()
        with self.hold_lock:
            music_identity = self.hold.music_identity if self.hold.track else ""
        return read_playback(dual_player=running == 2, current=self.current, music_identity=music_identity)

    def _artwork(self, track, raw):
        if track["track_id"] != self.track_id:
            self.track_id = track["track_id"]
            artwork = version = None
            if self.track_id:
                try:
                    artwork = extract_artwork(raw, self.allow_download)
                    if artwork:
                        version = sha256(self.track_id.encode() + artwork).hexdigest()
                except Exception as error:
                    # Optional decoders and URL parsers can raise outside their documented error families.
                    logger.debug("Media artwork unavailable (%s)", type(error).__name__)
            with self.hold_lock:
                self.artwork_version, self.artwork = version, artwork
        track["artwork_version"] = self.artwork_version

    def bytes_for(self, version):
        with self.hold_lock:
            return self.artwork if version is not None and version == self.artwork_version else None
