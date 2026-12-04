"""Hub app catalog, transient agent inventory transfers and peripheral sampling."""

import asyncio
from base64 import b64decode
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from io import BytesIO
from tempfile import TemporaryFile
from threading import Lock
from time import monotonic
from typing import Annotated, Literal
from uuid import UUID, uuid4
from weakref import finalize

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from .agents import DEVICE_PATTERN, DeviceId
from .inventory_models import (App, AppID, AppLaunchCommand, Apps, AppsSyncCommand, AppsUpload,
                               MAX_APPS, MAX_ICON, Peripheral, Peripherals, live_peripherals)

Target = Annotated[str, Query(pattern=DEVICE_PATTERN)]
MAX_APP_LIST = MAX_APPS * 1500
MAX_UPLOAD = MAX_APP_LIST + MAX_APPS * (4 * ((MAX_ICON + 2) // 3))
MAX_CACHE = 12 * 1024 * 1024
MAX_ICON_FILES = 64 * 1024 * 1024
SYNC_TIMEOUT = 40


def now():
    return datetime.now(timezone.utc)


def png_256(data):
    from PIL import Image

    if not data or len(data) > MAX_ICON:
        raise ValueError
    with Image.open(BytesIO(data), formats=["PNG"]) as image:
        if image.size != (256, 256) or getattr(image, "is_animated", False):
            raise ValueError
        image.load()
    return data


class UploadedIcons:
    """Anonymous, delete-on-close backing for a validated agent catalog."""
    def __init__(self, encoded):
        self.file = TemporaryFile()
        self.lock = Lock()
        self.index = {}
        try:
            for key, text in encoded.items():
                icon = png_256(b64decode(text, validate=True))
                self.index[key] = self.file.tell(), len(icon)
                self.file.write(icon)
            self.size = self.file.tell()
            # A worker may still be reading an evicted catalog. Close after its last reader.
            finalize(self, self.file.close)
        except BaseException:
            self.file.close()
            raise

    def get(self, key):
        if key in self.index:
            offset, length = self.index[key]
            with self.lock:
                self.file.seek(offset)
                return self.file.read(length)
        return None


def decode_inventory(raw, include_icons=True):
    from PIL import Image

    try:
        upload = AppsUpload.model_validate_json(raw)
        if upload.icons and not include_icons:
            raise ValueError
        icons = UploadedIcons(upload.icons) if upload.icons else None
    except (OSError, ValueError, Image.DecompressionBombError):
        raise HTTPException(422, "应用列表或图标格式无效") from None
    return upload.apps, icons


@dataclass
class IconUpload:
    command: UUID
    deadline: float
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    uploading: bool = False


@dataclass
class Snapshot:
    apps: Apps
    icons: UploadedIcons | None
    deadline: float
    device: object = None
    icon_upload: IconUpload | None = None
    upload_command: UUID | None = None
    upload_phase: str | None = None


@dataclass
class Transfer:
    command: UUID
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    uploading: bool = False
    result: Apps | None = None


class NativeInventory:
    def __init__(self, platform, agents, vendor_hid=True, include_phones=False, *, on_peripherals=None):
        self.on_peripherals = on_peripherals
        self.agents = agents
        self.set_peripheral_options(vendor_hid, include_phones)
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
        self.hot_icons = OrderedDict()
        self.icon_bytes = 0
        self.refreshing = {}
        self.transfers = {}
        self.large_uploads = 0
        self.devices = Peripherals(devices=[], updated_at=now())
        self.devices_deadline = 0
        self.peripheral_lock = asyncio.Lock()

    def set_peripheral_options(self, vendor_hid, include_phones):
        self.peripheral_options = (vendor_hid, include_phones)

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

    def store(self, target, apps, icons, device, *, command=None, phase=None):
        apps = sorted((App.model_validate(app) for app in apps), key=lambda app: (app.name.casefold(), app.id))
        self.evict(target)
        clock = monotonic()
        pending = IconUpload(command, clock + SYNC_TIMEOUT) if phase == "apps" and apps else None
        catalog = Apps(apps=apps[:MAX_APPS], refreshed_at=now(), revision=uuid4(),
                       icon_status="pending" if pending else "ready")
        snapshot = Snapshot(catalog, icons, clock + 600, device, pending, command, phase)
        self.snapshots[target] = snapshot
        self.snapshots.move_to_end(target)
        self.trim_snapshots()
        return snapshot.apps

    def trim_snapshots(self):
        while (len(self.snapshots) > 33 or
               sum(s.icons.size for s in self.snapshots.values() if s.icons) > MAX_ICON_FILES):
            self.evict(next(iter(self.snapshots)))

    def evict(self, target):
        snapshot = self.snapshots.pop(target, None)
        if snapshot and snapshot.icon_upload:
            self.finish_icons(snapshot, "superseded")
        for key in list(self.hot_icons):
            if key[0] == target:
                self.icon_bytes -= len(self.hot_icons.pop(key) or b"")

    def expire(self):
        for target, snapshot in list(self.snapshots.items()):
            if snapshot.deadline <= monotonic():
                self.evict(target)
            elif snapshot.icon_upload and snapshot.icon_upload.deadline <= monotonic():
                self.finish_icons(snapshot, "failed")

    async def refresh(self, target):
        if target == "hub":
            native = getattr(self.native, "list_apps", None)
            if not native:
                raise HTTPException(409, "该设备不支持应用列表")
            try:
                return self.store(target, await asyncio.to_thread(native), None, None)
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
            if transfer.result is None:
                raise HTTPException(503, "远程应用列表同步失败")
            return transfer.result
        finally:
            self.transfers.pop(target, None)
            self.agents.cancel_queued(target, transfer.command)

    async def apps(self, target, force=False):
        device = self.remote(target, "apps") if target != "hub" else None
        cached = self.snapshots.get(target)
        if not force and cached and cached.deadline > monotonic() and cached.device is device:
            self.snapshots.move_to_end(target)
            return cached.apps
        task = self.refreshing.get(target)
        if task is None:
            task = self.refreshing[target] = asyncio.create_task(self.refresh(target))
            def done(finished):
                self.refreshing.pop(target, None)
                if not finished.cancelled():
                    finished.exception()
            task.add_done_callback(done)
        return await asyncio.shield(task)

    def finish_icons(self, snapshot, status):
        transfer = snapshot.icon_upload
        if not transfer.ready.is_set():
            snapshot.apps = snapshot.apps.model_copy(update={"icon_status": status})
            transfer.ready.set()

    def snapshot_for_icons(self, target):
        device = self.remote(target, "apps") if target != "hub" else None
        snapshot = self.snapshots.get(target)
        if snapshot is None or snapshot.deadline <= monotonic() or snapshot.device is not device:
            return None
        return snapshot

    async def icons_ready(self, target, revision):
        snapshot = self.snapshot_for_icons(target)
        if snapshot is None or snapshot.apps.revision != revision:
            return "superseded"
        transfer = snapshot.icon_upload
        if transfer is None:
            return "ready"
        if not transfer.ready.is_set():
            try:
                await asyncio.wait_for(transfer.ready.wait(), max(0, transfer.deadline - monotonic()))
            except TimeoutError:
                self.finish_icons(snapshot, "failed")
        return snapshot.apps.icon_status if self.snapshots.get(target) is snapshot else "superseded"

    async def icon(self, target, app_id, revision=None):
        if target == "hub" and revision is None:
            await self.apps(target)
        snapshot = self.snapshot_for_icons(target)
        if snapshot is None or (revision is not None and snapshot.apps.revision != revision):
            raise HTTPException(404, "找不到该应用")
        if app_id not in {app.id for app in snapshot.apps.apps}:
            raise HTTPException(404, "找不到该应用")
        key = target, app_id
        if snapshot.apps.icon_status != "ready":
            raise HTTPException(404, "该应用没有图标", headers={"Cache-Control": "no-store"})
        if key in self.hot_icons:
            self.hot_icons.move_to_end(key)
            data = self.hot_icons[key]
        else:
            try:
                if target == "hub":
                    data = png_256(await asyncio.to_thread(self.native.app_icon, app_id))
                else:
                    data = await asyncio.to_thread(snapshot.icons.get, app_id) if snapshot.icons else None
            except Exception:
                data = None
            if self.snapshots.get(target) is not snapshot:
                raise HTTPException(404, "该应用没有图标")
            if key not in self.hot_icons:
                self.hot_icons[key] = data
                self.icon_bytes += len(data or b"")
                while self.icon_bytes > MAX_CACHE:
                    self.icon_bytes -= len(self.hot_icons.popitem(last=False)[1] or b"")
        if not data:
            raise HTTPException(404, "该应用没有图标")
        return data

    async def launch(self, target, app_id, *, scene=None):
        if target != "hub":
            self.remote(target, "app_launch")
            if scene is not None:
                # The Agent resolves the stored ID against installed apps before launch.
                return await scene.remote(AppLaunchCommand(payload={"app_id": app_id}))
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
                    args = self.peripheral_options if self.platform == "windows" else ()
                    values = await asyncio.to_thread(self.native.peripherals, *args)
                    self.devices = Peripherals(devices=values[:16], updated_at=now())
                except Exception:
                    self.devices = Peripherals(devices=[], updated_at=now())
                self.devices_deadline = monotonic()+60
                if self.on_peripherals is not None:
                    await self.on_peripherals(target, self.devices.devices)
        return self.devices.model_copy(update={"devices": list(live_peripherals(self.devices.devices))})

    def has_peripherals(self):
        return next(live_peripherals(self.devices.devices), None) is not None

    async def poll_peripherals(self):
        while True:
            self.expire()
            # Mac reads are demand-driven through peripherals(); Windows also needs discovery
            # here to advertise newly connected battery-reporting devices to existing clients.
            if self.platform == "windows":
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

    def pending_icons(self, target, command):
        snapshot = self.snapshot_for_icons(target)
        if (snapshot is None or snapshot.icon_upload is None or snapshot.icon_upload.command != command or
                snapshot.icon_upload.ready.is_set()):
            raise HTTPException(404, "应用同步请求已失效")
        if snapshot.icon_upload.deadline <= monotonic():
            self.finish_icons(snapshot, "failed")
            raise HTTPException(404, "应用同步请求已失效")
        return snapshot, snapshot.icon_upload


def inventory_router(inventory, authenticate):
    router = APIRouter(tags=["inventory"])

    @router.get("/api/apps", response_model=Apps, response_model_exclude_none=True)
    async def apps(target: Target = "hub", refresh: bool = False):
        return await inventory.apps(target, refresh)

    @router.get("/api/apps/icon", response_class=Response)
    async def icon(id: AppID, target: Target = "hub", revision: UUID | None = None):
        data = await inventory.icon(target, id, revision)
        return Response(data, media_type="image/png", headers={
            "Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff",
        })

    @router.get("/api/apps/icons-ready")
    async def icons_ready(response: Response, revision: UUID, target: Target = "hub"):
        response.headers["Cache-Control"] = "no-store"
        return {"status": await inventory.icons_ready(target, revision)}

    @router.get("/api/peripherals", response_model=Peripherals)
    async def peripherals(target: Target = "hub"):
        return await inventory.peripherals(target)

    @router.post("/api/agents/{device_id}/apps/{cmd_id}", status_code=204, dependencies=[Depends(authenticate)])
    async def upload(device_id: DeviceId, cmd_id: UUID, request: Request,
                     phase: Literal["combined", "apps", "icons", "failed"] = "combined"):
        if phase == "failed":
            snapshot = inventory.snapshots.get(device_id)
            if snapshot and snapshot.upload_command == cmd_id and snapshot.icon_upload:
                inventory.finish_icons(snapshot, "failed")
            else:
                transfer = inventory.pending(device_id, cmd_id)
                transfer.ready.set()
            return Response(status_code=204)
        if phase == "icons":
            snapshot, transfer = inventory.pending_icons(device_id, cmd_id)
        else:
            previous = inventory.snapshots.get(device_id)
            if previous and previous.upload_command == cmd_id and previous.upload_phase == phase:
                return Response(status_code=204)  # A retry can follow a lost upload response.
            transfer = inventory.pending(device_id, cmd_id)
        if transfer.uploading:
            raise HTTPException(409, "设备正在上传应用列表")
        large = phase != "apps"
        if large and inventory.large_uploads >= 2:
            raise HTTPException(429, "应用列表同步繁忙，请稍后重试")
        inventory.large_uploads += large
        transfer.uploading = True
        try:
            raw = bytearray()
            async with asyncio.timeout(SYNC_TIMEOUT):
                async for chunk in request.stream():
                    if len(chunk) + len(raw) > (MAX_UPLOAD if large else MAX_APP_LIST):
                        raise HTTPException(413, "应用列表超过大小限制")
                    raw.extend(chunk)
                apps, icons = await asyncio.to_thread(decode_inventory, raw, large)
            if phase == "icons":
                inventory.pending_icons(device_id, cmd_id)
                if {app.id for app in apps} != {app.id for app in snapshot.apps.apps}:
                    raise HTTPException(422, "应用列表或图标格式无效")
                snapshot.icons = icons
                inventory.finish_icons(snapshot, "ready")
                inventory.trim_snapshots()
            else:
                inventory.pending(device_id, cmd_id)
                device = inventory.remote(device_id, "apps")
                transfer.result = inventory.store(device_id, apps, icons, device, command=cmd_id, phase=phase)
                transfer.ready.set()
        except TimeoutError:
            raise HTTPException(408, "应用列表上传超时") from None
        finally:
            transfer.uploading = False
            inventory.large_uploads -= large
        return Response(status_code=204)

    return router
