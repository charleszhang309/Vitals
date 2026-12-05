"""通过配置白名单切换 Windows 电源计划和可选的风扇配置。"""

import asyncio
import ctypes
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
import logging
import ntpath
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import subprocess
from tempfile import NamedTemporaryFile
from threading import Lock, RLock, Thread
from time import monotonic, sleep, time
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError

from .config import POWER_MODE_NAME, ROOT, ConfigModel, Settings, load_settings_snapshot, save_power_slots, update_settings_snapshot


logger = logging.getLogger(__name__)
power_host_request = ContextVar("power_host_request", default=False)
GUID = re.compile(r"\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b", re.IGNORECASE)
SCHEME_NAME = re.compile(r"\s*(?:\((.*)\)|（(.*)）)\s*(\*)?\s*")
FAN_MODE_FLOORS = {"silent": 30, "balanced": 45, "performance": 0}
OVERLAY_MODES = {"silent": "best_efficiency", "balanced": "balanced", "performance": "best_performance"}
OVERLAY_GUIDS = {
    "best_efficiency": UUID("961cc777-2547-4f9d-8174-7d86181b8a7a"),
    "balanced": UUID(int=0),
    "best_performance": UUID("ded574b5-45a0-4f42-8737-46345c09c238"),
}
OVERLAY_NAMES = {guid: name for name, guid in OVERLAY_GUIDS.items()}
DESKTOP_ACTIONS = {"lock", "display-off", "probe"}


class ModeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: str = Field(min_length=1, max_length=32)


class PowerSlots(BaseModel):
    model_config = ConfigDict(extra="forbid")
    silent: UUID | None
    balanced: UUID | None
    performance: UUID | None
    revision: str | None = None


class CustomPowerMode(ConfigModel):
    guid: UUID | None = None
    fan_profile: str | None = None


class PowerModesUpdate(ConfigModel):
    custom_modes: dict[str, CustomPowerMode] = Field(default_factory=dict, max_length=8)
    fan_profiles: dict[Literal["silent", "balanced", "performance"], str | None] = Field(default_factory=dict)
    revision: str | None = None


def local_fan_path(value, suffix, *, allow_legacy_relative=False):
    if not isinstance(value, (str, Path)):
        raise ValueError(f"须指向 {suffix} 文件")
    raw = str(value).replace("\\", "/")
    if raw.startswith("//") or ".." in raw.split("/"):
        raise ValueError("须使用本机绝对路径，禁止网络路径、设备路径及 ..")
    path = Path(value)
    if suffix and path.suffix.lower() != suffix:
        raise ValueError(f"须指向 {suffix} 文件")
    if not path.is_absolute():
        if not allow_legacy_relative or PureWindowsPath(raw).anchor:
            raise ValueError("须使用本机绝对路径")
        # Anchor old config paths without following redirects before regular_fan_file checks them.
        path = ROOT / path
    if os.name == "nt":
        parts = path.parts[1:]
        is_reserved = getattr(ntpath, "isreserved", lambda part: PureWindowsPath(part).is_reserved())
        if any(":" in part or part.endswith((" ", ".")) or is_reserved(part) for part in parts):
            raise ValueError("须使用本机普通文件路径")
    return path


def check_local_windows_drive(path):
    drive_type = ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(path.anchor))
    if drive_type not in {2, 3, 5, 6}:  # Removable, fixed, optical, and RAM disks.
        raise ValueError("须使用本机磁盘路径")


def regular_fan_file(path, *, directory=False, check_parents=True):
    if os.name == "nt":
        check_local_windows_drive(path)
    # Fan executables and profiles must use absolute paths without redirects.
    components = (*reversed(path.parents), path) if check_parents else (path,)
    for component in components:
        info = component.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("禁止使用符号链接或重解析点")
    if directory and not stat.S_ISDIR(info.st_mode):
        raise ValueError("指定的路径须为目录")
    if not directory and not stat.S_ISREG(info.st_mode):
        raise ValueError("指定的路径须为普通文件")
    return path


