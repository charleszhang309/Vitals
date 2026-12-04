"""Live observations and conditional writes for Deck scene transitions."""

from subprocess import TimeoutExpired

from . import macos, playback
from .core_audio import AUDIO_DEVICE_CHANGED, PARTIAL_AUDIO_WRITE
from .scene_clock import SceneCommandRejected, script_budget

AUDIO_FIELDS = {"percent", "muted", "input_muted", "input_percent"}


def audio_level(field, value):
    if isinstance(value, dict):
        return all(value.values()) if field.endswith("muted") else round(sum(value.values()) / len(value))
    return value


def _media_reading(current):
    raw = current.raw
    return {"identity": raw["source"] + "/" + (raw.get("identity") or ""), "value": raw["status"]}


def read(field):
    if field == "media":
        current = playback.read_playback(allow_unidentified=True)
        if isinstance(current, playback.ReadFailed):
            raise ValueError("未能读取当前播放状态")
        return _media_reading(current) if isinstance(current, playback.ActiveTrack) else None
    if field not in AUDIO_FIELDS:
        raise ValueError("场景控制参数无效")
    return macos.core_audio().scene_audio(field)


def write(params, *, check_fresh=None):
    if set(params) != {"field", "expected", "value"}:
        raise ValueError("场景控制参数无效")
    field, expected, value = (params[key] for key in ("field", "expected", "value"))
    if field == "media":
        if value not in ("playing", "paused"):
            raise ValueError("无效的播放状态")
        player, track = expected["identity"].split("/", 1)
        try:
            observed = playback.javascript(playback.MEDIA_SCRIPT, "scene", player, expected["value"], track, value,
                                           *script_budget(check_fresh), timeout=5).strip()
        except (TimeoutExpired, playback.NativeCommandError) as error:
            stderr = error.stderr or ""
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", errors="replace")
            if playback.SCENE_MEDIA_DISPATCHED in stderr:
                raise SceneCommandRejected("unconfirmed") from None
            raise
        if observed in ("expired", "unconfirmed"):
            raise SceneCommandRejected(observed)
        if observed == "skipped":
            return False
        if observed not in ("playing", "paused"):
            raise ValueError("播放器未确认场景动作")
        return {"identity": expected["identity"], "value": observed}
    if field not in AUDIO_FIELDS:
        raise ValueError("场景控制参数无效")
    def valid(level):
        return type(level) is bool if field.endswith("muted") else type(level) is int and 0 <= level <= 100

    if not (all(valid(level) for level in value.values()) if isinstance(value, dict) else valid(value)):
        raise ValueError("场景音频参数无效")
    return macos.core_audio().scene_audio(field, expected=expected, value=value, check_fresh=check_fresh) or False
