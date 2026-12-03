"""Host configuration over a direct loopback connection."""

import asyncio
import json
import logging
import os
from pathlib import Path
import plistlib
import re
import secrets
import shutil
import subprocess
import sys
from typing import Literal
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, HTTPException, Query, Request
import httpx
import psutil
from pydantic import BaseModel, Field, ValidationError, field_validator
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from .config import (CalendarSource, HealthConfig, LhmConfig, OPENAI_HOSTS, ServePortChange, Settings,
                     WebhookConfig, load_saved_settings, update_settings_file)
from .control import check_fancontrol_file


logger = logging.getLogger(__name__)
LOOPBACK = {"127.0.0.1", "::1"}
LISTENER_HOSTS = LOOPBACK | {"0.0.0.0", "::"}
PRIVATE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
MACOS_TAILSCALE_IDS = ("io.tailscale.ipn.macos", "io.tailscale.ipn.macsys")
MACOS_TAILSCALE_EXECUTABLE = ("Contents", "MacOS", "Tailscale")
TAILSCALE_ERRORS = (ValueError, OSError, subprocess.TimeoutExpired)
CALENDAR_SECRETS = {
    "icloud": ("apple_id", "app_password"),
    "google": ("client_id", "client_secret", "refresh_token"),
    "outlook": ("client_id", "client_secret", "refresh_token"),
    "ics": ("url",),
}
CALENDAR_FIELDS = {"id", "name", "type", "color", "writable", "calendar_id", "tenant"}
AI_USAGE_KEYS = ("deepseek_api_key", "openai_admin_key", "anthropic_admin_key")
INTEGER_FIELDS = {"port": (1024, 65535), "upload_limit_mib": (1, 2048)}
# WHATWG Fetch bad ports within the settings endpoint's allowed range.
# https://fetch.spec.whatwg.org/#port-blocking
BROWSER_BLOCKED_PORTS = {1719, 1720, 1723, 2049, 3659, 4045, 4190, 5060, 5061, 6000, 6566,
                         6665, 6666, 6667, 6668, 6669, 6679, 6697, 10080}
SERVE_PORT_CONFLICT = "请先在 Tailscale 中更新或关闭现有的 Serve 规则，再更改 Vitals 端口"
SECTION_FIELDS = {
    "weather": {"city_name", "latitude", "longitude"},
    "health": {"timezone"},
    "ai": {"model", "base_url", "api_key"},
    "ai_usage": set(AI_USAGE_KEYS),
    "webhook": {"kind", "device_key", "daily_briefing_time", "bark_url_template", "json_url", "timeout_seconds"},
    "calendar": {"sources"},
    "lhm": {"url", "timeout_seconds", "fan_mapping"},
}


def direct_setup_request(scope, headers, parse_origin):
    peer = scope.get("client")
    if not peer or peer[0] not in LOOPBACK or len(headers.getlist("host")) != 1:
        return False
    if any(name == "forwarded" or name == "via" or name == "x-real-ip"
           or name.startswith(("x-forwarded-", "tailscale-")) for name in headers.keys()):
        return False
    authority = parse_origin(f'{scope.get("scheme", "http")}://{headers["host"]}')
    if not authority or authority[1] not in LOOPBACK:
        return False
    origins = headers.getlist("origin")
    return headers.get("sec-fetch-site") in {None, "none", "same-origin"} and (
        not origins or (len(origins) == 1 and parse_origin(origins[0]) == authority)
    )


class CityMatch(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    admin1: str | None = None
    country: str | None = None
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    timezone: str

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value):
        return HealthConfig.check_timezone(value)


async def city_matches(client, query, language="zh"):
    try:
        response = await asyncio.wait_for(client.get(
            GEOCODING_URL, params={"name": query, "count": 6, "language": language, "format": "json"}, timeout=5,
        ), timeout=6)
        response.raise_for_status()
        document = response.json()
        rows = document.get("results", []) if isinstance(document, dict) and not document.get("error") else None
        if not isinstance(rows, list):
            raise ValueError("invalid location data")
    except (httpx.HTTPError, TimeoutError, ValueError):
        raise HTTPException(502, "暂时无法查询城市，请稍后重试或手动填写") from None

    locations = []
    for row in rows[:6]:
        try:
            locations.append(CityMatch.model_validate(row))
        except ValidationError:
            continue
    return locations


