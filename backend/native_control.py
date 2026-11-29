import asyncio
import subprocess
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query
from pydantic import ValidationError

from .agents import DEVICE_PATTERN
from .control_models import (
    AppName, AppearanceCommand, AudioSession, Brightness, BrightnessCommand, DisplayList, DndCommand,
    FolderCommand, ReadBrightnessCommand, SessionChange, Sessions, SetBrightness,
)

Target = Annotated[str, Query(pattern=DEVICE_PATTERN)]
MAC_COMMANDS = {
    "brightness": BrightnessCommand, "appearance": AppearanceCommand, "dnd": DndCommand,
    "open_folder": FolderCommand,
}
BRIGHTNESS_UNAVAILABLE = "该设备不支持调节屏幕亮度"


async def mac_local(action, payload, *, folders=None):
    from mac_agent.native_mac import execute

    try:
        return await asyncio.to_thread(execute, action, payload, folders=folders)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        raise HTTPException(409, str(error)) from None


async def execute(engine, action, args, target):
    platform, snapshot = engine.target(target)
    command = MAC_COMMANDS.get(action)
    if platform != "macos" or command is None:
        raise HTTPException(409, "此设备不支持该操作")
    folders = None
    if action == "open_folder" and args.folder.startswith("custom:"):
        folders = await asyncio.to_thread(lambda: {item.id: str(item.path) for item in engine.settings_now().deck.folders})
        if args.folder.removeprefix("custom:") not in folders:
            raise HTTPException(409, "找不到该文件夹")
    if snapshot is None:
        return await mac_local(action, args.model_dump(), folders=folders)
    result = await engine.remote(target, command(payload=args))
    if action == "brightness":
        try:
            return DisplayList.model_validate(result).model_dump()
        except ValidationError:
            raise HTTPException(409, "设备返回的显示器信息无效") from None
    return {"value": result} if type(result) is bool else {}


def native_control_router(engine):
    router = APIRouter(prefix="/api", tags=["native-control"])

    @router.get("/display/brightness", response_model=DisplayList)
    async def list_displays(target: Target = "hub"):
        if target == "hub" and engine.platform != "macos":
            return {"displays": []}
        platform, snapshot = engine.target(target)
        if platform != "macos" or (snapshot is not None and "brightness" not in snapshot.get("capabilities", [])):
            return {"displays": []}
        if snapshot is None:
            return await mac_local("brightness_get", {})
        return await engine.remote(target, ReadBrightnessCommand())

    @router.post("/display/brightness", response_model=DisplayList)
    async def change_brightness(change: SetBrightness, target: Target = "hub"):
        if target == "hub" and engine.platform != "macos":
            raise HTTPException(409, BRIGHTNESS_UNAVAILABLE)
        platform, snapshot = engine.target(target)
        if platform != "macos":
            raise HTTPException(409, BRIGHTNESS_UNAVAILABLE)
        args = Brightness(display=change.display, mode="set", value=change.percent)
        if snapshot is None:
            return await mac_local("brightness", args.model_dump())
        return await engine.remote(target, BrightnessCommand(payload=args))

    @router.get("/audio/apps", response_model=Sessions)
    async def list_sessions(target: Target = "hub"):
        raise HTTPException(409, "该设备不支持分应用音量")

    @router.post("/audio/apps/{app}", response_model=AudioSession)
    async def change_session(app: AppName, change: SessionChange, target: Target = "hub"):
        raise HTTPException(409, "该设备不支持分应用音量")

    return router
