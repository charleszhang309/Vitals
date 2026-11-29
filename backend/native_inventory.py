"""Hub app catalog, transient agent inventory transfers and peripheral sampling."""

import asyncio
from base64 import b64decode
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from io import BytesIO
from time import monotonic
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from PIL import Image

from .agents import DEVICE_PATTERN, DeviceId
from .inventory_models import (App, AppID, AppLaunchCommand, Apps, AppsSyncCommand, AppsUpload,
                               MAX_APPS, MAX_ICON, Peripheral, Peripherals, live_peripherals)

Target = Annotated[str, Query(pattern=DEVICE_PATTERN)]
MAX_UPLOAD = MAX_APPS * (4 * ((MAX_ICON + 2) // 3) + 1500)
MAX_CACHE = 64 * 1024 * 1024
SYNC_TIMEOUT = 40


def now():
    return datetime.now(timezone.utc)


def png_256(data):
    if not data or len(data) > MAX_ICON:
        raise ValueError
    with Image.open(BytesIO(data), formats=["PNG"]) as image:
        if image.size != (256, 256) or getattr(image, "is_animated", False):
            raise ValueError
        image.load()
    return data


def decode_inventory(raw):
    try:
        upload = AppsUpload.model_validate_json(raw)
        icons = {key: png_256(b64decode(data, validate=True)) for key, data in upload.icons.items()}
    except (OSError, ValueError, Image.DecompressionBombError):
        raise HTTPException(422, "应用列表或图标格式无效") from None
    return upload.apps, icons


@dataclass
class Snapshot:
    apps: Apps
    icons: dict
    deadline: float
    device: object = None


@dataclass
class Transfer:
    command: UUID
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    uploading: bool = False
    result: Apps | None = None


class NativeInventory:
    def __init__(self, platform, agents, vendor_hid=True, include_phones=False):
        self.agents = agents
        self.vendor_hid = vendor_hid
        self.include_phones = include_phones
        self.platform = platform
        self.native = None
        if platform == "windows":
            from .inventory_windows import WindowsInventory
            self.native = WindowsInventory()
        elif platform == "macos":
            try:
                from mac_agent import native_mac
                self.native = native_mac
            except ImportError:
                pass
        self.snapshots = OrderedDict()
        self.refreshing = {}
        self.transfers = {}
        self.devices = Peripherals(devices=[], updated_at=now())
        self.devices_deadline = 0
        self.peripheral_lock = asyncio.Lock()

    def remote(self, target, capability):
        with self.agents.lock:
            device = self.agents.devices.get(target)
            if not device:
                raise HTTPException(404, "找不到该设备")
            if not device.online(monotonic()):
                raise HTTPException(409, "设备已休眠或离线")
            if capability not in device.snapshot.get("capabilities", []):
                detail = {"apps": "该设备不支持应用列表", "peripherals": "该设备不支持外设电量",
                          "app_launch": "该设备不支持启动应用"}
                raise HTTPException(409, detail[capability])
            return device

    async def capabilities(self):
        result = []
        try:
            apps = await self.apps("hub")
            if apps.apps:
                result.append("apps")
                probe = getattr(self.native, "can_launch", None)
                if callable(getattr(self.native, "launch_app", None)) and (probe is None or await asyncio.to_thread(probe)):
                    result.append("app_launch")
        except Exception:
            pass
        if (await self.peripherals("hub")).devices:
            result.append("peripherals")
        return result

    def store(self, target, apps, icons, device):
        apps = sorted((App.model_validate(app) for app in apps), key=lambda app: (app.name.casefold(), app.id))
        snapshot = Snapshot(Apps(apps=apps[:MAX_APPS], refreshed_at=now()), icons, monotonic()+600, device)
        self.snapshots[target] = snapshot
        self.snapshots.move_to_end(target)
        while (len(self.snapshots) > 33 or
               sum(len(data) for s in self.snapshots.values() for data in s.icons.values() if data) > MAX_CACHE):
            self.snapshots.popitem(last=False)
        return snapshot.apps

    async def refresh(self, target, device):
        if target == "hub":
            native = getattr(self.native, "list_apps", None)
            if not native:
                raise HTTPException(409, "该设备不支持应用列表")
            try:
                return self.store(target, await asyncio.to_thread(native), {}, None)
            except Exception:
                raise HTTPException(503, "无法读取应用列表") from None
        # Use the same validated command and queue as any other Agent request.
        queued = self.agents.enqueue(target, AppsSyncCommand())
        transfer = self.transfers[target] = Transfer(UUID(queued["id"]))
        try:
            deadline = monotonic() + SYNC_TIMEOUT
            while not transfer.ready.is_set():
                status, _ = self.agents.command_state(target, transfer.command)
                if status in {"expired", "failed", "succeeded"}:
                    raise HTTPException(503, "远程应用列表同步失败")
                if monotonic() >= deadline:
                    raise HTTPException(504, "远程应用列表同步超时")
                try:
                    await asyncio.wait_for(transfer.ready.wait(), timeout=0.5)
                except TimeoutError:
                    pass
            return transfer.result
        finally:
            self.transfers.pop(target, None)
            self.agents.cancel_queued(target, transfer.command)

    async def apps(self, target, force=False):
        device = self.remote(target, "apps") if target != "hub" else None
        cached = self.snapshots.get(target)
        if not force and cached and cached.deadline > monotonic() and cached.device is device:
            return cached.apps
        task = self.refreshing.get(target)
        if task is None:
            task = self.refreshing[target] = asyncio.create_task(self.refresh(target, device))
            def done(finished):
                self.refreshing.pop(target, None)
                if not finished.cancelled():
                    finished.exception()
            task.add_done_callback(done)
        return await asyncio.shield(task)

    async def icon(self, target, app_id):
        catalog = await self.apps(target)
        if app_id not in {app.id for app in catalog.apps}:
            raise HTTPException(404, "找不到该应用")
        icons = self.snapshots[target].icons
        if target == "hub" and app_id not in icons:
            try:
                icons[app_id] = png_256(await asyncio.to_thread(self.native.app_icon, app_id))
            except Exception:
                icons[app_id] = None
        if not icons.get(app_id):
            raise HTTPException(404, "该应用没有图标")
        return icons[app_id]

    async def launch(self, target, app_id):
        if target != "hub":
            self.remote(target, "app_launch")
        elif not callable(getattr(self.native, "launch_app", None)):
            raise HTTPException(409, "该设备不支持启动应用")
        if app_id not in {app.id for app in (await self.apps(target)).apps}:
            raise HTTPException(404, "找不到该应用")
        if target != "hub":
            return self.agents.enqueue(target, AppLaunchCommand(payload={"app_id": app_id}))
        try:
            await asyncio.to_thread(self.native.launch_app, app_id)
        except KeyError:
            raise HTTPException(404, "找不到该应用") from None
        except Exception:
            raise HTTPException(409, "该设备不支持启动应用") from None
        return {"ok": True}

    async def peripherals(self, target):
        if target != "hub":
            device = self.remote(target, "peripherals")
            rows = list(live_peripherals(device.snapshot.get("peripherals", [])))
            stamp = max((Peripheral.model_validate(row).updated_at for row in rows), default=device.last_seen)
            return Peripherals(devices=rows, updated_at=stamp)
        async with self.peripheral_lock:
            if monotonic() >= self.devices_deadline:
                try:
                    args = (self.vendor_hid, self.include_phones) if self.platform == "windows" else ()
                    values = await asyncio.to_thread(self.native.peripherals, *args)
                    self.devices = Peripherals(devices=values[:16], updated_at=now())
                except Exception:
                    self.devices = Peripherals(devices=[], updated_at=now())
                self.devices_deadline = monotonic()+60
        return self.devices.model_copy(update={"devices": list(live_peripherals(self.devices.devices))})

    def has_peripherals(self):
        return next(live_peripherals(self.devices.devices), None) is not None

    async def poll_peripherals(self):
        while True:
            await self.peripherals("hub")
            await asyncio.sleep(60)

    def pending(self, target, command):
        transfer = self.transfers.get(target)
        if not transfer or transfer.command != command or transfer.ready.is_set():
            raise HTTPException(404, "应用同步请求已失效")
        try:
            self.agents.require_delivery(target, command, "apps_sync")
        except HTTPException:
            raise HTTPException(404, "应用同步请求已失效") from None
        return transfer


def inventory_router(inventory, authenticate):
    router = APIRouter(tags=["inventory"])

    @router.get("/api/apps", response_model=Apps)
    async def apps(target: Target = "hub", refresh: bool = False):
        return await inventory.apps(target, refresh)

    @router.get("/api/apps/icon", response_class=Response)
    async def icon(id: AppID, target: Target = "hub"):
        data = await inventory.icon(target, id)
        return Response(data, media_type="image/png", headers={
            "Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff",
        })

    @router.get("/api/peripherals", response_model=Peripherals)
    async def peripherals(target: Target = "hub"):
        return await inventory.peripherals(target)

    @router.post("/api/agents/{device_id}/apps/{cmd_id}", status_code=204, dependencies=[Depends(authenticate)])
    async def upload(device_id: DeviceId, cmd_id: UUID, request: Request):
        transfer = inventory.pending(device_id, cmd_id)
        if transfer.uploading:
            raise HTTPException(409, "设备正在上传应用列表")
        if sum(item.uploading for item in inventory.transfers.values()) >= 2:
            raise HTTPException(429, "应用列表同步繁忙，请稍后重试")
        transfer.uploading = True
        try:
            raw = bytearray()
            async with asyncio.timeout(SYNC_TIMEOUT):
                async for chunk in request.stream():
                    if len(chunk) + len(raw) > MAX_UPLOAD:
                        raise HTTPException(413, "应用列表超过大小限制")
                    raw.extend(chunk)
                apps, icons = await asyncio.to_thread(decode_inventory, raw)
            inventory.pending(device_id, cmd_id)
            device = inventory.remote(device_id, "apps")
            transfer.result = inventory.store(device_id, apps, icons, device)
            transfer.ready.set()
        except TimeoutError:
            raise HTTPException(408, "应用列表上传超时") from None
        finally:
            transfer.uploading = False
        return Response(status_code=204)

    return router