def check_fancontrol_file(value, suffix, field):
    if value is None:
        return
    try:
        regular_fan_file(local_fan_path(value, suffix))
    except ValueError as error:
        raise HTTPException(422, f"{field} {error}") from None
    except OSError:
        raise HTTPException(422, f"{field} 指定的文件不存在或无法访问") from None


def parse_modes_update(payload):
    try:
        return PowerModesUpdate.model_validate(payload)
    except ValidationError as error:
        issue = error.errors(include_input=False)[0]
        section, *fields = issue["loc"]
        if section == "custom_modes":
            if issue["type"] == "too_long":
                message = "custom_modes 最多可保存 8 个自定义电源模式"
            elif fields and fields[-1] == "guid":
                message = "custom_modes.guid 须选择有效的 Windows 电源计划 GUID，或留空"
            elif fields and fields[-1] == "fan_profile":
                message = "custom_modes.fan_profile 须指向 .json 文件，或留空"
            else:
                message = "custom_modes 只能包含模式名及其 guid、fan_profile 设置"
        elif section == "fan_profiles":
            message = "fan_profiles 仅支持 silent、balanced、performance，值须为 .json 路径或空值"
        else:
            message = "仅支持 custom_modes 和 fan_profiles 设置"
        raise HTTPException(422, message) from None


class DesktopRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["lock", "display-off", "display-lock", "sleep", "caffeinate-toggle"]
    confirmed: StrictBool = False


class ShutdownRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    minutes: int = Field(strict=True, ge=1, le=1440)
    confirmed: StrictBool = False


def dispatch_desktop(action: str):
    if action not in DESKTOP_ACTIONS:
        raise ValueError("unrecognized desktop action")
    if os.name != "nt":
        raise HTTPException(503, "桌面控制需要 Windows")
    token = f"{int(time()) + 10}-{uuid4().hex}"
    results = ROOT / "data" / ".desktop-actions"
    receipt = results / (token + ".txt")
    powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    # 计划任务使用同一账号的交互令牌。传入值只有内部动作名与限时标识。
    script = ("$ErrorActionPreference='Stop'; $scheduler=New-Object -ComObject 'Schedule.Service'; "
              "$scheduler.Connect(); $task=$scheduler.GetFolder('\\').GetTask('Vitals Desktop Control'); "
              f"$task.Run([string[]]@('{action}','{token}')) | Out-Null")
    try:
        results.mkdir(parents=True, exist_ok=True)
        deadline = monotonic() + 10
        subprocess.run([str(powershell), "-NoProfile", "-NonInteractive", "-Command", script], check=True,
                       capture_output=True, timeout=6, creationflags=subprocess.CREATE_NO_WINDOW)
        while monotonic() < deadline:
            if receipt.is_file():
                if receipt.read_text(encoding="ascii") == "accepted":
                    return
                raise HTTPException(503, "Windows 未接受桌面操作，请检查当前登录会话")
            sleep(0.10)
    except (OSError, subprocess.SubprocessError, UnicodeError) as error:
        logger.info("桌面控制派发失败（%s）", type(error).__name__)
        raise HTTPException(503, "无法启动桌面控制，请确认 Windows 已登录且 Vitals Desktop Control 任务已安装") from None
    finally:
        try:
            receipt.unlink(missing_ok=True)
        except OSError:
            logger.info("未能清理桌面操作结果")
    raise HTTPException(503, "桌面会话未响应，请确认 Windows 已登录且桌面控制任务可用")


def parse_schemes(output: str):
    for line in output.splitlines():
        match = GUID.search(line)
        if match:
            # Windows 的前缀会本地化，使用 GUID 定位计划名。
            name = SCHEME_NAME.fullmatch(line[match.end():])
            yield UUID(match[0]), (name[1] if name[1] is not None else name[2]) if name else None, bool(name and name[3])


def parse_active_scheme(output: str) -> tuple[UUID, str | None]:
    for guid, name, _ in parse_schemes(output):
        return guid, name
    raise ValueError("powercfg 输出中没有 GUID")


def parse_power_plans(output: str) -> list[dict]:
    return [{"guid": str(guid), "name": name, "active": active}
            for guid, name, active in parse_schemes(output) if name is not None]