def config_view(settings: Settings, running: Settings, monitor=None, *, invalid_port=False):
    webhook = settings.webhook
    latest = getattr(monitor, "latest", None) or {}
    return {
        "host": settings.host,
        "port": settings.port,
        "effective_port": running.port,
        "config_error": "已保存的端口无效，当前使用实际监听端口，请保存有效的端口" if invalid_port else None,
        "upload_limit_mib": settings.upload_limit_mib,
        "lhm": settings.lhm.model_dump(mode="json"),
        "lhm_fan_sensor_ids": list(dict.fromkeys(fan["id"] for fan in latest.get("fans", []))),
        "fancontrol_exe": str(settings.fancontrol_exe) if settings.fancontrol_exe is not None else None,
        "fancontrol_mode_sensor": settings.fancontrol_mode_sensor,
        "power_modes": {name: mode.model_dump(mode="json") for name, mode in settings.power_modes.items()},
        "launchers": [launcher.model_dump() for launcher in settings.launchers],
        "weather": settings.weather.model_dump(),
        "health": {"timezone": settings.health.timezone},
        "ai": {"model": settings.ai.model, "base_url": str(settings.ai.base_url),
               "has_api_key": bool(settings.ai.api_key)},
        "ai_usage": {f"has_{name}": bool(getattr(settings.ai_usage, name)) for name in AI_USAGE_KEYS},
        "webhook": {"kind": webhook.kind, "daily_briefing_time": webhook.daily_briefing_time,
                    "has_key": bool(webhook.bark_url_template), "timeout_seconds": webhook.timeout_seconds,
                    "json_url_configured": webhook.json_url is not None,
                    "json_url_host": webhook.json_url.host if webhook.json_url else None},
        "calendar": {"sources": [
            {**source.model_dump(include=CALENDAR_FIELDS), "writable": source.can_write,
             **{f"has_{key}": bool(getattr(source, key)) for key in CALENDAR_SECRETS[source.type]}}
            for source in settings.calendar.sources
        ]},
        "agents": {"has_token": bool(settings.agents.token)},
        "restart_required": any(getattr(settings, section) != getattr(running, section)
                                for section in ("host", "port", "upload_limit_mib", "fancontrol_mode_sensor",
                                                "weather", "health", "webhook", "calendar", "agents", "ai_usage")) or any(
            getattr(settings.ai, key) != getattr(running.ai, key) for key in ("api_key", "model", "base_url")
        ),
    }


async def json_object(request, *, allow_empty=False):
    is_json = request.headers.get("content-type", "").split(";", 1)[0].strip().lower() == "application/json"
    if not is_json and not allow_empty:
        raise HTTPException(415, "请使用 application/json")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > 128 * 1024:
            raise HTTPException(413, "配置请求过大")
        data.extend(chunk)
    if not data and allow_empty:
        return {}
    if not is_json:
        raise HTTPException(415, "请使用 application/json")
    try:
        value = json.loads(data)
        if isinstance(value, dict):
            return value
    except (ValueError, RecursionError):
        pass
    raise HTTPException(422, "配置必须是有效的 JSON 对象")


