"""Hub and paired-device routing for native display, audio and desktop controls."""

import asyncio
import logging
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query
from pydantic import ValidationError

from . import brightness_windows, controls_windows
from .agents import DEVICE_PATTERN
from .control_models import (
    AppName, AppearanceCommand, AudioSession, Brightness, BrightnessCommand, ControlModel,
    DisplayList, DndCommand, FolderCommand, ReadBrightnessCommand, SessionChange, Sessions, SetBrightness,
)


CAPABILITIES = {
    "brightness_get": "brightness", "brightness": "brightness", "appearance": "appearance_toggle",
    "dnd": "dnd_toggle", "open_folder": "open_folder", "window_topmost": "window_topmost",
    "app_volume": "app_audio", "app_mute": "app_audio",
}
UNAVAILABLE = {
    "brightness": "该设备不支持调节屏幕亮度", "appearance_toggle": "该设备不支持切换系统外观",
    "dnd_toggle": "该设备不支持切换勿扰模式", "open_folder": "该设备不支持打开文件夹",
    "window_topmost": "该设备不支持窗口置顶", "app_audio": "该设备不支持分应用音量",
}
_REMOTE = {
    "brightness_get": ReadBrightnessCommand, "brightness": BrightnessCommand,
    "appearance": AppearanceCommand, "dnd": DndCommand, "open_folder": FolderCommand,
}
Target = Annotated[str, Query(pattern=DEVICE_PATTERN)]
logger = logging.getLogger(__name__)


def windows_state():
    try:
        theme = controls_windows.appearance()
    except OSError:
        theme = None
    return {"appearance": theme, "dnd": None}


def windows_capabilities():
    probes = {
        "brightness": lambda: bool(brightness_windows.brightness()["displays"]),
        "appearance_toggle": controls_windows.appearance_writable,
        "window_topmost": controls_windows.desktop_available,
        "open_folder": lambda: controls_windows.desktop_available() and controls_windows.known_folder("home").is_dir(),
        "app_audio": lambda: controls_windows.app_audio() is not None,
    }
    caps = []
    for name, probe in probes.items():
        try:
            if probe():
                caps.append(name)
        except Exception as error:
            # Optional native devices, permissions or drivers may be absent.
            logger.debug("Native probe unavailable: %s (%s)", name, type(error).__name__)
    return caps


def _local(platform, action, args, folders):
    if platform == "macos" and action in _REMOTE:
        from mac_agent import native_mac
        try:
            return native_mac.execute(action, args.model_dump(), folders=folders)
        except (RuntimeError, ValueError) as error:
            raise HTTPException(409, str(error)) from None
    if platform != "windows":
        if action == "brightness_get":
            return {"displays": []}
        raise HTTPException(409, UNAVAILABLE[CAPABILITIES[action]])
    if action in ("brightness_get", "brightness"):
        return brightness_windows.brightness(args if action == "brightness" else None)
    if action == "appearance":
        return {"value": controls_windows.appearance(args.mode) == "dark"}
    if action == "window_topmost":
        return {"value": controls_windows.topmost()}
    if action == "open_folder":
        controls_windows.open_folder(args.folder, folders)
        return {"effect": "opened"}
    if action == "app_volume":
        return {"value": controls_windows.app_audio(args.app, step=args.step)["percent"]}
    if action == "app_mute":
        return {"value": controls_windows.app_audio(args.app, toggle=True)["muted"]}
    raise HTTPException(409, UNAVAILABLE[CAPABILITIES[action]])


async def _native_call(method, *args, capability, **kwargs):
    try:
        return await asyncio.to_thread(method, *args, **kwargs)
    except HTTPException:
        raise
    except brightness_windows.BrightnessError as error:
        raise HTTPException(409, str(error)) from None
    except Exception as error:
        logger.warning("Native operation unavailable: %s (%s)", capability, type(error).__name__)
        raise HTTPException(409, UNAVAILABLE[capability]) from None


async def execute(engine, action, args, target, *, scene=None):
    platform, remote = engine.target(target)
    cap = CAPABILITIES[action]
    folders = None
    if action == "open_folder" and args.folder.startswith("custom:"):
        settings = await asyncio.to_thread(engine.settings_now)
        entry = engine.configured_entry(action, args, settings)
        if entry is None:
            raise HTTPException(409, "找不到该文件夹")
        folders = {entry.id: str(entry.path)}
    if remote is None and action == "open_folder":
        key = (args.folder, entry.path if folders else None)
        try:
            result = await _native_call(_local, platform, action, args, folders, capability=cap)
        except HTTPException:
            engine.folder_results.appendleft((key, "unavailable"))
            raise
        engine.folder_results.appendleft((key, "available"))
        return result
    if remote is None:
        result = await _native_call(_local, platform, action, args, folders, capability=cap)
    else:
        if action not in _REMOTE or cap not in (remote.get("capabilities") or []):
            if action == "brightness_get":
                return {"displays": []}
            raise HTTPException(409, UNAVAILABLE[cap])
        command = _REMOTE[action](payload=args)
        if scene is not None:
            result = await scene.remote(command)
        elif platform == "macos" and action == "appearance":
            # The agent can spend five seconds starting System Events and ten
            # waiting for the AppleScript. Allow time to deliver its receipt.
            result = await engine.remote(target, command, result_wait=18)
        else:
            result = await engine.remote(target, command)
    if action in ("brightness_get", "brightness"):
        try:
            return DisplayList.model_validate(result).model_dump()
        except ValidationError:
            raise HTTPException(409, "设备返回的显示器信息无效") from None
    if remote is not None:
        return {"value": result} if isinstance(result, bool) else {}
    return result


def native_control_router(engine):
    router = APIRouter(prefix="/api", tags=["native-control"])

    @router.get("/display/brightness", response_model=DisplayList)
    async def list_displays(target: Target = "hub"):
        return await execute(engine, "brightness_get", ControlModel(), target)

    @router.post("/display/brightness", response_model=DisplayList)
    async def change_brightness(change: SetBrightness, target: Target = "hub"):
        action = Brightness(display=change.display, mode="set", value=change.percent)
        return await execute(engine, "brightness", action, target)

    def require_hub(target):
        if target != "hub" or engine.platform != "windows":
            raise HTTPException(409, UNAVAILABLE["app_audio"])

    @router.get("/audio/apps", response_model=Sessions)
    async def list_sessions(target: Target = "hub"):
        require_hub(target)
        return await _native_call(controls_windows.app_audio, capability="app_audio")

    @router.post("/audio/apps/{app}", response_model=AudioSession)
    async def change_session(app: AppName, change: SessionChange, target: Target = "hub"):
        require_hub(target)
        return await _native_call(controls_windows.app_audio, app, capability="app_audio",
                                  **change.model_dump(exclude_none=True))

    return router
