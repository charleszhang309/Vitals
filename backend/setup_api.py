"""Host configuration over a direct loopback connection."""

import asyncio
import ipaddress
import json
import os
from pathlib import Path
import plistlib
import re
import secrets
import shutil
import socket
import subprocess
import sys
from time import monotonic
from typing import Literal
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, HTTPException, Query, Request
import httpx
import psutil
from pydantic import BaseModel, Field, ValidationError, field_validator
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from .config import (CalendarSource, HealthConfig, LhmConfig, OPENAI_HOSTS, Settings,
                     WebhookConfig, load_settings_snapshot, update_settings_snapshot)
from .control import check_fancontrol_file, local_fan_path, regular_fan_file
from .deck_webhooks import destination_warning
from .health import resolve_export_dir
from .weather import location_by_id, search_locations


LOOPBACK = {"127.0.0.1", "::1"}
HTTP_AUTHORITY = re.compile(r"(?:\[[^\[\]]+\]|[^:\[\]]+)(?::[0-9]+)?")
LISTENER_HOSTS = LOOPBACK | {"0.0.0.0", "::"}
PRIVATE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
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
SERVE_PORT_CONFLICT = "请先关闭 Tailscale Serve，修改端口并重启 Vitals 后再重新开启。"
SERVE_HOST_CONFLICT = "请先关闭 Tailscale Serve，再切换到仅本机模式并重启 Vitals。"
SECTION_FIELDS = {
    "weather": {"city_name", "city_name_en", "latitude", "longitude"},
    "health": {"timezone", "export_dir"},
    "deck": {"folders", "webhooks"},
    "ai": {"model", "base_url", "api_key"},
    "ai_usage": set(AI_USAGE_KEYS),
    "ai_tasks": {"enabled", "codex", "claude_code", "retention_hours", "claude_hooks", "push"},
    "codex_tasks": {"enabled", "devices", "projects"},
    "webhook": {"kind", "device_key", "daily_briefing_time", "bark_url_template", "json_url", "timeout_seconds"},
    "calendar": {"sources"},
    "lhm": {"url", "timeout_seconds", "fan_mapping"},
}


def loopback_ip(host):
    if not isinstance(host, str) or "%" in host:
        return False
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def loopback_host(host):
    return host == "localhost" or loopback_ip(host)


def has_proxy_headers(headers):
    return any(name in {"forwarded", "via", "x-real-ip"} or name.startswith(("x-forwarded-", "tailscale-"))
               for name in headers.keys())


def http_origin(value: str) -> tuple[str, str, int] | None:
    if any(char.isspace() or ord(char) < 32 or char in "?#" for char in value):
        return None
    try:
        authority = urlsplit(value)
        hostname = authority.hostname
        port = authority.port
    except ValueError:
        return None
    if (authority.scheme not in {"http", "https"} or not hostname or authority.username is not None
            or authority.path or not HTTP_AUTHORITY.fullmatch(authority.netloc) or port == 0):
        return None
    default_port = 443 if authority.scheme == "https" else 80
    return authority.scheme, hostname, port or default_port


def direct_setup_request(scope, headers, parse_origin):
    peer = scope.get("client")
    if not peer or not loopback_ip(peer[0]) or len(headers.getlist("host")) != 1 or has_proxy_headers(headers):
        return False
    authority = parse_origin(f'{scope.get("scheme", "http")}://{headers["host"]}')
    if not authority or not loopback_ip(authority[1]):
        return False
    origins = headers.getlist("origin")
    return headers.get("sec-fetch-site") in {None, "none", "same-origin"} and (
        not origins or (len(origins) == 1 and parse_origin(origins[0]) == authority)
    )


class CityMatch(BaseModel):
    id: int | None = None
    name: str = Field(min_length=1, max_length=100)
    name_en: str | None = Field(default=None, min_length=1, max_length=100)
    name_zh: str | None = Field(default=None, min_length=1, max_length=100)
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
        rows = await search_locations(client, query, language, 6)
    except (httpx.HTTPError, asyncio.TimeoutError, ValueError):
        raise HTTPException(502, "暂时无法查询城市，请稍后重试或手动填写") from None

    locations = []
    for row in rows[:6]:
        try:
            locations.append(CityMatch.model_validate(row))
        except ValidationError:
            continue
    return locations