def section_patch(document, patch):
    for section, values in patch.items():
        if section in INTEGER_FIELDS:
            minimum, maximum = INTEGER_FIELDS[section]
            if type(values) is not int or not minimum <= values <= maximum:
                raise HTTPException(422, f"{section} 须为 {minimum} 至 {maximum} 的整数")
            if section == "port" and values in BROWSER_BLOCKED_PORTS:
                raise HTTPException(422, f"浏览器禁止访问端口 {values}，请选择其他端口")
            document[section] = values
            continue
        if section == "host":
            if not isinstance(values, str) or values not in LISTENER_HOSTS:
                raise HTTPException(422, "host 须为 0.0.0.0、127.0.0.1、:: 或 ::1")
            document[section] = values
            continue
        if section == "fancontrol_mode_sensor":
            if type(values) is not bool:
                raise HTTPException(422, "fancontrol_mode_sensor 须为布尔值")
            document[section] = values
            continue
        if section == "fancontrol_exe":
            check_fancontrol_file(values, ".exe", section)
            document[section] = values
            continue
        if section == "launchers" and isinstance(values, list):
            document["launchers"] = values
            continue
        if section not in SECTION_FIELDS or not isinstance(values, dict) or values.keys() - SECTION_FIELDS[section]:
            raise HTTPException(422, "包含不支持的配置项")
        current = document.setdefault(section, {})
        if section == "calendar":
            if "sources" in values:
                current["sources"] = calendar_patch(current.get("sources", []), values["sources"])
            continue
        updates = values.copy()
        if section == "ai":
            key = updates.pop("api_key", None)
            if key is not None and not isinstance(key, str):
                raise HTTPException(422, "OpenAI API Key 无效")
            if key and key.strip():
                current["api_key"] = key.strip()
        if section == "ai_usage":
            for name, key in updates.items():
                if key is not None and (not isinstance(key, str) or len(key) > 4096):
                    raise HTTPException(422, "AI 用量密钥格式无效")
                if key and key.strip():
                    current[name] = key.strip()
            continue
        if section == "webhook":
            webhook_patch(updates)
        if section == "lhm":
            lhm_patch(updates)
        current.update(updates)


class LhmPatch(LhmConfig):
    timeout_seconds: float = Field(default=1.0, strict=True, ge=0.1, le=1.5)
    fan_mapping: dict[str, Literal["cpu", "gpu", "chassis", "pump"]] = Field(default_factory=dict, max_length=64)


def lhm_patch(updates):
    try:
        LhmPatch.model_validate(updates)
    except ValidationError as error:
        field = error.errors(include_input=False)[0]["loc"][0]
        message = {"url": "lhm.url 须为 HTTP 或 HTTPS 地址",
                   "timeout_seconds": "lhm.timeout_seconds 须为 0.1 至 1.5 秒",
                   "fan_mapping": "lhm.fan_mapping 最多 64 个传感器，类别须为 cpu、gpu、chassis 或 pump"}[field]
        raise HTTPException(422, message) from None
    if any(not sensor.strip() for sensor in updates.get("fan_mapping", {})):
        raise HTTPException(422, "lhm.fan_mapping 的传感器 ID 不能为空")


def webhook_patch(updates):
    device_key = updates.pop("device_key", None)
    if device_key is not None and not isinstance(device_key, str):
        raise HTTPException(422, "Bark Device Key 无效")
    if device_key and device_key.strip():
        if "bark_url_template" in updates:
            raise HTTPException(422, "请只填写 Bark Device Key 或自定义模板中的一项")
        updates["bark_url_template"] = f"https://api.day.app/{quote(device_key.strip(), safe='')}/{{title}}/{{body}}"
    if updates.get("bark_url_template") is not None:
        try:
            WebhookConfig(kind="bark", bark_url_template=updates["bark_url_template"])
        except ValidationError:
            raise HTTPException(422, "Bark 模板须使用 HTTP 或 HTTPS，并包含 {title} 和 {body}") from None
    if "timeout_seconds" in updates:
        timeout = updates["timeout_seconds"]
        if type(timeout) not in (int, float) or not 1 <= timeout <= 30:
            raise HTTPException(422, "webhook.timeout_seconds 须为 1 至 30 秒")


def calendar_patch(existing, sources):
    if not isinstance(sources, list) or len(sources) > 16:
        raise HTTPException(422, "日历源最多 16 个")
    by_id = {source["id"]: source for source in existing}
    updated = []
    for source in sources:
        if (not isinstance(source, dict) or not isinstance(source.get("id"), str)
                or not isinstance(source.get("type"), str) or source["type"] not in CALENDAR_SECRETS):
            raise HTTPException(422, "日历源 ID 或类型无效")
        fields = CALENDAR_SECRETS[source["type"]]
        if source.keys() - (CALENDAR_FIELDS | set(fields)):
            raise HTTPException(422, "日历源包含不支持的字段")
        previous = by_id.get(source["id"], {})
        entry = previous.copy() if previous.get("type") == source["type"] else {}
        entry.update({key: value for key, value in source.items() if key not in fields})
        for key in fields:
            candidate = source.get(key)
            if candidate is not None and not isinstance(candidate, str):
                raise HTTPException(422, "日历凭据格式无效")
            if candidate and candidate.strip():
                entry[key] = candidate.strip()
        if any(not entry.get(key) for key in fields if key != "client_secret" or source["type"] == "google"):
            raise HTTPException(422, "请填写此日历源所需的凭据")
        if source["type"] == "ics":
            try:
                url = urlsplit(entry["url"])
                valid = url.scheme in {"https", "webcal"} and url.hostname and not url.username
            except ValueError:
                valid = False
            if not valid:
                raise HTTPException(422, "ICS 订阅地址须使用 https:// 或 webcal://")
            entry["writable"] = False
        CalendarSource.model_validate(entry)
        updated.append(entry)
    return updated


