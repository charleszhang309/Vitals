"""Typed built-in Deck operations and ordered macro execution."""

import asyncio
import json
import os
import subprocess
import webbrowser
from uuid import UUID
from typing import Literal

from fastapi import HTTPException
import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from mac_agent.desktop_input import PRESETS, dispatch_input, parse_hotkey, text_units
from mac_agent import macos

from .agents import (AudioDeviceCommand, ButtonCommand, ClipboardSetCommand, DeckKeyboardCommand,
                     KeepAwake, KeepAwakeCommand, MuteCommand, OpenUrl, OpenUrlCommand, VolumeCommand)
from .config import load_settings
from . import deck_webhooks
from . import control_models as controls
from .inventory_models import AppID
from .deck_plugins import DeckPluginError
from .deck_scenes import RESTORABLE
from . import deck_windows
from .launchers import launch_app
from .media import MediaAction, VolumeChange


class PluginCallError(HTTPException):
    def __init__(self, code):
        messages = {"invalid_parameters": "Deck 插件参数与声明不符", "disabled": "Deck 插件未启用",
                    "unavailable": "Deck 插件功能暂不可用", "not_found": "找不到该 Deck 插件项目"}
        super().__init__(422 if code == "invalid_parameters" else 409, messages.get(code, "Deck 插件执行失败"))
        self.feedback = "plugin_unavailable" if code in {"disabled", "unavailable", "not_found"} else "plugin_error"


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Hotkey(Arguments):
    shortcut: str = Field(min_length=1, max_length=48)


class Preset(Arguments):
    preset: Literal[tuple(PRESETS)]


class Text(Arguments):
    text: str = Field(min_length=1, max_length=500)


class Id(Arguments):
    id: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9_-]*$")


class LaunchApp(Arguments):
    app_id: AppID


class Webhook(Id):
    body: str = Field(default="", max_length=2048)


class Direction(Arguments):
    direction: Literal["output", "input"] = "output"


class StepVolume(Direction):
    step: int = Field(ge=-100, le=100)


class AudioDevice(Direction):
    device_id: str = Field(min_length=1, max_length=256)


class Media(Arguments):
    action: Literal["toggle", "next", "previous"]


class Power(Arguments):
    mode: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$")


class Desktop(Arguments):
    action: Literal["lock", "display_off"]


class Focus(Arguments):
    action: Literal["start", "pause", "toggle", "reset"]
    minutes: int = Field(default=25, ge=1, le=180)


class PluginAction(Arguments):
    plugin_id: str = Field(min_length=1, max_length=48)
    action_id: str = Field(min_length=1, max_length=48)
    args: dict = Field(default_factory=dict, max_length=24)


def field(identifier, name, kind="string", **options):
    return {"id": identifier, "name": name, "type": kind, **options}


def choice(identifier, name, choices, default=None):
    return field(identifier, name, "select", options=[
        {"value": value, "label": label} for value, label in choices
    ], default=default or choices[0][0])