async def localized_cities(client, query, language):
    alternate = "en" if language == "zh" else "zh"

    async def add_names(place):
        setattr(place, f"name_{language}", place.name)
        if place.id is None:
            return
        try:
            translated = await location_by_id(client, place.id, alternate)
        except (httpx.HTTPError, asyncio.TimeoutError, ValueError):
            return
        name = translated.get("name")
        if isinstance(name, str) and 0 < len(name.strip()) <= 100:
            setattr(place, f"name_{alternate}", name.strip())

    results = await city_matches(client, query, language)
    await asyncio.gather(*(add_names(place) for place in results))
    return results


def folder_available(path):
    try:
        return Path(path).is_dir()
    except OSError:
        return False


def config_view(settings: Settings, running: Settings, monitor=None, *, invalid_port=False):
    if "local_only" not in settings.model_fields_set and settings.host == running.host and loopback_host(settings.host):
        settings = settings.model_copy(update={"local_only": running.local_only})
    webhook = settings.webhook
    latest = getattr(monitor, "latest", None) or {}
    return {
        "host": settings.host,
        "local_only": settings.local_only,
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
        "health": {"timezone": settings.health.timezone,
                   "export_dir": str(settings.health.export_dir) if settings.health.export_dir is not None else None,
                   "has_ingest_token": bool(settings.health.ingest_token)},
        "deck": {"folders": [folder.model_dump() | {"available": folder_available(folder.path)} for folder in settings.deck.folders],
                 "webhooks": [entry.model_dump(exclude={"url"}) | {"url_configured": bool(entry.url)}
                              for entry in settings.deck.webhooks]},
        "peripherals_vendor_hid": settings.peripherals_vendor_hid,
        "peripherals_include_phones": settings.peripherals_include_phones,
        "ai": {"model": settings.ai.model, "base_url": str(settings.ai.base_url),
               "has_api_key": bool(settings.ai.api_key)},
        "ai_usage": {f"has_{name}": bool(getattr(settings.ai_usage, name)) for name in AI_USAGE_KEYS},
        "ai_tasks": settings.ai_tasks.model_dump(mode="json"),
        "codex_tasks": settings.codex_tasks.model_dump(mode="json"),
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
                                for section in ("host", "local_only", "port", "upload_limit_mib", "fancontrol_mode_sensor",
                                                "weather", "health", "webhook", "calendar", "agents", "ai_usage")) or any(
            getattr(settings.ai, key) != getattr(running.ai, key) for key in ("api_key", "model", "base_url")
        ),
    }


async def json_object(request, *, allow_empty=False, max_bytes=128 * 1024):
    is_json = request.headers.get("content-type", "").split(";", 1)[0].strip().lower() == "application/json"
    if not is_json and not allow_empty:
        raise HTTPException(415, "请使用 application/json")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > max_bytes:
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


def check_directory(value, field, *, health_export=False):
    if not isinstance(value, str) or len(value) > 1024:
        raise HTTPException(422, f"{field} 须使用本机绝对路径")
    try:
        if health_export:
            return resolve_export_dir(value)
        return regular_fan_file(local_fan_path(value, None), directory=True)
    except ValueError as error:
        raise HTTPException(422, f"{field} {error}") from None
    except OSError:
        raise HTTPException(422, f"{field} 指定的目录不存在或无法访问") from None


def deck_patch(current, updates):
    for key, limit in (("folders", 64), ("webhooks", 32)):
        if key not in updates:
            continue
        rows = updates[key]
        if not isinstance(rows, list) or len(rows) > limit or not all(isinstance(row, dict) for row in rows):
            raise HTTPException(422, "Deck 配置无效，请检查必填项和格式")
        if key == "folders":
            previous = {row["id"]: row["path"] for row in current.get(key, [])}
            for row in rows:
                row_id, path = row.get("id"), row.get("path")
                if not isinstance(row_id, str) or path is None or path != previous.get(row_id):
                    check_directory(path, "deck.folders")
        else:
            previous = {row["id"]: row for row in current.get(key, [])}
            entries = []
            for row in rows:
                prior = previous.get(row["id"], {}) if isinstance(row.get("id"), str) else {}
                entries.append({"url": prior.get("url"), "allow_local": prior.get("allow_local", False), **row})
            updates[key] = entries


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
            if not isinstance(values, str) or (values not in LISTENER_HOSTS and not loopback_ip(values)):
                raise HTTPException(422, "host 须为 0.0.0.0、:: 或本机回环 IP 地址")
            document[section] = values
            if "local_only" not in patch:
                document["local_only"] = loopback_ip(values)
            continue
        if section in {"local_only", "fancontrol_mode_sensor", "peripherals_vendor_hid", "peripherals_include_phones"}:
            if type(values) is not bool:
                raise HTTPException(422, f"{section} 须为布尔值")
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
        if section == "ai_tasks" and isinstance(updates.get("push"), dict):
            updates["push"] = {**current.get("push", {}), **updates["push"]}
        if (section == "weather" and "city_name" in updates and updates["city_name"] != current.get("city_name")
                and "city_name_en" not in updates):
            current.pop("city_name_en", None)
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
        if section == "health" and "export_dir" in updates:
            path = updates["export_dir"]
            if path is None:
                current.pop("export_dir_real", None)
            else:
                updates["export_dir_real"] = str(check_directory(path, "health.export_dir", health_export=True))
        if section == "deck":
            deck_patch(current, updates)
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