def write_config(path, update, *, fallback_port=None):
    try:
        return update_settings_file(path, update, fallback_port=fallback_port)
    except ValidationError as error:
        # Avoid returning the submitted values or user-defined dictionary keys.
        section = error.errors(include_input=False)[0]["loc"]
        label = {"weather": "天气", "health": "时区", "ai": "AI", "webhook": "通知", "calendar": "日历",
                 "launchers": "快捷启动"}.get(
            section[0] if section else None, "主机")
        raise HTTPException(422, f"{label}配置无效，请检查必填项和格式") from None
    except (ValueError, OSError):
        raise HTTPException(409, "无法更新配置文件，请检查文件权限或重新打开设置") from None


def running_macos_tailscale():
    try:
        processes = subprocess.run(["/bin/ps", "-axww", "-o", "comm="], capture_output=True,
                                   text=True, encoding="utf-8", errors="replace", timeout=2, check=True)
    except (OSError, subprocess.SubprocessError):
        return
    for line in processes.stdout.splitlines():
        path = Path(line.strip())
        if not path.is_absolute() or path.parts[-3:] != MACOS_TAILSCALE_EXECUTABLE:
            continue
        bundle = path.parents[2]
        if bundle.suffix != ".app":
            continue
        try:
            with (bundle / "Contents" / "Info.plist").open("rb") as source:
                info = plistlib.load(source)
        except (OSError, ValueError):
            continue
        if isinstance(info, dict) and info.get("CFBundleIdentifier") in MACOS_TAILSCALE_IDS:
            yield path


def tailscale_candidates():
    if sys.platform == "darwin":
        app_paths = (directory.joinpath("Tailscale.app", *MACOS_TAILSCALE_EXECUTABLE)
                     for directory in (Path("/Applications"), Path.home() / "Applications"))
        path_entries = (Path(directory) / "tailscale" for directory in os.get_exec_path() if Path(directory).is_absolute())
        candidates = (*running_macos_tailscale(), *app_paths, Path("/opt/homebrew/bin/tailscale"),
                      Path("/usr/local/bin/tailscale"), *path_entries)
        return tuple(str(path) for path in dict.fromkeys(candidates) if path.is_file() and os.access(path, os.X_OK))
    if os.name == "nt":
        for key in ("ProgramFiles", "ProgramFiles(x86)"):
            if root := os.environ.get(key):
                path = Path(root) / "Tailscale" / "tailscale.exe"
                if path.is_file():
                    return (str(path),)
    found = shutil.which("tailscale")
    return (found,) if found else ()