direction = choice("direction", "音频方向", [("output", "输出"), ("input", "输入")])
DESKTOP_PRESET_NAMES = {
    "region_screenshot": "截图",
    "desktop_left": "左侧桌面", "desktop_right": "右侧桌面", "snap_left": "窗口左分屏",
    "snap_right": "窗口右分屏", "new_desktop": "新建虚拟桌面", "close_desktop": "关闭虚拟桌面",
    "task_view": "任务视图", "mission_control": "调度中心", "switch_app": "切换应用",
    "task_manager": "任务管理器", "snipping_tool": "截图工具", "show_desktop": "显示桌面",
    "maximize_window": "最大化窗口", "spotlight": "聚焦搜索", "screenshot_area": "区域截图",
}
BUILTINS = {
    "hotkey": ("快捷键", Hotkey, [field("shortcut", "组合键", default="ctrl+shift+a")]),
    "preset": ("桌面预设", Preset, [field("preset", "预设", "select", default="desktop_left", options=[
        {"value": key, "label": DESKTOP_PRESET_NAMES[key], "platforms": list(shortcuts), "shortcuts": shortcuts}
        for key, shortcuts in PRESETS.items() if key not in {"switch_app", "screenshot_area", "snipping_tool"}
    ])]),
    "text": ("文本片段", Text, [field("text", "输入文本", "textarea")]),
    "open_url": ("打开网址", OpenUrl, [field("url", "网址", "url")]),
    "clipboard": ("发送剪贴板", Arguments, []),
    "keep_awake": ("保持唤醒", KeepAwake, [
        choice("action", "动作", [("toggle", "开启 / 关闭"), ("on", "开启"), ("off", "关闭")]),
        field("minutes", "时长（分钟，0 为不限）", "integer", default=0, minimum=0, maximum=720),
    ]),
    "webhook": ("HTTP Webhook", Webhook, [field("id", "Webhook", "webhook"), field("body", "JSON 请求体", "textarea")]),
    "mute": ("静音切换", Direction, [direction]),
    "volume": ("音量步进", StepVolume, [direction, field("step", "音量变化", "integer", default=10, minimum=-100, maximum=100)]),
    "audio_device": ("切换音频设备", AudioDevice, [direction, field("device_id", "设备", "audio_device")]),
    "audio_cycle": ("切换音频输出", Direction, [direction]),
    "media": ("媒体控制", Media, [choice("action", "动作", [("toggle", "播放 / 暂停"), ("next", "下一首"), ("previous", "上一首")])]),
    "power": ("电源模式", Power, [field("mode", "模式", "power", default="balanced")]),
    "launcher": ("快捷启动", Id, [field("id", "启动项", "launcher")]),
    "desktop": ("锁屏 / 息屏", Desktop, [choice("action", "动作", [("lock", "锁屏"), ("display_off", "关闭显示器")])]),
    "focus": ("专注计时", Focus, [choice("action", "动作", [("toggle", "开始 / 暂停"), ("start", "开始"), ("pause", "暂停"), ("reset", "重置")]),
                               field("minutes", "分钟", "integer", default=25, minimum=1, maximum=180)]),
    "app": ("启动应用", LaunchApp, [field("app_id", "应用", "app")]),
    "brightness": ("屏幕亮度", controls.Brightness, [
        field("display", "显示器", "display", default="all"),
        choice("mode", "模式", [("step", "步进"), ("set", "设置")]),
        field("value", "亮度", "integer", default=10, minimum=-100, maximum=100),
    ]),
    "appearance": ("深浅色切换", controls.Appearance, [
        choice("mode", "模式", [("toggle", "切换"), ("light", "浅色"), ("dark", "深色")]),
    ]),
    "dnd": ("勿扰模式", controls.Dnd, [
        choice("mode", "模式", [("toggle", "切换"), ("on", "开启"), ("off", "关闭")]),
    ]),
    "app_volume": ("分应用音量", controls.AppVolume, [
        field("app", "应用", "audio_app"), field("step", "音量变化", "integer", default=10, minimum=-100, maximum=100),
    ]),
    "app_mute": ("分应用静音", controls.AppMute, [field("app", "应用", "audio_app")]),
    "window_topmost": ("窗口置顶", controls.WindowTopmost, [choice("mode", "模式", [("toggle", "切换")])]),
    "open_folder": ("打开常用文件夹", controls.OpenFolder, [field("folder", "文件夹", "folder", default="downloads")]),
    "screenshot": ("看一眼屏幕", Arguments, []),
}
CLIENT_ACTIONS = {"clipboard", "focus", "open_url", "screenshot"}
SCREENSHOT_PRESETS = {"region_screenshot", "screenshot_area", "snipping_tool"}


def on_enter_allowed(action_id, args):
    return action_id not in CLIENT_ACTIONS and not (
        action_id == "preset" and args.get("preset") in SCREENSHOT_PRESETS)


def parameters(action_id, args):
    model = PluginAction if action_id == "plugin" else BUILTINS.get(action_id, (None, None, None))[1]
    if not model:
        raise ValueError("未知的 Deck 动作")
    try:
        spec = model.model_validate(args)
        if action_id == "hotkey":
            parse_hotkey(spec.shortcut)
        elif action_id == "text":
            text_units(spec.text)
        elif action_id == "webhook" and spec.body:
            body = json.loads(spec.body)
            json.dumps(body, allow_nan=False)
    except (ValidationError, ValueError, RecursionError):
        raise ValueError("Deck 动作参数无效") from None
    return spec