def write_config(path, update, *, fallback_port=None, revision=None):
    try:
        return update_settings_snapshot(path, update, fallback_port=fallback_port, revision=revision)
    except ValidationError as error:
        # Avoid returning the submitted values or user-defined dictionary keys.
        section = error.errors(include_input=False)[0]["loc"]
        label = {"weather": "天气", "health": "时区", "ai": "AI", "webhook": "通知", "calendar": "日历", "deck": "Deck ",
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


async def verify_serve_upstream(port, sessions, host="127.0.0.1"):
    if host == "localhost":
        # Serve can select either address family. Prove each possible destination.
        try:
            resolved = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError:
            return False
        addresses = {address[0] for *_, address in resolved}
        if not addresses or not addresses <= LOOPBACK:
            return False
        replies = await asyncio.gather(*(probe_serve_address(port, sessions, ip) for ip in addresses))
        return True in replies and False not in replies
    return await probe_serve_address(port, sessions, host) is True


async def probe_serve_address(port, sessions, host):
    authority = "[::1]" if host == "::1" else "127.0.0.1"
    nonce = secrets.token_hex(16)
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=2) as client:
            async with client.stream("POST", f"http://{authority}:{port}/api/host/challenge",
                                     json={"client_nonce": nonce}) as response:
                if response.status_code != 200:
                    return False
                body = bytearray()
                async for chunk in response.aiter_raw():
                    if len(body) + len(chunk) > 1024:
                        return False
                    body.extend(chunk)
        reply = json.loads(body)
        return isinstance(reply, dict) and sessions.verifies_challenge(nonce, reply)
    except httpx.ConnectError as error:
        # No listener on this family is normal for an IPv4-only hub. A different
        # listener or a timeout must still prevent reporting a verified rule.
        while error is not None:
            if isinstance(error, ConnectionRefusedError):
                return None
            error = error.__cause__ or error.__context__
        return False
    except (httpx.HTTPError, ValueError):
        return False


def tailscale_status(candidates, port):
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
        if result["serve_enabled"]:
            result["https_url"] = f"https://{dns}/"
            result["_upstream"] = urlsplit(root["Proxy"]).hostname
    except (ValueError, OSError, subprocess.TimeoutExpired, AttributeError, TypeError):
        result["error"] = "已连接 Tailscale，但无法读取 Serve HTTPS 设置"
    return exe, result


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

    return write_config(path, update)[0]


