"""Native-control contracts. Unsupported adapters are deliberately absent from capabilities."""
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query

from .agents import DEVICE_PATTERN
from .control_models import AppName, AudioSession, DisplayList, SessionChange, Sessions, SetBrightness

Target = Annotated[str, Query(pattern=DEVICE_PATTERN)]


async def execute(engine, action, args, target):
    raise HTTPException(409, "此设备不支持该操作")


def native_control_router(engine):
    router = APIRouter(prefix="/api", tags=["native-control"])

    @router.get("/display/brightness", response_model=DisplayList)
    async def list_displays(target: Target = "hub"):
        return {"displays": []}

    @router.post("/display/brightness", response_model=DisplayList)
    async def change_brightness(change: SetBrightness, target: Target = "hub"):
        raise HTTPException(409, "该设备不支持调节屏幕亮度")

    @router.get("/audio/apps", response_model=Sessions)
    async def list_sessions(target: Target = "hub"):
        raise HTTPException(409, "该设备不支持分应用音量")

    @router.post("/audio/apps/{app}", response_model=AudioSession)
    async def change_session(app: AppName, change: SessionChange, target: Target = "hub"):
        raise HTTPException(409, "该设备不支持分应用音量")

    return router