def power_plans() -> list[dict]:
    plans = parse_power_plans(powercfg("/list"))
    if not plans:
        raise HTTPException(502, "无法解析 Windows 电源计划列表")
    return plans


def power_scheme_revision():
    """Changes when a scheme is added/removed, activated or its display name changes."""
    if os.name != "nt":
        return None
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SYSTEM\CurrentControlSet\Control\Power\User\PowerSchemes") as plans:
            selected, _ = winreg.QueryValueEx(plans, "ActivePowerScheme")
            with winreg.OpenKey(plans, str(UUID(selected))) as active:
                return selected, winreg.QueryInfoKey(plans), winreg.QueryInfoKey(active)
    except (OSError, TypeError, ValueError):
        return None


def powercfg(*args: str) -> str:
    if os.name != "nt":
        raise HTTPException(503, "电源计划控制需要 Windows")
    exe = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "powercfg.exe"
    try:
        result = subprocess.run(
            [str(exe), *args], check=True, capture_output=True, timeout=8,
            encoding="oem", errors="replace", creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired as error:
        logger.warning("powercfg %s 超时", args[0])
        raise HTTPException(504, "Windows 电源计划命令超时") from error
    except (OSError, subprocess.CalledProcessError) as error:
        logger.warning("powercfg %s 失败: %s", args[0], getattr(error, "stderr", None) or error)
        raise HTTPException(503, "Windows 电源计划命令失败，请检查 GUID 和运行权限") from error
    return result.stdout


class OverlayGUID(ctypes.Structure):
    _fields_ = [("data1", ctypes.c_uint32), ("data2", ctypes.c_uint16),
                ("data3", ctypes.c_uint16), ("data4", ctypes.c_ubyte * 8)]


def overlay_state() -> tuple[dict, object | None]:
    unsupported = {"supported": False, "active": None}
    if os.name != "nt":
        return unsupported, None
    try:
        dll = ctypes.WinDLL("powrprof.dll")
        get_overlay = getattr(dll, "PowerGetEffectiveOverlaySchemeId", None)
        if get_overlay is None:
            get_overlay = dll.PowerGetEffectiveOverlayScheme
        set_overlay = dll.PowerSetActiveOverlayScheme
    except (AttributeError, OSError):
        return unsupported, None

    for function in (get_overlay, set_overlay):
        function.argtypes = [ctypes.POINTER(OverlayGUID)]
        function.restype = ctypes.c_uint32
    guid = OverlayGUID()
    if get_overlay(ctypes.byref(guid)) != 0:
        return unsupported, None
    active = OVERLAY_NAMES.get(UUID(bytes_le=bytes(guid)))
    return {"supported": True, "active": active}, set_overlay


def set_power_overlay(set_overlay, name: str):
    guid = OverlayGUID.from_buffer_copy(OVERLAY_GUIDS[name].bytes_le)
    status = set_overlay(ctypes.byref(guid))
    if status != 0:
        logger.warning("Windows 电源模式切换失败: %s", status)
        raise HTTPException(503, "Windows 未能切换电源模式")


def dispatch_fan_profile(exe: Path | None, profile: Path | None) -> dict[str, str]:
    if exe is None or profile is None:
        return {"status": "skipped"}
    try:
        exe = local_fan_path(exe, ".exe", allow_legacy_relative=True)
        profile = local_fan_path(profile, ".json", allow_legacy_relative=True)
        exe = regular_fan_file(exe)
        profile = regular_fan_file(profile)
        # On a personal PC, we trust the owner to control writes to these local paths between validation and launch.
        # FanControl 可能会启动一个长期运行的实例，API 只等待命令派发。
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS if os.name == "nt" else 0
        if os.name == "nt" and os.getenv("VITALS_DESKTOP_JOB") == "1":
            flags |= subprocess.CREATE_BREAKAWAY_FROM_JOB
        process = subprocess.Popen(
            [str(exe), "-c", str(profile)], cwd=exe.parent, creationflags=flags,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
        )
        status = process.poll()
        if status is None:
            Thread(target=process.wait, name="fancontrol-wait", daemon=True).start()
        elif status != 0:
            raise OSError(f"FanControl 退出代码 {status}")
    except (OSError, RuntimeError, ValueError) as error:
        logger.warning("FanControl 派发失败: %s", error)
        return {"status": "failed", "message": "电源计划已切换，FanControl 配置派发失败"}
    return {"status": "dispatched"}


def shutdown_windows():
    exe = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "shutdown.exe"
    subprocess.run([str(exe), "/s", "/t", "0"], check=True, timeout=8, creationflags=subprocess.CREATE_NO_WINDOW)


def update_fan_mode_sensor(path: Path, mode: str | None) -> dict[str, str]:
    # Fan Control 的文件传感器只接收数值；真实温控曲线独立决定散热下限。
    value = f"{FAN_MODE_FLOORS.get(mode, 45)}\n"
    try:
        try:
            if path.read_text(encoding="ascii") == value:
                return {"status": "sensor_updated"}
        except (FileNotFoundError, UnicodeError):
            pass
        temporary = None
        try:
            with NamedTemporaryFile(dir=path.parent, prefix=".fan-mode-", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(value.encode("ascii"))
            temporary.replace(path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    except OSError as error:
        logger.warning("无法更新 FanControl 档位文件（%s）", type(error).__name__)
        return {"status": "failed", "message": "Windows 电源计划已生效，风扇档位文件更新失败"}
    return {"status": "sensor_updated"}


class SceneFanError(HTTPException):
    def __init__(self, observed):
        super().__init__(503, "FanControl 配置派发失败")
        self.observed = observed


class PowerControl:
    def __init__(self, settings: Settings, sensor_file: Path | None = None, config_path: Path | None = None):
        self.settings = settings
        self.sensor_file = sensor_file
        self.config_path = config_path
        self.lock = RLock()
        self.desktop_lock = Lock()
        self.latest: dict | None = None
        self.plan_cache = []
        self.sampled_plan = None
        self.active_scheme_cache = None
        self.dispatched_fan_mode: tuple[str, str, Path, Path] | None = None
        self.shutdown_at: datetime | None = None
        self.shutdown_task: asyncio.Task | None = None

    @staticmethod
    def _slots(modes):
        return {name: modes[name].guid if name in modes else None for name in OVERLAY_MODES}

    def _saved_modes(self):
        if self.config_path is None:
            return self.settings.power_modes, None
        try:
            saved, _, revision = load_settings_snapshot(self.config_path, fallback_port=self.settings.port)
        except (ValueError, OSError):
            raise HTTPException(409, "无法读取电源设置") from None
        return saved.power_modes, revision

    def _power_status(self, guid, name, mode, overlay):
        return {"guid": str(guid), "name": name, "mode": mode, "overlay": overlay,
                "modes": self.available_modes(self.settings.power_modes),
                "vendor_managed_hint": mode is None and not overlay["supported"]}

    def available_modes(self, modes):
        return [key for key, preset in modes.items() if preset.guid is not None or self._fan_only(key, preset)]

    def _fan_only(self, name, preset):
        return (name not in OVERLAY_MODES and preset is not None and preset.guid is None
                and preset.fan_profile is not None and self.sensor_file is None
                and self.settings.fancontrol_exe is not None)

    def _active_fan_mode(self, guid):
        if self.dispatched_fan_mode is None:
            return None
        plan_guid, mode, exe, profile = self.dispatched_fan_mode
        preset = self.settings.power_modes.get(mode)
        if (str(guid) == plan_guid and self._fan_only(mode, preset)
                and self.settings.fancontrol_exe == exe and preset.fan_profile == profile):
            return mode
        self.dispatched_fan_mode = None
        return None

    def _plan_mode(self, guid, overlay, plans):
        if len(plans) == 1 and overlay["active"] is not None:
            return next(key for key, value in OVERLAY_MODES.items() if value == overlay["active"])
        return next((key for key, preset in self.settings.power_modes.items() if preset.guid == guid), None)

    def _refresh_plans(self):
        plans = power_plans()
        self.plan_cache = plans
        self.sampled_plan = None
        return plans

    def list_power_plans(self, response: Response):
        with self.lock:
            plans = self._refresh_plans()
            overlay, _ = overlay_state()
            modes, revision = self._saved_modes()
            response.headers["Cache-Control"] = "no-store"
            return {"plans": plans, "overlay": overlay, "slots": self._slots(modes), "revision": revision}

    def get_power_slots(self, response: Response):
        modes, revision = self._saved_modes()
        response.headers["Cache-Control"] = "no-store"
        return {"slots": self._slots(modes), "revision": revision}

    def get_power_modes(self, response: Response):
        modes, revision = self._saved_modes()
        response.headers["Cache-Control"] = "no-store"
        return {"power_modes": {name: mode.model_dump(mode="json") for name, mode in modes.items()},
                "revision": revision}

    def set_power_slots(self, request: PowerSlots):
        def validate(slots):
            available = {plan["guid"] for plan in power_plans()}
            for name, guid in slots.items():
                if guid is not None and str(guid) not in available:
                    raise HTTPException(422, f"电源档位 {name} 指定的计划不存在")

        slots = request.model_dump(exclude={"revision"})
        with self.lock:
            if self.config_path is None:
                validate(slots)
                raise HTTPException(409, "此服务未指定配置文件，无法保存电源档位")
            try:
                self.settings.power_modes, revision = save_power_slots(self.config_path, slots, validate, revision=request.revision)
            except OSError as error:
                raise HTTPException(503, "无法保存电源档位，请检查配置文件") from error
            self.latest = self.sampled_plan = None
            return {"slots": self._slots(self.settings.power_modes), "revision": revision}

    def set_power_modes(self, payload: dict):
        request = parse_modes_update(payload)
        for name in request.custom_modes:
            if name in OVERLAY_MODES or not POWER_MODE_NAME.fullmatch(name):
                raise HTTPException(422, "自定义模式名须以小写英文字母开头，最多 32 个字符，且不能使用内置档位名")

        with self.lock:
            if self.config_path is None:
                raise HTTPException(409, "此服务未指定配置文件，无法保存电源模式")
            def update(document, previous):
                old_modes = {name: mode.model_dump(mode="json") for name, mode in previous.power_modes.items()}
                changed_guids = {}
                for name, mode in request.custom_modes.items():
                    old = old_modes.get(name, {})
                    if mode.guid is not None and str(mode.guid) != old.get("guid"):
                        changed_guids[name] = str(mode.guid)
                    if mode.fan_profile != old.get("fan_profile"):
                        check_fancontrol_file(mode.fan_profile, ".json", f"custom_modes.{name}.fan_profile")
                if changed_guids:
                    available = {plan["guid"] for plan in power_plans()}
                    for name, guid in changed_guids.items():
                        if guid not in available:
                            raise HTTPException(422, f"custom_modes.{name}.guid 指定的 Windows 电源计划不存在")
                for name, profile in request.fan_profiles.items():
                    if profile != old_modes.get(name, {}).get("fan_profile"):
                        check_fancontrol_file(profile, ".json", f"fan_profiles.{name}")
                modes = {name: mode.model_dump(mode="json") for name, mode in previous.power_modes.items()
                         if name in OVERLAY_MODES or "custom_modes" not in request.model_fields_set}
                modes.update({name: mode.model_dump(mode="json") for name, mode in request.custom_modes.items()})
                for name, profile in request.fan_profiles.items():
                    modes.setdefault(name, {"guid": None})["fan_profile"] = str(profile) if profile is not None else None
                document["power_modes"] = modes

            try:
                saved, revision = update_settings_snapshot(self.config_path, update, revision=request.revision)
                modes = saved.power_modes
            except (ValueError, OSError):
                raise HTTPException(409, "无法保存电源模式，请检查配置文件后重试") from None
            self.settings.power_modes = modes
            if not isinstance(self, MacPowerControl):
                self.latest = self.sampled_plan = None
            return {"power_modes": {name: mode.model_dump(mode="json") for name, mode in modes.items()},
                    "restart_required": False, "revision": revision}

    def active_power(self):
        with self.lock:
            overlay, _ = overlay_state()
            revision = power_scheme_revision() if overlay["active"] is not None else None
            # Without registry metadata one /list supplies both the active GUID
            # and the current plan count, in place of /getactivescheme.
            fallback = overlay["active"] is not None and revision is None
            plans = self._refresh_plans() if fallback else []
            active = next((plan for plan in plans if plan.get("active")), None)
            if active:
                guid, name = UUID(active["guid"]), active["name"]
            elif revision is not None and self.active_scheme_cache and self.active_scheme_cache[0] == revision:
                _, guid, name = self.active_scheme_cache
            else:
                try:
                    guid, name = parse_active_scheme(powercfg("/getactivescheme"))
                except ValueError as error:
                    raise HTTPException(502, "无法解析 Windows 电源计划") from error
                self.active_scheme_cache = (revision, guid, name)
            if not fallback and (name is None or overlay["active"] is not None):
                key = (guid, name, overlay["active"], revision)
                if self.sampled_plan != key:
                    self._refresh_plans()
                    self.sampled_plan = key
                plans = self.plan_cache
            if name is None:
                name = next((plan["name"] for plan in plans if plan["guid"] == str(guid)), None)
                if name is None:
                    self.sampled_plan = None
                    raise HTTPException(502, "无法读取当前 Windows 电源计划名称")
            matching = self._active_fan_mode(guid) or self._plan_mode(guid, overlay, plans)
            self.latest = self._power_status(guid, name, matching, overlay)
            if self.sensor_file is not None:
                update_fan_mode_sensor(self.sensor_file, matching)
            return self.latest

    def scene_power(self, expected, wanted):
        def snapshot():
            state = self.active_power()
            return state["guid"], state["mode"], state["overlay"]["active"]

        with self.lock:
            if snapshot() != expected:
                return None
            if isinstance(wanted, str):
                result = self.set_power(wanted)
                observed = snapshot()
                if result["fan_control"]["status"] == "failed":
                    raise SceneFanError(observed)
                return observed

            guid, mode, overlay = wanted
            if overlay is not None and overlay != expected[2]:
                self.require_overlay_permission(next((key for key, value in OVERLAY_MODES.items() if value == overlay), None), guid)
            if expected[0] != guid:
                powercfg("/setactive", str(UUID(guid)))
            if overlay is not None:
                current, setter = overlay_state()
                if current["active"] != overlay:
                    if setter is None:
                        raise HTTPException(503, "无法恢复 Windows 电源覆盖模式")
                    set_power_overlay(setter, overlay)

            self.dispatched_fan_mode = None
            preset = self.settings.power_modes.get(mode)
            if self.sensor_file is None and preset is not None:
                fan = dispatch_fan_profile(self.settings.fancontrol_exe, preset.fan_profile)
                if fan["status"] == "failed":
                    raise HTTPException(503, "无法恢复 FanControl 配置")
                if fan["status"] == "dispatched" and self._fan_only(mode, preset):
                    self.dispatched_fan_mode = (guid, mode, self.settings.fancontrol_exe, preset.fan_profile)
            observed = snapshot()
            if observed[0] != guid or (overlay is not None and observed[2] != overlay):
                raise HTTPException(503, "Windows 未确认恢复电源计划")
            return observed

    def require_configured_overlay(self, mode):
        preset = self.settings.power_modes.get(mode)
        if mode in OVERLAY_MODES and not power_host_request.get() and not (preset and preset.guid):
            from .host_session import HostOnly
            raise HostOnly()

    def require_overlay_permission(self, mode, guid):
        preset = self.settings.power_modes.get(mode)
        if not power_host_request.get() and (not preset or not preset.guid or str(preset.guid) != str(guid)):
            from .host_session import HostOnly
            raise HostOnly()

    def set_power(self, mode: str):
        with self.lock:
            self.require_configured_overlay(mode)
            plans = self._refresh_plans()
            overlay, set_overlay = overlay_state()
            preset = self.settings.power_modes.get(mode)
            if len(plans) == 1 and set_overlay is not None and mode in OVERLAY_MODES:
                plan = plans[0]
                self.require_overlay_permission(mode, plan["guid"])
                set_power_overlay(set_overlay, OVERLAY_MODES[mode])
                overlay, _ = overlay_state()
                via = "overlay"
            elif self._fan_only(mode, preset):
                plan = next((plan for plan in plans if plan["active"]), None)
                if plan is None:
                    raise HTTPException(503, "无法读取当前 Windows 电源计划")
                via = "fan_profile"
            else:
                if preset is None or preset.guid is None:
                    raise HTTPException(400, "未配置该电源模式")
                guid = str(preset.guid)
                plan = next((plan for plan in plans if plan["guid"] == guid), None)
                if plan is None:
                    raise HTTPException(409, "此电源模式对应的计划不存在")
                powercfg("/setactive", guid)
                overlay, _ = overlay_state()
                via = "plan"
            if self.sensor_file is not None:
                fan = update_fan_mode_sensor(self.sensor_file, mode)
            else:
                fan = dispatch_fan_profile(self.settings.fancontrol_exe, preset.fan_profile if preset else None)
            guid = plan["guid"]
            active_mode = mode
            if via == "fan_profile":
                if fan["status"] == "dispatched":
                    self.dispatched_fan_mode = (guid, mode, self.settings.fancontrol_exe, preset.fan_profile)
                active_mode = self._active_fan_mode(guid) or self._plan_mode(UUID(guid), overlay, plans)
            else:
                self.dispatched_fan_mode = None
            self.latest = self._power_status(guid, plan["name"], active_mode, overlay)
        return {"guid": plan["guid"], "mode": mode, "fan_control": fan, "via": via}

    def confirmed_host_action(self, action: str):
        if action not in {"lock", "display_off", "display_lock", "sleep"}:
            raise HTTPException(422, "不支持此 Windows 桌面操作")
        if not self.desktop_lock.acquire(blocking=False):
            raise HTTPException(409, "有桌面操作正在执行，请稍后重试")
        try:
            if action == "sleep":
                if os.name != "nt":
                    raise HTTPException(503, "休眠控制需要 Windows")
                powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
                script = ("Add-Type -AssemblyName System.Windows.Forms; "
                          "if (-not [Windows.Forms.Application]::SetSuspendState('Suspend', $false, $false)) { exit 1 }")
                try:
                    subprocess.run([str(powershell), "-NoProfile", "-NonInteractive", "-Command", script], check=True,
                                   timeout=15, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
                except (OSError, subprocess.SubprocessError):
                    raise HTTPException(503, "Windows 未接受睡眠请求") from None
            else:
                if action in {"lock", "display_lock"}:
                    dispatch_desktop("lock")
                if action in {"display_off", "display_lock"}:
                    dispatch_desktop("display-off")
        finally:
            self.desktop_lock.release()

    def schedule_shutdown(self, minutes: int) -> str:
        if os.name != "nt":
            raise HTTPException(503, "定时关机需要 Windows")
        if not 1 <= minutes <= 1440:
            raise HTTPException(400, "关机时间必须介于 1 到 1440 分钟")
        if self.shutdown_task is not None and not self.shutdown_task.done():
            raise HTTPException(409, "已有定时关机，请先取消")
        self.shutdown_at = datetime.now(timezone.utc) + timedelta(minutes=minutes)
        self.shutdown_task = asyncio.create_task(self._shutdown_after(minutes * 60), name="scheduled-shutdown")
        return self.shutdown_at.isoformat(timespec="seconds")

    def cancel_shutdown(self):
        if self.shutdown_at is None or self.shutdown_task is None:
            raise HTTPException(404, "没有可以取消的定时关机")
        self.shutdown_at = None
        self.shutdown_task.cancel()
        self.shutdown_task = None

    async def _shutdown_after(self, delay: int):
        await asyncio.sleep(delay)
        self.shutdown_at = None
        try:
            # 等待由 Vitals 负责，避免 Windows 的非零 /t 隐式启用强制关机。
            await asyncio.to_thread(shutdown_windows)
        except (OSError, subprocess.SubprocessError) as error:
            logger.warning("定时关机失败（%s）", type(error).__name__)

    async def close(self):
        task = self.shutdown_task
        if task is not None:
            if self.shutdown_at is not None:
                self.cancel_shutdown()
            await asyncio.gather(task, return_exceptions=True)


class MacPowerControl(PowerControl):
    def __init__(self, settings, config_path=None):
        from mac_agent.macos import Caffeinate

        super().__init__(settings, config_path=config_path)
        self.awake = Caffeinate()
        self.latest = {"guid": None, "name": None, "mode": None, "modes": [],
                       "overlay": {"supported": False, "active": None}, "vendor_managed_hint": False}

    def active_power(self):
        return self.latest

    def set_power(self, mode):
        self.require_configured_overlay(mode)
        raise HTTPException(409, "macOS 不提供 Windows 电源模式")

    def confirmed_host_action(self, action):
        from mac_agent.macos import execute_command

        command = {"lock": "display_lock", "display_off": "display_lock", "display_lock": "display_lock",
                   "sleep": "sleep", "caffeinate_toggle": "caffeinate_toggle"}.get(action)
        if command is None:
            raise HTTPException(422, "不支持此 macOS 桌面操作")
        if not self.desktop_lock.acquire(blocking=False):
            raise HTTPException(409, "有桌面操作正在执行，请稍后重试")
        try:
            execute_command(command, {}, caffeinate=self.awake)
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            raise HTTPException(503, "macOS 未接受桌面操作") from error
        finally:
            self.desktop_lock.release()

    def schedule_shutdown(self, minutes):
        raise HTTPException(503, "本机不支持定时关机")

    async def close(self):
        await asyncio.to_thread(self.awake.close)


def control_router(control: PowerControl) -> APIRouter:
    router = APIRouter(prefix="/api/control", tags=["control"])
    router.add_api_route("/power", control.active_power, methods=["GET"])
    router.add_api_route("/power/plans", control.list_power_plans, methods=["GET"])
    router.add_api_route("/power/slots", control.get_power_slots, methods=["GET"])
    router.add_api_route("/power/modes", control.get_power_modes, methods=["GET"])
    router.add_api_route("/power/slots", control.set_power_slots, methods=["PUT"])
    router.add_api_route("/power/modes", control.set_power_modes, methods=["PUT"])

    @router.post("/power")
    def set_power(request: ModeRequest):
        return control.set_power(request.mode)

    @router.get("/quick")
    async def quick_status():
        when = control.shutdown_at
        status = {"shutdown_at": when.isoformat(timespec="seconds") if when else None}
        if isinstance(control, MacPowerControl):
            status["caffeinate"] = control.awake.active()
        return status

    @router.post("/desktop")
    def desktop(payload: DesktopRequest):
        if payload.action in {"lock", "sleep"} and not payload.confirmed:
            raise HTTPException(409, "请先确认桌面操作")
        control.confirmed_host_action(payload.action.replace("-", "_"))
        result = {"accepted": True, "action": payload.action}
        if isinstance(control, MacPowerControl):
            result["caffeinate"] = control.awake.active()
        return result

    @router.post("/shutdown")
    async def shutdown(payload: ShutdownRequest):
        if not payload.confirmed:
            raise HTTPException(409, "请先确认定时关机")
        return {"shutdown_at": control.schedule_shutdown(payload.minutes)}

    @router.delete("/shutdown")
    async def cancel_shutdown():
        control.cancel_shutdown()
        return {"shutdown_at": None}

    @router.post("/webhook/test")
    async def test_webhook(request: Request):
        config = control.settings.webhook
        result = await request.app.state.notification_test.deliver(request, config)
        if result["code"] == "rate_limited":
            raise HTTPException(429, "通知测试过于频繁，请稍后重试", headers={"Retry-After": "10"})
        if result["code"] == "disabled":
            raise HTTPException(409, "请在服务器配置并启用 Webhook")
        if not result["ok"]:
            raise HTTPException(502, "推送未被接收，请检查服务器的 Webhook 配置")
        return {"sent": True, "provider": config.kind}

    return router
