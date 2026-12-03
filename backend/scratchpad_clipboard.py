"""On-demand clipboard delivery from immutable scratchpad items."""

import asyncio
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, StringConstraints

from mac_agent import clipboard_transfer as transfer
from . import deck_windows
from .agents import DEVICE_PATTERN, DeviceId, ScratchpadClipboardCommand
from .scratchpad import ItemID

INTERACTIVE_REQUIRED = "主机未在活动的 Windows 交互式控制台会话中运行，无法写入剪贴板"


class Destination(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: Annotated[str, StringConstraints(pattern=DEVICE_PATTERN)]


def read_image(store, item_id, dib=False):
    _, source = store.open_file(item_id)
    with source:
        try:
            return transfer.image_data(source, dib=dib)
        except transfer.ClipboardTooLarge as error:
            raise HTTPException(413, str(error)) from None
        except ValueError as error:
            raise HTTPException(415, str(error)) from None


def prepare(store, item_id, target, platform):
    if target == "hub" and platform == "windows" and not deck_windows.interactive_clipboard_available():
        raise HTTPException(409, INTERACTIVE_REQUIRED)
    with store.connect() as db:
        row = db.execute("SELECT kind, text FROM scratchpad WHERE id=?", (item_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "中转站记录不存在")
    if row["kind"] == "text":
        try:
            text = transfer.checked_text(row["text"])
        except transfer.ClipboardTooLarge as error:
            raise HTTPException(413, str(error)) from None
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        payload = {"kind": "text", "text": text}
        args = {"text": text}
    else:
        png, dib = read_image(store, item_id, target == "hub" and platform == "windows")
        payload = {"kind": "image", "item_id": item_id}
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

    @router.post("/api/scratchpad/{id}/clipboard")
    async def push(id: ItemID, destination: Destination, response: Response):
        target = destination.target
        if target == "hub" and platform not in {"windows", "macos"}:
            raise HTTPException(409, "此主机不支持剪贴板写入")
        payload = await asyncio.to_thread(prepare, store, id, target, platform)
        result = {"target": target, "status": "succeeded", "command_id": None}
        if target != "hub":
            receipt = agents.enqueue(target, ScratchpadClipboardCommand(payload=payload))
            result["command_id"] = receipt["id"]
            ack = await agents.wait_result(target, UUID(receipt["id"]), 10)
            if ack is None:
                response.status_code = 202
                result["status"] = "pending"
            elif not ack.ok:
                raise HTTPException(409, "目标电脑剪贴板写入失败")
        return result

    @router.get("/api/agents/{device_id}/commands/{cmd_id}/clipboard-image", dependencies=[Depends(authenticate)])
    def fetch(device_id: DeviceId, cmd_id: UUID):
        # Paired agents are the same user's computers and share one trust boundary.
        payload = agents.require_delivery(device_id, cmd_id, "clipboard_set")
        if payload.get("kind") != "image":
            raise HTTPException(404, "设备请求已失效")
        png, _ = read_image(store, payload["item_id"])
        return Response(png, media_type="image/png", headers={"Cache-Control": "private, no-store"})

    return router
