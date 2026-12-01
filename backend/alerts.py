"""Alert history and live rule settings for the Hub."""

import asyncio
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import Field
from starlette.concurrency import run_in_threadpool

from .config import AlertConfig, Settings, save_alert_settings
from .scratchpad import Scratchpad


class AlertSettingsPatch(AlertConfig):
    cpu_temperature_c: float = Field(default=90, strict=True, ge=40, le=110)
    gpu_temperature_c: float = Field(default=90, strict=True, ge=40, le=110)
    temperature_seconds: float = Field(default=30, strict=True, ge=0, le=3600)
    disk_free_gib: float = Field(default=15, strict=True, ge=1, le=2000)
    peripheral_battery_percent: float = Field(default=20, strict=True, ge=5, le=50)
    cooldown_seconds: float = Field(default=1800, strict=True, ge=60, le=86400)


class AlertSettingsView(AlertConfig):
    push_configured: bool


def alerts_router(store: Scratchpad, settings: Settings, config_path: Path | None) -> APIRouter:
    router = APIRouter(prefix="/api/alerts", tags=["alerts"])
    write_lock = asyncio.Lock()

    def view():
        return AlertSettingsView(**settings.alerts.model_dump(), push_configured=settings.webhook.kind != "disabled")

    @router.get("/settings")
    async def get_settings(response: Response) -> AlertSettingsView:
        response.headers["Cache-Control"] = "no-store"
        return view()

    @router.patch("/settings")
    async def patch_settings(patch: AlertSettingsPatch, request: Request) -> AlertSettingsView:
        if config_path is None:
            raise HTTPException(409, "此服务未指定配置文件，无法保存告警设置")
        async with write_lock:
            try:
                alerts = await run_in_threadpool(save_alert_settings, config_path, patch.model_dump(exclude_unset=True))
            except (OSError, ValueError):
                raise HTTPException(409, "无法保存告警设置，请检查服务端配置文件后重试") from None
            settings.alerts = alerts
            monitor = getattr(request.app.state, "monitor", None)
            if monitor is not None:
                monitor.rules.set_alerts(alerts)
            return view()

    @router.get("")
    def history(response: Response, days: Annotated[int, Query(ge=1, le=30)] = 7,
                limit: Annotated[int, Query(ge=1, le=500)] = 200):
        response.headers["Cache-Control"] = "no-store"
        return {"items": store.alert_history(days, limit)}

    @router.delete("", status_code=204)
    def clear():
        store.clear_alert_history()
        return Response(status_code=204)

    return router
