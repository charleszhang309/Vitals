"""App inventory and battery contracts before platform adapters are attached."""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from .agents import DEVICE_PATTERN, DeviceId
from .inventory_models import AppID, Apps, Peripherals

Target = Annotated[str, Query(pattern=DEVICE_PATTERN)]


def inventory_router(inventory, authenticate):
    router = APIRouter(tags=["inventory"])

    @router.get("/api/apps", response_model=Apps)
    async def apps(target: Target = "hub", refresh: bool = False):
        raise HTTPException(409, "该设备不支持应用列表")

    @router.get("/api/apps/icon", response_class=Response)
    async def icon(id: AppID, target: Target = "hub"):
        raise HTTPException(404, "该应用没有图标")

    @router.get("/api/peripherals", response_model=Peripherals)
    async def peripherals(target: Target = "hub"):
        raise HTTPException(409, "该设备不支持外设电量")

    @router.post("/api/agents/{device_id}/apps/{cmd_id}", status_code=204, dependencies=[Depends(authenticate)])
    async def upload(device_id: DeviceId, cmd_id: UUID, request: Request):
        raise HTTPException(404, "应用同步请求已失效")

    return router