async def execute_macro(steps, invoke, sleep=asyncio.sleep):
    results = []
    for step in steps:
        if step.delay_ms:
            await sleep(step.delay_ms / 1000)
        results.append(await invoke(step.action))
    return results


class DeckActions:
    def __init__(self, settings, config_path, platform, agents, power, media, plugins, inventory=None):
        self.settings, self.config_path, self.platform = settings, config_path, platform
        self.agents, self.power, self.media, self.plugins = agents, power, media, plugins
        self.inventory = inventory
        self.plugin_lock = asyncio.Lock()
        self.windows_awake = deck_windows.WindowsKeepAwake() if platform == "windows" else None

    async def close(self):
        if self.windows_awake is not None:
            await asyncio.to_thread(self.windows_awake.close)

    def target(self, device_id):
        if device_id == "hub":
            return self.platform, None
        device = next((item for item in self.agents.list() if item["device_id"] == device_id), None)
        if device is None or not device["online"]:
            raise HTTPException(409, "设备已休眠或离线")
        return device["os"], device["snapshot"]

    def settings_now(self):
        return load_settings(self.config_path) if self.config_path else self.settings

    async def catalog(self):
        settings = await asyncio.to_thread(self.settings_now)
        plugins = self.plugins.catalog()
        for plugin in plugins:
            for action in plugin.get("actions", []):
                action["restorable"] = False
                action["on_enter_allowed"] = True
        actions = []
        for id_, (name, _, fields) in BUILTINS.items():
            if id_ == "preset":
                fields = [{**option_field, "options": [
                    {**option, "on_enter_allowed": on_enter_allowed(id_, {"preset": option["value"]})}
                    for option in option_field["options"]]} for option_field in fields]
            actions.append({"id": id_, "name": name, "parameters": fields, "restorable": id_ in RESTORABLE,
                            "on_enter_allowed": on_enter_allowed(id_, {})})
        return {
            "actions": actions,
            "plugins": plugins,
            "webhooks": [{"id": entry.id, "name": entry.name, "method": entry.method}
                         for entry in settings.deck.webhooks if entry.url],
            "launchers": [{**entry.model_dump(exclude={"target"}), "on_enter_allowed": entry.kind == "app"}
                          for entry in settings.launchers],
            "folders": [{"id": folder.id, "name": folder.name} for folder in settings.deck.folders],
            "power_modes": [name for name, mode in settings.power_modes.items() if mode.guid is not None],
            "live_sources": ["cpu", "gpu", "system", "focus", "ai", "peripherals", "memory", "network"],
        }

    async def audio(self, client, snapshot):
        return (snapshot.get("volume") or {}) if snapshot is not None else await self.media.volume(client)

    async def set_faders(self, target, client, changes):
        _, snapshot = self.target(target)
        if snapshot is None:
            return await self.media.set_volume(client, VolumeChange(**changes))
        volume = snapshot.get("volume") or {}
        if any(volume.get(key) is None for key in changes):
            raise HTTPException(409, "音频设备暂不可用")
        for key, value in changes.items():
            prefix = "input_" if key.startswith("input_") else ""
            command = (VolumeCommand(action=prefix + "volume_set", payload={"percent": value})
                       if key.endswith("percent") else MuteCommand(action=prefix + "volume_mute", payload={"muted": value}))
            await self.remote(target, command, pace=False)

    async def remote(self, target, command, *, wait=True, pace=True, result_wait=6):
        # Only retry admission. After enqueue succeeds the command may already
        # be executing, so retrying its dispatch could perform it twice.
        try:
            async with asyncio.timeout(6):
                while True:
                    try:
                        receipt = self.agents.enqueue(target, command)
                        break
                    except HTTPException as error:
                        if error.status_code != 429 or not pace:
                            raise
                        await asyncio.sleep(float((error.headers or {}).get("Retry-After", 0.1)))
        except TimeoutError:
            raise HTTPException(504, "未收到设备的执行确认") from None
        if not wait:
            return
        identifier = UUID(receipt["id"])
        try:
            for _ in range(result_wait * 10):
                status, result = self.agents.command_state(target, identifier)
                if result is not None:
                    if result.ok:
                        return getattr(result, "value", None)
                    raise HTTPException(409, result.message or "设备执行 Deck 动作失败")
                if status == "expired":
                    break
                await asyncio.sleep(0.1)
            raise HTTPException(504, "未收到设备的执行确认")
        finally:
            self.agents.cancel_queued(target, identifier)

    async def plugin_call(self, method, *args):
        async with self.plugin_lock:
            # Keep the lock until the local plugin returns, including after cancellation.
            worker = asyncio.create_task(asyncio.to_thread(method, *args))
            try:
                return await asyncio.shield(worker)
            except asyncio.CancelledError:
                await asyncio.gather(worker, return_exceptions=True)
                raise
            except DeckPluginError as error:
                raise PluginCallError(error.code) from None

    async def invoke(self, action, target, client, clipboard=None, *, on_enter=False, scene=None):
        action_id = action.id
        try:
            args = parameters(action_id, action.params)
        except ValueError as error:
            detail = "Deck 网址无效" if action_id == "open_url" else str(error)
            raise HTTPException(422, detail) from None
        platform, remote = self.target(target)
        is_remote = remote is not None

        async def dispatch(command, *, wait=True):
            if scene is not None:
                return await scene.remote(command)
            return await self.remote(target, command, wait=wait)

        if action_id == "app":
            if self.inventory is None:
                raise HTTPException(409, "该设备不支持启动应用")
            if scene is not None:
                await self.inventory.launch(target, args.app_id, scene=scene)
            else:
                await self.inventory.launch(target, args.app_id)
            return {}
        if action_id in {"brightness", "appearance", "dnd", "app_volume", "app_mute", "window_topmost", "open_folder"}:
            from .native_control import execute
            return await execute(self, action_id, args, target, scene=scene)
        if action_id in {"hotkey", "preset", "text"}:
            if action_id == "preset" and platform not in PRESETS[args.preset]:
                raise HTTPException(409, "此平台不支持该桌面预设")
            payload = args.model_dump()
            if is_remote:
                await dispatch(DeckKeyboardCommand(payload=payload))
            else:
                await asyncio.to_thread(dispatch_input, platform, **payload)
        elif action_id == "open_url":
            if is_remote:
                await dispatch(OpenUrlCommand(payload=args))
            elif platform == "windows":
                await asyncio.to_thread(os.startfile, args.url)
            elif platform == "macos":
                try:
                    await asyncio.to_thread(macos.open_url, args.url)
                except subprocess.SubprocessError:
                    raise HTTPException(409, "Deck 动作执行失败") from None
            elif not await asyncio.to_thread(webbrowser.open, args.url):
                raise HTTPException(409, "Deck 动作执行失败")
            return {"effect": "opened"}
        elif action_id == "keep_awake":
            if is_remote:
                active = await dispatch(KeepAwakeCommand(payload=args))
                if type(active) is not bool:
                    raise HTTPException(409, "设备执行 Deck 动作失败")
            elif platform == "windows":
                active = await asyncio.to_thread(self.windows_awake.set, args.action, args.minutes)
            elif platform == "macos":
                active = await asyncio.to_thread(self.power.awake.set, args.action, args.minutes)
            else:
                raise HTTPException(409, "此设备不支持保持唤醒")
            return {"value": active}
        elif action_id == "clipboard":
            if not isinstance(clipboard, str) or not 1 <= len(clipboard) <= 20000:
                raise HTTPException(422, "剪贴板内容为空或过长")
            if is_remote:
                await dispatch(ClipboardSetCommand(payload={"text": clipboard}))
            elif platform == "windows":
                await asyncio.to_thread(deck_windows.set_clipboard, clipboard)
            elif platform == "macos":
                try:
                    await asyncio.to_thread(macos.set_clipboard, clipboard)
                except subprocess.SubprocessError:
                    raise HTTPException(409, "Deck 动作执行失败") from None
            else:
                raise HTTPException(409, "此设备不支持剪贴板写入")
        elif action_id == "webhook":
            settings = await asyncio.to_thread(self.settings_now)
            entry = next((item for item in settings.deck.webhooks if item.id == args.id and item.url), None)
            if not entry:
                raise HTTPException(404, "未配置该 Deck Webhook")
            kwargs = {"json": json.loads(args.body)} if entry.method == "POST" and args.body else {}
            listeners = {(self.settings.host, self.settings.port), (settings.host, settings.port)}
            try:
                await deck_webhooks.send(entry, listeners, **kwargs)
            except deck_webhooks.BlockedDestination:
                raise HTTPException(403, deck_webhooks.BLOCKED) from None
            except deck_webhooks.UnresolvedDestination:
                raise HTTPException(502, deck_webhooks.UNRESOLVED) from None
            except (httpx.HTTPError, OSError, TimeoutError):
                raise HTTPException(502, "Deck Webhook 请求失败") from None
        elif action_id in {"mute", "volume", "audio_device", "audio_cycle"}:
            prefix = "input_" if args.direction == "input" else ""
            volume = await self.audio(client, remote)
            if action_id == "mute":
                current = volume.get(prefix + "muted")
                if current is None:
                    raise HTTPException(409, "音频设备暂不可用")
                change = {"muted": not current}
                command = MuteCommand(action=prefix + "volume_mute", payload=change) if is_remote else None
            elif action_id == "volume":
                current = volume.get(prefix + "percent")
                if current is None:
                    raise HTTPException(409, "音频设备暂不可用")
                change = {"percent": round(min(100, max(0, current + args.step)))}
                command = VolumeCommand(action=prefix + "volume_set", payload=change) if is_remote else None
            else:
                devices = [item["id"] for item in volume.get(prefix + "devices", [])]
                if action_id == "audio_cycle":
                    if len(devices) < 2:
                        raise HTTPException(409, "没有可切换的音频输出设备")
                    current = volume.get(prefix + "device_id")
                    index = devices.index(current) + 1 if current in devices else 0
                    device_id = devices[index % len(devices)]
                else:
                    device_id = args.device_id
                if device_id not in devices:
                    raise HTTPException(409, "音频设备暂不可用")
                change = {"device_id": device_id}
                command = AudioDeviceCommand(action=prefix + "audio_device_set", payload=change) if is_remote else None
            if is_remote:
                await dispatch(command)
            else:
                await self.media.set_volume(client, VolumeChange(**{prefix + key: value for key, value in change.items()}))
        elif action_id == "media":
            if is_remote:
                kind = {"toggle": "play_pause", "next": "next", "previous": "previous"}[args.action]
                await dispatch(ButtonCommand(action="media_" + kind))
            else:
                session = (await self.media.state(client)).get("current_session_id")
                if not session:
                    raise HTTPException(409, "没有活跃的媒体会话")
                await self.media.action(client, MediaAction(session_id=session, action=args.action))
        elif action_id == "power":
            if is_remote or platform != "windows":
                raise HTTPException(409, "电源模式仅支持 Windows 主机")
            await asyncio.to_thread(self.power.set_power, args.mode)
        elif action_id == "launcher":
            settings = await asyncio.to_thread(self.settings_now)
            entry = next((item for item in settings.launchers if item.id == args.id), None)
            if entry is None:
                raise HTTPException(404, "找不到该启动项")
            if entry.kind == "url":
                if on_enter:
                    raise HTTPException(422, "场景进入动作不能打开客户端链接")
                return {"effect": "link", "id": entry.id}
            if is_remote:
                raise HTTPException(409, "应用启动项仅在主中心运行")
            await asyncio.to_thread(launch_app, entry, platform)
        elif action_id == "desktop":
            if is_remote:
                await dispatch(ButtonCommand(action="lock" if args.action == "lock" else "display_sleep"), wait=False)
            else:
                await asyncio.to_thread(self.power.confirmed_host_action, args.action)
        elif action_id == "focus":
            return {"effect": "focus", **args.model_dump()}
        elif action_id == "screenshot":
            return {"effect": "screenshot"}
        elif action_id == "plugin":
            value = await self.plugin_call(self.plugins.execute_action, args.plugin_id, args.action_id, args.args)
            return {"value": value}
        return {}
