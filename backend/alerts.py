"""Alert history and live rule settings for the Hub."""

import asyncio
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import Field
from starlette.concurrency import run_in_threadpool

from .config import AlertConfig, ConfigModel, Settings, TaskConfig, load_settings_snapshot, save_alert_settings, update_settings_snapshot
from .scratchpad import ItemID, Scratchpad
from .alert_context import METRICS, alert_context
from .host_session import is_host


class AlertSettingsPatch(AlertConfig):
    cpu_temperature_c: float = Field(default=90, strict=True, ge=40, le=110)
    gpu_temperature_c: float = Field(default=90, strict=True, ge=40, le=110)
    temperature_seconds: float = Field(default=30, strict=True, ge=0, le=3600)
    disk_free_gib: float = Field(default=15, strict=True, ge=1, le=2000)
    peripheral_battery_percent: float = Field(default=20, strict=True, ge=5, le=50)
    cooldown_seconds: float = Field(default=1800, strict=True, ge=60, le=86400)


class AlertSettingsView(AlertConfig):
    push_configured: bool


class TaskSettingsPatch(ConfigModel):
    source: Literal["auto", "cpu", "gpu"] = "auto"
    high_percent: float = Field(default=70, strict=True, gt=0, lt=100)
    high_seconds: float = Field(default=300, strict=True, ge=10, le=3600)
    low_percent: float = Field(default=10, strict=True, gt=0, lt=100)
    low_seconds: float = Field(default=120, strict=True, ge=10, le=3600)


class TaskSettingsView(TaskConfig):
    restart_required: bool = False
    revision: str | None = None


def alerts_router(store: Scratchpad, settings: Settings, config_path: Path | None, latest=None) -> APIRouter:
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

    @router.get("/task")
    def get_task(response: Response) -> TaskSettingsView:
        response.headers["Cache-Control"] = "no-store"
        if config_path is None:
            return TaskSettingsView(**settings.task.model_dump())
        try:
            saved, _, revision = load_settings_snapshot(config_path, fallback_port=settings.port)
        except (OSError, ValueError):
            raise HTTPException(409, "无法读取任务检测设置") from None
        return TaskSettingsView(**saved.task.model_dump(), revision=revision)

    @router.patch("/task")
    async def patch_task(patch: TaskSettingsPatch, request: Request, response: Response) -> TaskSettingsView:
        if config_path is None:
            raise HTTPException(409, "此服务未指定配置文件，无法保存任务检测设置")
        changes = patch.model_dump(exclude_unset=True)

        def update(document, previous):
            task = {**previous.task.model_dump(), **changes}
            if not 0 < task["low_percent"] < task["high_percent"] < 100:
                raise HTTPException(422, "任务检测阈值须满足 0 < 低阈值 < 高阈值 < 100")
            document.setdefault("task", {}).update(changes)

        async with write_lock:
            try:
                saved, revision = await run_in_threadpool(update_settings_snapshot, config_path, update)
            except (OSError, ValueError):
                raise HTTPException(409, "无法保存任务检测设置，请检查配置文件后重试") from None
            settings.task = saved.task
            monitor = getattr(request.app.state, "monitor", None)
            if monitor is not None:
                monitor.rules.set_task(saved.task)
            response.headers["Cache-Control"] = "no-store"
            return TaskSettingsView(**saved.task.model_dump(), revision=revision)

    @router.get("")
    def history(response: Response, days: Annotated[int, Query(ge=1, le=30)] = 7,
                limit: Annotated[int, Query(ge=1, le=500)] = 200):
        response.headers["Cache-Control"] = "no-store"
        return {"items": store.alert_history(days, limit)}

    @router.get("/{alert_id}/context")
    def context(alert_id: ItemID, response: Response, request: Request):
        response.headers["Cache-Control"] = "no-store"
        result = alert_context(store, alert_id, settings, latest)
        if result["threshold"] is None and is_host(request):
            result["current_threshold"] = getattr(settings.alerts, METRICS[result["metric"]][0])
        return result

    @router.delete("", status_code=204)
    def clear():
        store.clear_alert_history()
        return Response(status_code=204)

    return router