def run_tailscale(exe, *args, timeout=None):
    macos = sys.platform == "darwin"
    # Finder launches the sidecar without shell indicators. The bundled CLI
    # otherwise starts the GUI and may return an error as stdout with exit 0.
    env = {**os.environ, "TAILSCALE_BE_CLI": "1"} if macos else None
    read_only = args in {("status", "--json"), ("serve", "status", "--json")}
    return subprocess.run([exe, *args], capture_output=True, stdin=subprocess.DEVNULL,
                          text=True, encoding="utf-8", errors="replace", env=env,
                          timeout=timeout if timeout is not None else (5 if macos and read_only else 15),
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def tailscale_json(exe, *args, **options):
    result = run_tailscale(exe, *args, **options)
    if result.returncode != 0:
        raise OSError("Tailscale command failed")
    document = json.loads(result.stdout)
    if document is None:  # serve status returns null when unconfigured.
        return {}
    if not isinstance(document, dict):
        raise ValueError("Invalid Tailscale status")
    return document


def proxy_matches(handler, port):
    return handler.get("Proxy") in {f"http://{host}:{port}{slash}"
                                    for host in ("127.0.0.1", "localhost") for slash in ("", "/")}


def tailscale_status(candidates, port, *, port_change=False):
    result = {"installed": bool(candidates), "logged_in": False, "ip_addresses": [], "dns_name": None,
              "serve_enabled": False, "https_url": None, "blocked": False, "error": None}
    for exe in candidates:
        try:
            status = tailscale_json(exe, "status", "--json")
            state, node, ips = status.get("BackendState"), status.get("Self"), status.get("TailscaleIPs")
            if not isinstance(state, str) or not state or (node is not None and not isinstance(node, dict)):
                continue
            if ips is not None and (not isinstance(ips, list) or any(not isinstance(ip, str) for ip in ips)):
                continue
        except TAILSCALE_ERRORS:
            continue
        break
    else:
        if candidates:
            result["error"] = "无法读取 Tailscale 状态，请确认本机客户端正在运行"
        return None, result

    node = node or {}
    result["logged_in"] = state == "Running" and node.get("Online") is True
    result["ip_addresses"] = ips or []
    dns = node.get("DNSName")
    dns = dns.lower().rstrip(".") if isinstance(dns, str) else ""
    if re.fullmatch(r"[a-z0-9-]+\.[a-z0-9-]+\.ts\.net", dns):
        result["dns_name"] = dns
    if not result["logged_in"] or not result["dns_name"]:
        return exe, result
    try:
        config = tailscale_json(exe, "serve", "status", "--json")
        authority = f"{dns}:443"
        handlers = ((config.get("Web") or {}).get(authority) or {}).get("Handlers") or {}
        root = handlers.get("/")
        listener = (config.get("TCP") or {}).get("443") or {}
        public = (config.get("AllowFunnel") or {}).get(authority)
        result["serve_enabled"] = bool(root is not None and proxy_matches(root, port) and listener.get("HTTPS") and not public)
        result["blocked"] = bool(public or (root is not None and not result["serve_enabled"])
                                 or (listener and not listener.get("HTTPS")))
        if port_change and not result["serve_enabled"]:
            result["blocked"] |= any(config.get(key) for key in ("TCP", "Web", "AllowFunnel", "Foreground", "Services"))
        if result["serve_enabled"]:
            result["https_url"] = f"https://{dns}/"
    except (ValueError, OSError, subprocess.TimeoutExpired, AttributeError, TypeError):
        result["error"] = "已连接 Tailscale，但无法读取 Serve HTTPS 设置"
    return exe, result


def stage_serve_port_change(document, previous, merged, running_port, *, desktop):
    new_port = merged.port
    if new_port == running_port:
        document.pop("serve_port_change", None)
        return
    if new_port == previous.port:
        return
    _, current = tailscale_status(tailscale_candidates(), running_port, port_change=True)
    if (current["blocked"] or current["error"]
            or current["installed"] and not (current["logged_in"] and current["dns_name"])):
        raise HTTPException(409, SERVE_PORT_CONFLICT)
    if current["serve_enabled"]:
        if not desktop and merged.host not in {"0.0.0.0", "127.0.0.1", "localhost"}:
            raise HTTPException(409, "Serve 需要 IPv4 回环监听，请先更新或关闭 Serve，再更改 Vitals 端口")
        document["serve_port_change"] = ServePortChange(
            old_port=running_port, new_port=new_port, dns_name=current["dns_name"],
        ).model_dump()
    else:
        document.pop("serve_port_change", None)


def apply_serve_port_change(path: Path, running: Settings):
    pending = running.serve_port_change
    if pending is None or running.port != pending.new_port:
        return

    def update(document, previous):
        if previous.serve_port_change != pending or previous.port != running.port:
            return
        exe, current = tailscale_status(tailscale_candidates(), pending.old_port)
        if not exe or current["error"] or not (current["logged_in"] and current["dns_name"]):
            raise OSError("Tailscale Serve status unavailable")
        # Respect changes made outside Vitals since the port was saved.
        if current["dns_name"] == pending.dns_name and current["serve_enabled"]:
            result = run_tailscale(exe, "serve", "--bg", str(pending.new_port))
            _, updated = tailscale_status((exe,), pending.new_port)
            if result.returncode or updated["error"] or not updated["serve_enabled"]:
                raise OSError("Tailscale Serve retarget failed")
        document.pop("serve_port_change", None)

    try:
        update_settings_file(path, update)
    except TAILSCALE_ERRORS as error:
        # Keep the pending change for a later restart when the daemon is reachable.
        logger.warning("Tailscale Serve 端口更新未完成（%s）", type(error).__name__)


def lhm_status(platform, monitor):
    if platform != "windows":
        return "not_applicable"
    latest = getattr(monitor, "latest", None)
    if latest and latest.get("lhm_connected"):
        return "connected"
    try:
        for process in psutil.process_iter(["name"]):
            if (process.info["name"] or "").casefold() == "librehardwaremonitor.exe":
                return "running"
    except (psutil.Error, OSError):
        return "unknown"
    return "not_running"


def save_agent_token(path, *, overwrite):
    def update(document, previous):
        if overwrite or not previous.agents.token:
            document.setdefault("agents", {})["token"] = secrets.token_urlsafe(32)

    return write_config(path, update)


def setup_router(path: Path, running: Settings, power, serve_lock: asyncio.Lock, *, desktop=False):
    router = APIRouter(prefix="/api/setup", include_in_schema=False)
    config_lock = asyncio.Lock()

    def read_config():
        try:
            return load_saved_settings(path, running.port)
        except (ValueError, OSError):
            raise HTTPException(409, "无法读取主机配置文件") from None

    def view(settings, request, *, invalid_port=False):
        return JSONResponse(config_view(settings, running, getattr(request.app.state, "monitor", None),
                                        invalid_port=invalid_port), headers=PRIVATE)

    @router.get("/status")
    def status():
        return JSONResponse({"service": "Vitals", "instance": os.environ.get("VITALS_DESKTOP_INSTANCE")}, headers=PRIVATE)

    @router.get("/wizard")
    def wizard_status(request: Request):
        state = request.app.state
        settings, _ = read_config()
        defaults = Settings()
        return JSONResponse({
            "initialized": settings != defaults,
            "has_token": bool(settings.agents.token),
            "lhm": lhm_status(state.host_platform, getattr(state, "monitor", None)),
            "weather": settings.weather.model_dump(),
            "weather_is_default": settings.weather == defaults.weather,
            "timezone": settings.health.timezone,
            "timezone_is_default": settings.health.timezone == defaults.health.timezone,
        }, headers=PRIVATE)

    @router.post("/wizard/provision")
    async def wizard_provision(request: Request):
        if await json_object(request):
            raise HTTPException(422, "初始化请求须为空对象")
        settings = await run_in_threadpool(save_agent_token, path, overwrite=False)
        return JSONResponse({"has_token": bool(settings.agents.token),
                             "restart_required": settings.agents != running.agents}, headers=PRIVATE)

    @router.get("/config")
    def get_config(request: Request):
        settings, invalid_port = read_config()
        return view(settings, request, invalid_port=invalid_port)

    @router.get("/geocode")
    async def geocode(request: Request, q: str = Query(max_length=100),
                      language: Literal["zh", "en"] = "zh") -> list[CityMatch]:
        query = q.strip()
        if not query:
            raise HTTPException(422, "请输入城市名")
        return await city_matches(request.app.state.external_client, query, language)

    @router.patch("/config")
    async def patch_config(request: Request):
        values = await json_object(request)

        def update(document, previous):
            section_patch(document, values)
            if "port" not in values and "base_url" not in values.get("ai", {}):
                return
            merged = Settings.model_validate(document)
            if "base_url" in values.get("ai", {}):
                url = merged.ai.base_url
                if url.scheme != "https" or url.host not in OPENAI_HOSTS or url.port not in (None, 443) or (url.path or "").rstrip("/") != "/v1":
                    raise HTTPException(422, "OpenAI 地址须为官方 HTTPS /v1 接口")
            if "port" in values:
                stage_serve_port_change(document, previous, merged, running.port, desktop=desktop)

        def save():
            if "fancontrol_exe" not in values:
                return write_config(path, update, fallback_port=running.port)
            with power.lock:
                saved = write_config(path, update, fallback_port=running.port)
                running.fancontrol_exe = saved.fancontrol_exe
                return saved

        async with config_lock:
            if "port" in values:
                async with serve_lock:
                    saved = await run_in_threadpool(save)
            else:
                saved = await run_in_threadpool(save)
            if "lhm" in values and saved.lhm != running.lhm:
                monitor = getattr(request.app.state, "monitor", None)
                if monitor is not None:
                    monitor.set_lhm(saved.lhm)
                else:
                    running.lhm = saved.lhm
            return view(saved, request)

    @router.post("/agents/token")
    async def agent_token(request: Request):
        payload = await json_object(request)
        if set(payload) != {"regenerate"} or type(payload["regenerate"]) is not bool:
            raise HTTPException(422, "regenerate 须为布尔值")
        if payload["regenerate"]:
            settings = await run_in_threadpool(save_agent_token, path, overwrite=True)
        else:
            settings, _ = await run_in_threadpool(read_config)
        token = settings.agents.token
        return JSONResponse({"token": token.get_secret_value() if token else None,
                             "restart_required": settings.agents != running.agents}, headers=PRIVATE)

    @router.post("/webhook/test")
    async def test_bark(request: Request):
        await json_object(request)
        result = await test_notification(request, bark_only=True)
        if not result["ok"]:
            if result["code"] == "rate_limited":
                raise HTTPException(429, "通知测试过于频繁，请稍后重试", headers={"Retry-After": "10"})
            raise HTTPException(502, "Bark 未接受推送，请检查 Device Key 或连接")
        return JSONResponse({"sent": True}, headers=PRIVATE)

    @router.post("/notifications/test")
    async def test_saved_notifications(request: Request):
        if await json_object(request, allow_empty=True):
            raise HTTPException(422, "通知测试请求须为空对象")
        result = await test_notification(request)
        status = {"disabled": 409, "rate_limited": 429, "timeout": 502, "delivery_failed": 502}.get(result["code"], 200)
        headers = {**PRIVATE, "Retry-After": "10"} if status == 429 else PRIVATE
        return JSONResponse(result, status_code=status, headers=headers)

    async def test_notification(request, *, bark_only=False):
        tester = request.app.state.notification_test
        if tester.rate_limited():
            return {"ok": False, "code": "rate_limited"}
        settings, _ = await run_in_threadpool(read_config)
        config = settings.webhook
        if bark_only and config.kind != "bark":
            raise HTTPException(409, "请先保存并启用 Bark")
        return await tester.deliver(request, config)

    @router.get("/tailscale")
    def get_tailscale():
        _, current = tailscale_status(tailscale_candidates(), running.port)
        return JSONResponse(current, headers=PRIVATE)

    @router.post("/tailscale/serve")
    async def set_serve(request: Request):
        payload = await json_object(request)
        if set(payload) != {"enabled"} or type(payload["enabled"]) is not bool:
            raise HTTPException(422, "enabled 须为布尔值")
        enabled = payload["enabled"]
        async with serve_lock:
            exe, current = await run_in_threadpool(lambda: tailscale_status(tailscale_candidates(), running.port))
            if not (exe and current["logged_in"] and current["dns_name"]) or current["error"]:
                raise HTTPException(409, "请启动并登录 Tailscale，在管理后台开启 MagicDNS 和 HTTPS")
            if current["blocked"]:
                raise HTTPException(409, "HTTPS 443 根路径或 Funnel 已由其他规则占用，请先在 Tailscale 中检查")
            if current["serve_enabled"] != enabled:
                args = ["serve", "--bg", str(running.port)] if enabled else ["serve", "--bg", "--https=443", "off"]
                try:
                    result = await run_in_threadpool(run_tailscale, exe, *args)
                    _, current = await run_in_threadpool(tailscale_status, (exe,), running.port)
                    if result.returncode or current["serve_enabled"] != enabled or current["error"]:
                        raise OSError("Tailscale Serve did not change")
                except (OSError, subprocess.TimeoutExpired):
                    raise HTTPException(502, "Tailscale Serve 更新失败，请检查 HTTPS 设置和本机操作权限") from None
            return JSONResponse(current, headers=PRIVATE)

    return router