def setup_router(path: Path, running: Settings, power, *, health=None, inventory=None, ai_tasks=None, codex=None):
    from .codex_access import list_devices, project_directory

    router = APIRouter(prefix="/api/setup", include_in_schema=False)
    config_lock = asyncio.Lock()
    serve_lock = asyncio.Lock()

    def project(value):
        return project_directory(value, codex.data_dir if codex else path.parent / "data", path)

    @router.get("/codex-tasks/devices")
    async def codex_devices():
        return JSONResponse(await run_in_threadpool(list_devices), headers=PRIVATE)

    @router.post("/codex-tasks/check-project")
    async def check_project(request: Request):
        folder = await run_in_threadpool(project, (await json_object(request)).get("path"))
        return JSONResponse({"path": str(folder), "name": folder.name[:80]}, headers=PRIVATE)

    def read_config():
        try:
            return load_settings_snapshot(path, fallback_port=running.port)
        except (ValueError, OSError):
            raise HTTPException(409, "无法读取主机配置文件") from None

    async def view(settings, request, revision, *, invalid_port=False, ingest_token=None):
        config = await run_in_threadpool(config_view, settings, running, getattr(request.app.state, "monitor", None),
                                         invalid_port=invalid_port)
        listeners = {(running.host, running.port), (settings.host, settings.port)}
        warnings = await asyncio.gather(*(destination_warning(entry, listeners) for entry in settings.deck.webhooks))
        for row, warning in zip(config["deck"]["webhooks"], warnings):
            if warning:
                row["destination_warning"] = warning
        if ingest_token is not None:
            config["ingest_token"] = ingest_token
        return JSONResponse({**config, "revision": revision}, headers=PRIVATE)

    @router.get("/status")
    def status():
        return JSONResponse({"service": "Vitals", "instance": os.environ.get("VITALS_DESKTOP_INSTANCE")}, headers=PRIVATE)

    @router.get("/wizard")
    def wizard_status(request: Request):
        state = request.app.state
        settings, _, _ = read_config()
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
    async def get_config(request: Request):
        settings, invalid_port, revision = await run_in_threadpool(read_config)
        return await view(settings, request, revision, invalid_port=invalid_port)

    @router.get("/health/imports")
    def health_imports():
        status = health.import_status() if health is not None else {"items": [], "last_success_at": None}
        return JSONResponse(status, headers=PRIVATE)

    @router.get("/geocode")
    async def geocode(request: Request, q: str = Query(max_length=100),
                      language: Literal["zh", "en"] = "zh") -> list[CityMatch]:
        query = q.strip()
        if not query:
            raise HTTPException(422, "请输入城市名")
        return await localized_cities(request.app.state.external_client, query, language)

    @router.patch("/config")
    async def patch_config(request: Request):
        values = await json_object(request, max_bytes=384 * 1024)
        revision = values.pop("revision", None)
        if revision is not None and not isinstance(revision, str):
            raise HTTPException(422, "revision 须为字符串")
        health_updates = values.get("health")
        token_action = health_updates.pop("ingest_token_action", None) if isinstance(health_updates, dict) else None
        if token_action not in (None, "generate", "clear"):
            raise HTTPException(422, "请检查此字段的格式。")
        ingest_token = secrets.token_urlsafe(32) if token_action == "generate" else None
        peripheral_keys = {"peripherals_vendor_hid", "peripherals_include_phones"} & values.keys()
        if peripheral_keys and request.app.state.host_platform != "windows":
            raise HTTPException(422, "外设设置仅支持 Windows 主机")

        def update(document, _):
            section_patch(document, values)
            if "projects" in values.get("codex_tasks", {}):
                from .config import CodexTasksConfig
                validated = CodexTasksConfig.model_validate(document["codex_tasks"])
                for row, entry in zip(document["codex_tasks"]["projects"], validated.projects):
                    row["path"] = str(project(entry.path))
            if token_action is not None:
                document["health"]["ingest_token"] = ingest_token
            if "base_url" in values.get("ai", {}):
                url = Settings.model_validate(document).ai.base_url
                if url.scheme != "https" or url.host not in OPENAI_HOSTS or url.port not in (None, 443) or (url.path or "").rstrip("/") != "/v1":
                    raise HTTPException(422, "OpenAI 地址须为官方 HTTPS /v1 接口")

        def save():
            if "fancontrol_exe" not in values:
                return write_config(path, update, fallback_port=running.port, revision=revision)
            with power.lock:
                saved, saved_revision = write_config(path, update, fallback_port=running.port, revision=revision)
                running.fancontrol_exe = saved.fancontrol_exe
                return saved, saved_revision

        async def save_and_apply():
            async with config_lock:
                saved, saved_revision = await run_in_threadpool(save)
                if "codex_tasks" in values and saved.codex_tasks != running.codex_tasks:
                    running.codex_tasks = saved.codex_tasks
                    if codex is not None:
                        await codex.configure(saved.codex_tasks)
                if "lhm" in values and saved.lhm != running.lhm:
                    monitor = getattr(request.app.state, "monitor", None)
                    if monitor is not None:
                        monitor.set_lhm(saved.lhm)
                    else:
                        running.lhm = saved.lhm
                if peripheral_keys and inventory is not None:
                    inventory.set_peripheral_options(saved.peripherals_vendor_hid, saved.peripherals_include_phones)
                if "webhook" in values and ai_tasks is not None:
                    ai_tasks.set_webhook(saved.webhook)
                if "ai_tasks" in values and saved.ai_tasks != running.ai_tasks:
                    if ai_tasks is not None:
                        await ai_tasks.configure(saved.ai_tasks)
                    running.ai_tasks = saved.ai_tasks
            return await view(saved, request, saved_revision, ingest_token=ingest_token)

        listener = {key: values[key] for key in ("port", "host", "local_only") if key in values}
        section_patch({}, listener)
        local_only = listener.get("local_only", loopback_ip(listener.get("host")))
        if "port" not in listener and not local_only:
            return await save_and_apply()
        async with serve_lock:
            # Keep the Serve status check and listener save serialized with Serve toggles.
            _, current = await run_in_threadpool(lambda: tailscale_status(tailscale_candidates(), running.port))
            if current["serve_enabled"]:
                return JSONResponse({"detail": SERVE_HOST_CONFLICT if local_only else SERVE_PORT_CONFLICT,
                                     "code": "tailscale_serve_enabled"},
                                    status_code=409, headers=PRIVATE)
            return await save_and_apply()

    @router.post("/agents/token")
    async def agent_token(request: Request):
        payload = await json_object(request)
        if set(payload) != {"regenerate"} or type(payload["regenerate"]) is not bool:
            raise HTTPException(422, "regenerate 须为布尔值")
        if payload["regenerate"]:
            settings = await run_in_threadpool(save_agent_token, path, overwrite=True)
        else:
            settings, _, _ = await run_in_threadpool(read_config)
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
        settings, _, _ = await run_in_threadpool(read_config)
        config = settings.webhook
        if bark_only and config.kind != "bark":
            raise HTTPException(409, "请先保存并启用 Bark")
        return await tester.deliver(request, config)

    @router.get("/tailscale")
    async def get_tailscale(request: Request):
        sampled = monotonic()
        _, current = await run_in_threadpool(lambda: tailscale_status(tailscale_candidates(), running.port))
        refresh = getattr(request.app.state, "refresh_tailnet_listeners", None)
        if refresh:
            await refresh(current["ip_addresses"] if current["logged_in"] else [], sampled)
        upstream = current.pop("_upstream", "127.0.0.1")
        if current["serve_enabled"] and (running.local_only or not await verify_serve_upstream(
                running.port, request.app.state.host_sessions, upstream)):
            current.update(serve_configured=True, serve_enabled=False, https_url=None,
                           error="Tailscale Serve 更新失败，请检查 HTTPS 设置和本机操作权限")
        return JSONResponse(current, headers=PRIVATE)

    @router.post("/tailscale/serve")
    async def set_serve(request: Request):
        payload = await json_object(request)
        if set(payload) != {"enabled"} or type(payload["enabled"]) is not bool:
            raise HTTPException(422, "enabled 须为布尔值")
        enabled = payload["enabled"]
        async with serve_lock:
            effective_port = running.port
            if enabled:
                saved, invalid_port, _ = await run_in_threadpool(read_config)
                if running.local_only or saved.local_only:
                    raise HTTPException(409, "仅本机模式下不能开启 Tailscale Serve。")
                if invalid_port or saved.port != effective_port:
                    raise HTTPException(409, "端口修改尚未生效，请先重启 Vitals。")
            exe, current = await run_in_threadpool(lambda: tailscale_status(tailscale_candidates(), effective_port))
            if not (exe and current["logged_in"] and current["dns_name"]) or current["error"]:
                raise HTTPException(409, "请启动并登录 Tailscale，在管理后台开启 MagicDNS 和 HTTPS")
            if current["blocked"]:
                raise HTTPException(409, "HTTPS 443 根路径或 Funnel 已由其他规则占用，请先在 Tailscale 中检查")
            upstream = current.pop("_upstream", "127.0.0.1")
            if enabled and not await verify_serve_upstream(effective_port, request.app.state.host_sessions, upstream):
                raise HTTPException(502, "Tailscale Serve 更新失败，请检查 HTTPS 设置和本机操作权限")
            if current["serve_enabled"] != enabled:
                args = ("serve", "--bg", "--https=443", "--set-path=/", str(effective_port) if enabled else "off")
                try:
                    result = await run_in_threadpool(run_tailscale, exe, *args)
                    _, current = await run_in_threadpool(tailscale_status, (exe,), effective_port)
                    if result.returncode or current["serve_enabled"] != enabled or current["error"]:
                        raise OSError("Tailscale Serve did not change")
                    actual = current.pop("_upstream", "127.0.0.1")
                    if enabled and actual != upstream and not await verify_serve_upstream(
                            effective_port, request.app.state.host_sessions, actual):
                        raise OSError("Tailscale Serve upstream did not verify")
                except (OSError, subprocess.TimeoutExpired):
                    raise HTTPException(502, "Tailscale Serve 更新失败，请检查 HTTPS 设置和本机操作权限") from None
            return JSONResponse(current, headers=PRIVATE)

    return router
