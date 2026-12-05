"""On-demand clipboard delivery from immutable scratchpad items."""

import asyncio
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, StringConstraints

from mac_agent import clipboard_transfer as transfer
from . import deck_windows
from .agents import DEVICE_PATTERN, OFFLINE_AFTER, RESULT_TIMEOUT, DeviceId, ScratchpadClipboardCommand
from .scratchpad import ItemID

INTERACTIVE_REQUIRED = "主机未在活动的 Windows 交互式控制台会话中运行，无法写入剪贴板"
WINDOWS_HEIF = "Windows 无法读取 HEIC 图片，请复制到 Mac"


class Destination(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: Annotated[str, StringConstraints(pattern=DEVICE_PATTERN)]


def read_image(store, item_id, platform=None):
    row, source = store.open_file(item_id)
    with source:
        try:
            media_type = transfer.heif_media_type(source)
            if platform == "windows":
                mime = (row["mime_type"] or "").partition(";")[0].strip().lower()
                if media_type or mime in transfer.HEIF_MIME_TYPES or row["filename"].lower().endswith((".heic", ".heif")):
                    raise HTTPException(415, WINDOWS_HEIF)
                if not deck_windows.interactive_clipboard_available():
                    raise HTTPException(409, INTERACTIVE_REQUIRED)
            if media_type:
                if platform != "macos":
                    return transfer.checked_heif(source), None, media_type
            if platform == "macos":
                transfer.write_mac_image(source, heif=bool(media_type))
                return None, None, "image/png"
            png, dib = transfer.image_data(source, dib=platform == "windows")
            return png, dib, "image/png"
        except transfer.PasteboardWriteError as error:
            raise HTTPException(409, str(error)) from None
        except transfer.ClipboardTooLarge as error:
            raise HTTPException(413, str(error)) from None
        except ValueError as error:
            raise HTTPException(415, str(error)) from None


def prepare(store, item_id, target, platform):
    with store.connect() as db:
        row = db.execute("SELECT kind, text FROM scratchpad WHERE id=?", (item_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "中转站记录不存在")
    if row["kind"] == "text":
        if target == "hub" and platform == "windows" and not deck_windows.interactive_clipboard_available():
            raise HTTPException(409, INTERACTIVE_REQUIRED)
        try:
            text = transfer.checked_text(row["text"])
        except transfer.ClipboardTooLarge as error:
            raise HTTPException(413, str(error)) from None
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        payload = {"kind": "text", "text": text}
        args = {"text": text}
    else:
        payload = {"kind": "image", "item_id": item_id}
        if target != "hub":
            return payload
        png, dib, _ = read_image(store, item_id, platform)
        if target == "hub" and platform == "macos":
            return payload  # Conversion and delivery already ran under the same pasteboard lock.
        args = {"png": png}
        if dib is not None:
            args["dib"] = dib
    if target == "hub":
        if platform == "windows" and not deck_windows.interactive_clipboard_available():
            raise HTTPException(409, INTERACTIVE_REQUIRED)
        try:
            writer = deck_windows.set_clipboard if platform == "windows" else transfer.write_mac
            writer(**args)
        except deck_windows.ClipboardBusy:
            raise HTTPException(409, "剪贴板被其他程序占用") from None
        except Exception:
            raise HTTPException(409, "剪贴板写入失败") from None
    return payload


def clipboard_router(store, agents, authenticate, platform):
    router = APIRouter(tags=["scratchpad"])
    images = {}
    image_lock = asyncio.Lock()

    async def queue_image(target, payload):
        async with image_lock:
            agents.check_clipboard_target(target)
            contents, _, mime = await asyncio.to_thread(read_image, store, payload["item_id"])
            total = sum(len(data) for _, data, _ in images.values()) + len(contents)
            if total > 4 * transfer.PNG_BYTES:
                for key, (device, data, _) in list(images.items()):
                    if agents.command_state(device, key)[0] not in {"queued", "delivered"}:
                        del images[key]
                        total -= len(data)
                if total > 4 * transfer.PNG_BYTES:
                    raise HTTPException(429, "设备指令队列已满")
            receipt = agents.enqueue(target, ScratchpadClipboardCommand(payload=payload))
            key = UUID(receipt["id"])
            images[key] = target, contents, mime
            # A pending command may still be fetched after the sender disconnects.
            asyncio.get_running_loop().call_later(OFFLINE_AFTER + RESULT_TIMEOUT + 1, images.pop, key, None)
            return receipt

    @router.post("/api/scratchpad/{id}/clipboard")
    async def push(id: ItemID, destination: Destination, response: Response):
        target = destination.target
        if target == "hub" and platform not in {"windows", "macos"}:
            raise HTTPException(409, "此主机不支持剪贴板写入")
        payload = await asyncio.to_thread(prepare, store, id, target, platform)
        result = {"target": target, "status": "succeeded", "command_id": None}
        if target != "hub":
            if payload["kind"] == "image":
                receipt = await queue_image(target, payload)
            else:
                receipt = agents.enqueue(target, ScratchpadClipboardCommand(payload=payload))
            result["command_id"] = receipt["id"]
            ack = await agents.wait_result(target, UUID(receipt["id"]), 10)
            if ack is not None:
                images.pop(UUID(receipt["id"]), None)
            if ack is None:
                response.status_code = 202
                result["status"] = "pending"
            elif not ack.ok:
                raise HTTPException(409, "目标电脑剪贴板写入失败")
        return result

    @router.get("/api/agents/{device_id}/commands/{cmd_id}/clipboard-image", dependencies=[Depends(authenticate)])
    async def fetch(device_id: DeviceId, cmd_id: UUID):
        # Paired agents are the same user's computers and share one trust boundary.
        payload = agents.require_delivery(device_id, cmd_id, "clipboard_set")
        if payload.get("kind") != "image" or cmd_id not in images:
            raise HTTPException(404, "设备请求已失效")
        _, contents, media_type = images[cmd_id]
        return Response(contents, media_type=media_type, headers={"Cache-Control": "private, no-store"})

    return router
