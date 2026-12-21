"""FastAPI 入口与 Uvicorn 启动配置。"""

import argparse
import asyncio
from contextlib import ExitStack, asynccontextmanager, contextmanager, nullcontext, suppress
from copy import deepcopy
from datetime import datetime
import ipaddress
import logging
import os
from pathlib import Path
import re
import socket
import sys
from threading import Lock, Thread
from time import monotonic
from typing import Literal

from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
import httpx
from pydantic import StrictBool, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
import uvicorn
from websockets.exceptions import ConnectionClosed

from .agents import PROFILE_INTERVAL, AgentRegistry, agents_router, require_agent_token
from .alerts import alerts_router
from .audio_windows import audio_session, stop_audio
from .ai import AiState, DailyBriefing, ai_router
from .ai_tasks_hub import AiTasksHub
from .codex_loopback import LoopbackPeers
from .codex_tasks import CodexTasks, codex_router
from .ai_tools import AiTools
from .ai_usage import AiUsage, UsageLedger, usage_router
from .backup import Backups, PORTABLE_MARKER, backup_router
from .calendar_service import CalendarService, calendar_router
from .config import ConfigChanged, ConfigModel, MIB, ROOT, SamplingMode, Settings, load_settings, update_settings_file
from .deck import DeckStore, deck_router
from .host_features import HostFeatures
from .host_session import (HostOnly, HostSessions, denied, direct, host_only_route, host_router, is_host,
                           pairing_directory, permits_backup_download, startup_sessions)
from .native_inventory import NativeInventory, inventory_router
from .native_control import native_control_router
from .deck_actions import DeckActions
from .deck_plugin_manager import DeckPluginManager, deck_plugin_router
from .deck_icons import deck_icons_router
from .deck_plugins import DeckPluginRegistry
from .control import MacPowerControl, PowerControl, control_router
from .expenses import ExpenseStore, expenses_router
from .health import HealthStore, health_router
from .life import LifeStore, life_router
from .launchers import launchers_router
from .lyrics import LyricsCache
from .media import MacMediaBridge, MediaBridge, media_router
from .monitor import Monitor, host_identity
from .notification_test import NotificationTest
from .rates import RatePins, Rates, rates_router
from .dated_rate_history import DatedRateHistory as RateHistory
from .scratchpad import RECEIPT_COOKIE, Scratchpad, scratchpad_router
from .scratchpad_clipboard import clipboard_router
from .setup_api import (TAILSCALE_ERRORS, direct_setup_request, has_proxy_headers, http_origin, loopback_host, setup_router,
                        tailscale_candidates, tailscale_json, tailscale_status)
from .screenshot import screenshot_router
from .streaming import HubServer
from .tailnet_listeners import TailnetListeners, configure_socket
from .updates import updates_router
from .wallpaper import wallpaper_router
from .weather import Weather, weather_router


TAILNET_V4 = ipaddress.ip_network("100.64.0.0/10")
TAILNET_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")
DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
DISCONNECT_ERRORS = (WebSocketDisconnect, RuntimeError, OSError, ConnectionClosed)
logger = logging.getLogger("backend.main")


class SamplingPreference(ConfigModel):
    mode: SamplingMode


class MetricsClientState(ConfigModel):
    type: Literal["client_state"]
    visible: StrictBool
    active_telemetry: StrictBool


def local_address(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address.is_loopback or address in TAILNET_V4 or address in TAILNET_V6


def tailnet_address(value):
    try:
        address = ipaddress.ip_address(value)
        return address in TAILNET_V4 or address in TAILNET_V6
    except ValueError:
        return False


def running_tailnet():
    deadline = monotonic() + 3
    reason = "Tailscale CLI not found"
    try:
        candidates = tailscale_candidates()
    except OSError as error:
        raise RuntimeError(f"Tailscale CLI discovery failed ({type(error).__name__})") from None
    for exe in candidates:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise RuntimeError("Tailscale status timed out")
        try:
            status = tailscale_json(exe, "status", "--json", timeout=min(3, remaining))
            if status.get("BackendState") != "Running":
                reason = "Tailscale is not running"
                continue
            return status
        except (AttributeError, *TAILSCALE_ERRORS) as error:
            reason = f"Tailscale status failed ({type(error).__name__})"
    raise RuntimeError(reason)


def tailnet_dnsname():
    node = running_tailnet().get("Self")
    name = node.get("DNSName") if isinstance(node, dict) else None
    if isinstance(name, str):
        name = name.lower().rstrip(".")
        if re.fullmatch(r"[a-z0-9-]+\.[a-z0-9-]+\.ts\.net", name):
            return name
    raise RuntimeError("Tailscale status has no valid MagicDNS name")


def trusted_host(value: str, dnsname: str = "") -> bool:
    authority = http_origin(f"http://{value}")
    if not authority:
        return False
    hostname = authority[1].rstrip(".")
    if local_address(hostname) or hostname in {"localhost", socket.gethostname().lower().split(".")[0]}:
        return True
    return bool(dnsname and hostname in {dnsname, dnsname.split(".")[0]})


class FrontendFiles(StaticFiles):
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        # StaticFiles normalizes paths using the host OS separator.
        asset = Path(path).parts[:1] == ("assets",)
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable" if asset else "no-cache"
        return response


class PrivateNetwork:
    def __init__(self, app, local_only=False, port=3993, tailnet_listeners=None, codex=None):
        self.app = app
        self.codex = codex
        self.loopback = None
        self.local_only = local_only
        self.port = port
        self.tailnet_listeners = tailnet_listeners
        self.ingress_lock = asyncio.Lock()
        self.ingress_expires = 0
        self.ingress = {}
        self.dnsname = ""
        self.dns_expires = 0
        self.dns_task = None
        self.dns_error = None

    async def accepts_loopback(self, scope, headers, path):
        peer = scope.get("client")
        if not peer or not local_address(peer[0]) or tailnet_address(peer[0]):
            return True  # Normal ingress rules still apply.
        proxied = has_proxy_headers(headers)
        if not proxied and scope.get("server"):
            # Host proof is bound to the HTTP origin, including on WS upgrades.
            scheme = {"ws": "http", "wss": "https"}.get(scope.get("scheme"), scope.get("scheme", "http"))
            if is_host(Request({**scope, "type": "http", "scheme": scheme})):
                return True
        if self.loopback is None:
            self.loopback = LoopbackPeers()
        verdict = await asyncio.to_thread(self.loopback.resolve, peer, scope.get("server"), proxied, scope)
        if verdict is not None:
            return verdict
        return (scope["type"] == "http" and scope["method"] in ("GET", "HEAD") and (
            path in {"", "/index.html", "/api/setup/status", "/apple-touch-icon.png", "/icon-192.png",
                     "/icon-512.png", "/icon.svg", "/manifest.webmanifest"} or path.startswith("/assets/")))

    async def refresh_dns(self):
        try:
            name = await asyncio.to_thread(tailnet_dnsname)
            if not name:
                raise RuntimeError("Tailscale returned no MagicDNS name")
        except RuntimeError as error:
            reason = str(error)
            if reason != self.dns_error:
                logger.warning("MagicDNS lookup: %s", reason)
            self.dns_error = reason
            self.dns_expires = monotonic() + 15
        else:
            if self.dns_error is not None:
                logger.info("MagicDNS lookup recovered")
            self.dns_error = None
            self.dnsname = name
            self.dns_expires = monotonic() + 60

    def schedule_dns_refresh(self):
        if monotonic() >= self.dns_expires and (self.dns_task is None or self.dns_task.done()):
            self.dns_task = asyncio.create_task(self.refresh_dns(), name="magicdns")

    async def accepts_host(self, host):
        if trusted_host(host):
            return True
        origin = http_origin("http://" + host)
        if not origin or not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+\.ts\.net)?\.?", origin[1]):
            return False
        self.schedule_dns_refresh()
        return trusted_host(host, self.dnsname)

    async def accepts_ingress(self, peer, host, scope, headers):
        proxied = has_proxy_headers(headers)
        if not proxied and ipaddress.ip_address(peer).is_loopback:
            authority = http_origin(f"http://{host}")
            return bool(authority and loopback_host(authority[1]))
        local = scope.get("server")
        if self.local_only or not local or local[1] != self.port:
            return False
        if proxied:
            forwarded = headers.getlist("x-forwarded-for")
            if (not ipaddress.ip_address(peer).is_loopback or local[0] not in {"127.0.0.1", "::1"}
                    or "tailscale-funnel-request" in headers or headers.getlist("x-forwarded-proto") != ["https"]
                    or len(forwarded) != 1 or not tailnet_address(forwarded[0])):
                return False
        elif self.tailnet_listeners is not None:
            return local[0] in self.tailnet_listeners
        elif not tailnet_address(local[0]):
            return False
        if monotonic() >= self.ingress_expires:
            async with self.ingress_lock:
                if monotonic() >= self.ingress_expires:
                    sampled = monotonic()
                    _, self.ingress = await asyncio.to_thread(lambda: tailscale_status(tailscale_candidates(), self.port))
                    self.ingress_expires = monotonic() + (60 if self.ingress["logged_in"] else 5)
                    state = getattr(scope.get("app"), "state", None)
                    refresh = getattr(state, "refresh_tailnet_listeners", None)
                    if refresh:
                        await refresh(self.ingress["ip_addresses"] if self.ingress["logged_in"] else [], sampled)
        if not self.ingress["logged_in"]:
            return False
        if proxied:
            authority = http_origin(f"https://{host}")
            if not (self.ingress["serve_enabled"] and authority and authority[2] == 443
                    and authority[1].rstrip(".") == self.ingress["dns_name"]):
                return False
            scope["vitals.client_ip"] = forwarded[0]
            return True
        return local[0] in self.ingress["ip_addresses"]

    async def __call__(self, scope, receive, send):
        scope_type = scope["type"]
        if scope_type == "lifespan":
            self.schedule_dns_refresh()
            try:
                await self.app(scope, receive, send)
            finally:
                self.dns_task.cancel()
                await asyncio.gather(self.dns_task, return_exceptions=True)
            return
        if scope_type not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return
        peer = scope.get("client")
        headers = Headers(scope=scope)
        host = headers.get("host", "")
        path = scope.get("path", "")
        root_path = scope.get("root_path", "").rstrip("/")
        if root_path and path.startswith(f"{root_path}/"):
            path = path.removeprefix(root_path)
        path = path.rstrip("/")
        codex_route = path == "/api/codex-tasks" or path.startswith("/api/codex-tasks/")
        if scope_type == "http" and (codex_route or path.startswith("/api/setup/codex-tasks/")):
            original_send = send

            async def send(message):
                if message["type"] == "http.response.start":
                    from starlette.datastructures import MutableHeaders
                    MutableHeaders(scope=message)["Cache-Control"] = "no-store"
                await original_send(message)

        if (self.codex and self.codex.hub.windows_host and (self.codex.config.enabled or self.codex.tasks)
                and not await self.accepts_loopback(scope, headers, path)):
            if scope_type == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            else:
                await denied()(scope, receive, send)
            return
        host_only = host_only_route(path, scope.get("method"))
        if host_only or path in {"/api/setup/status", "/api/host/challenge", "/api/host/code", "/api/host/session"}:
            if scope_type == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            elif ((is_host(Request(scope)) or (path == "/api/system/backup" and permits_backup_download(Request(scope))))
                  if host_only else direct_setup_request(scope, headers, http_origin)):
                await self.app(scope, receive, send)
            else:
                await denied()(scope, receive, send)
            return
        if self.local_only:
            authority = http_origin(f"http://{host}")
            if has_proxy_headers(headers) or (authority and authority[1].rstrip(".").endswith(".ts.net")):
                if scope_type == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                else:
                    await JSONResponse({"detail": "仅本机模式下不允许通过代理访问。"}, 403,
                                       headers={"Cache-Control": "no-store"})(scope, receive, send)
                return
        allowed = bool(peer and local_address(peer[0]) and len(headers.getlist("host")) == 1
                       and await self.accepts_ingress(peer[0], host, scope, headers)
                       and ("vitals.client_ip" in scope or await self.accepts_host(host)))
        if allowed and (scope_type == "websocket" or path.startswith("/api/") or headers.get("origin") is not None):
            secure = scope.get("scheme") in {"https", "wss"}
            if "vitals.client_ip" in scope:
                secure = True
            scheme = "https" if secure else "http"
            origins = headers.getlist("origin")
            allowed = headers.get("sec-fetch-site") != "cross-site" and (
                not origins or (len(origins) == 1 and http_origin(origins[0]) == http_origin(f"{scheme}://{host}"))
            )
        if allowed:
            if codex_route:
                scope.setdefault("vitals.client_ip", peer[0])
            # Carry the initiating request through Control, Deck scenes and AI worker threads.
            if scope_type == "http" and scope.get("method") == "POST" and path.startswith(("/api/control/", "/api/deck/", "/api/ai/")):
                from .control import power_host_request
                token = power_host_request.set(is_host(Request(scope)))
                try:
                    await self.app(scope, receive, send)
                finally:
                    power_host_request.reset(token)
            else:
                await self.app(scope, receive, send)
        elif scope_type == "websocket":
            await send({"type": "websocket.close", "code": 1008})
        else:
            response = JSONResponse({"detail": "仅允许本机与 Tailscale 私有网络访问"}, status_code=403)
            await response(scope, receive, send)


async def periodic(label, interval, action, *, initial_delay=0):
    if initial_delay:
        await asyncio.sleep(initial_delay)
    while True:
        try:
            await asyncio.to_thread(action)
        except Exception as error:
            logger.info("%s 本轮未完成（%s）", label, type(error).__name__)
        await asyncio.sleep(interval)


def create_app(settings: Settings | None = None, data_dir: Path = ROOT / "data", static_dir: Path = ROOT / "backend" / "static",
               config_path: Path | None = None, interactive_media: bool = False, publish_desktop_pairing=False,
               tailnet_listeners=None) -> FastAPI:
    if settings is None:
        config_path = config_path or ROOT / "config.json"
        settings = load_settings(config_path, migrate_local_only=True)
    identity = host_identity()
    macos = identity["platform"] == "macos"
    store = Scratchpad(data_dir)
    wallpaper_lock = Lock()
    backups = Backups(store, data_dir, wallpaper_lock, settings.health.timezone)
    health = HealthStore(store.connect, settings.health)
    calendar = CalendarService(settings.calendar, health.zone, store.connect)
    life = LifeStore(store.connect, health.zone)
    agent_auth = require_agent_token(settings.agents)
    agents = AgentRegistry(store.connect)

    def wake_metrics():
        monitor = getattr(app.state, "monitor", None)
        for mailbox in (monitor.subscribers if monitor else ()):
            if mailbox.empty():
                mailbox.put_nowait(None)

    ai_tasks = AiTasksHub(agents, settings.ai_tasks, identity, wake_metrics)
    codex = CodexTasks(settings.codex_tasks, ai_tasks, data_dir, config_path)
    rates = Rates(settings.finance)
    expenses = ExpenseStore(store.connect, health.zone, rates)
    rate_pins = RatePins(store.connect, settings.finance)
    rate_history = RateHistory(rates, store.connect)
    sensor_file = data_dir / "fancontrol-mode.sensor" if settings.fancontrol_mode_sensor else None
    power = (MacPowerControl(settings, config_path) if macos else
             PowerControl(settings, sensor_file=sensor_file, config_path=config_path))
    weather = Weather(settings.weather)
    ai_state = AiState(settings.ai, config_path)
    usage_ledger = UsageLedger(store.connect)
    briefing = DailyBriefing(store, health, weather, calendar, usage_ledger)
    if interactive_media and identity["platform"] == "windows":
        from .media_desktop import InteractiveMediaBridge

        media = InteractiveMediaBridge()
        media_session = media.session
    else:
        media = MacMediaBridge() if macos else MediaBridge()
        media_session = nullcontext
    native_audio_session = audio_session if sys.platform == "win32" else nullcontext
    ai_tools = AiTools(life, health, calendar, rates, store, power, media, agents)
    deck = DeckStore(store.connect)
    plugin_path = (config_path.parent if config_path else ROOT) / "plugins"
    plugins = DeckPluginRegistry(plugin_path, settings.deck.enabled_plugins)

    async def on_peripherals(device_id, rows):
        monitor = getattr(app.state, "monitor", None)
        if monitor is not None:
            await monitor.on_peripherals(device_id, rows)

    inventory = NativeInventory(identity["platform"], agents, vendor_hid=settings.peripherals_vendor_hid,
                                include_phones=settings.peripherals_include_phones, on_peripherals=on_peripherals)
    features = HostFeatures(identity, inventory)
    deck_actions = DeckActions(settings, config_path, identity["platform"], agents, power, media, plugins, inventory, features)
    plugin_manager = DeckPluginManager(plugins, data_dir, ROOT / "plugins", store.connect)

    def initialize_data():
        with backups.restore_on_startup():
            store.initialize()
            health.initialize()
            life.initialize()
            expenses.initialize()
            rate_pins.initialize()
            rate_history.initialize()
            usage_ledger.initialize()
            deck.initialize()
            plugin_manager.initialize()
            agents.restore_profiles(adopt_legacy=not (data_dir / PORTABLE_MARKER).exists())

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.stream_shutdown = asyncio.Event()
        if sys.platform == "win32":
            app.state.stop_audio = stop_audio
        with backups.session(), media_session(), native_audio_session():
            await asyncio.to_thread(initialize_data)
            discovery = pairing_directory(settings.port) if publish_desktop_pairing else None
            app.state.host_sessions = startup_sessions(settings.host, settings.port, data_dir, discovery)
            monitor = HubMonitor(settings, identity, alert_store=store)
            monitor.tailnet = getattr(app.state, "tailnet", None)
            monitor.ai_tasks = ai_tasks
            app.state.monitor = monitor
            async with (httpx.AsyncClient(trust_env=False) as lhm_client, httpx.AsyncClient() as external_client,
                        httpx.AsyncClient(trust_env=False, timeout=4.5) as media_client):
                app.state.external_client = external_client
                app.state.media_client = media_client
                workers = [
                    asyncio.create_task(life.timer.run(), name="focus-timer"),
                    asyncio.create_task(features.run(), name="host-capabilities"),
                    asyncio.create_task(inventory.poll_peripherals(), name="peripherals"),
                    asyncio.create_task(monitor.run(lhm_client, lambda: power.latest), name="metrics"),
                    asyncio.create_task(periodic("电源计划查询", 15, power.active_power), name="power"),
                    asyncio.create_task(periodic("中转站清理", 3600, store.cleanup), name="cleanup"),
                    asyncio.create_task(periodic("数据库维护", 86400, lambda: backups.maintenance(
                        idle=not monitor.subscribers), initial_delay=300), name="database-maintenance"),
                    asyncio.create_task(periodic("Agent 快照保存", PROFILE_INTERVAL, agents.flush_profiles), name="agent-profiles"),
                    asyncio.create_task(rate_history.sample(external_client, rate_pins), name="rate-snapshots"),
                ]
                if health.export_dir is not None:
                    workers.append(asyncio.create_task(periodic("本地健康导入", 120, health.scan), name="health-import"))
                if calendar.sources:
                    workers.append(asyncio.create_task(calendar.run(external_client), name="calendar-sync"))
                if settings.webhook.kind != "disabled":
                    workers.append(asyncio.create_task(monitor.send_notifications(external_client), name="webhook"))
                if settings.webhook.kind == "bark":
                    workers.append(asyncio.create_task(expenses.run_bark(external_client, settings.webhook), name="subscription-bark"))
                if settings.webhook.kind == "bark" and settings.webhook.daily_briefing_time:
                    workers.append(asyncio.create_task(briefing.run_bark(external_client, ai_state, settings.webhook), name="daily-briefing-bark"))
                observer = None
                if sys.platform == "win32" and identity["platform"] == "windows":
                    from .foreground_windows import WindowsForeground
                    observer = WindowsForeground(asyncio.get_running_loop(), lambda value: deck.set_foreground("hub", value))
                elif macos and (dispatch := getattr(app.state, "mac_foreground_dispatch", None)) is not None:
                    from .foreground_macos import MacForeground
                    observer = MacForeground(asyncio.get_running_loop(), lambda value: deck.set_foreground("hub", value), dispatch)
                if observer:
                    observer.start()
                try:
                    ai_tasks.set_webhook(settings.webhook, external_client)
                    await ai_tasks.start()
                    yield
                finally:
                    app.state.stream_shutdown.set()
                    await codex.stop()
                    await ai_tasks.stop()
                    if observer:
                        observer.close()
                    for worker in workers:
                        worker.cancel()
                    await asyncio.gather(*workers, return_exceptions=True)
                    await calendar.close()
                    await deck_actions.close()
                    await ai_tools.close()
                    await power.close()
                    await asyncio.to_thread(agents.flush_profiles)

    app = FastAPI(title="Vitals", lifespan=lifespan, redoc_url=None)
    app.state.host_sessions = HostSessions()
    app.state.stop_codex = codex.begin_shutdown
    app.include_router(host_router())
    app.include_router(codex_router(codex))

    @app.exception_handler(HostOnly)
    async def host_denied(request: Request, error: HostOnly):
        return denied()

    agent_auth.install_error_handler(app)
    app.state.stream_shutdown = asyncio.Event()
    app.state.host_platform = identity["platform"]
    app.state.notification_test = NotificationTest()
    app.add_middleware(PrivateNetwork, local_only=settings.local_only, port=settings.port,
                       tailnet_listeners=tailnet_listeners, codex=codex)

    @app.exception_handler(ConfigChanged)
    async def config_changed(request: Request, error: ConfigChanged):
        return JSONResponse({"detail": "设置已在其他设备上更改，请重新载入。", "code": "config_changed"},
                            status_code=409, headers={"Cache-Control": "no-store"})

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, error: RequestValidationError):
        if getattr(request.scope.get("route"), "name", None) == "heartbeat":
            # A missing heartbeat field can make FastAPI include the whole submitted object as input.
            detail = [{key: issue[key] for key in ("type", "loc", "msg")} for issue in error.errors()]
            return JSONResponse({"detail": detail}, status_code=422)
        return await request_validation_exception_handler(request, error)

    if config_path is not None:
        app.include_router(setup_router(config_path, settings, power, health=health, inventory=inventory,
                                        ai_tasks=ai_tasks, codex=codex))
    app.include_router(control_router(power))
    app.include_router(launchers_router(config_path, settings.launchers, identity["platform"]))
    app.include_router(screenshot_router(agents, agent_auth, identity["platform"]))
    app.state.scratchpad_revision = 0

    def scratchpad_changed():
        app.state.scratchpad_revision += 1
        wake_metrics()

    def scratchpad_device(request):
        claimed = request.headers.get("X-Vitals-Device-Id")
        if claimed == "hub":
            return "hub" if is_host(request) else None
        return agents.receipt_identity(claimed, request.cookies.get(RECEIPT_COOKIE))

    app.include_router(scratchpad_router(store, settings.upload_limit_mib * MIB, agents=agents,
                                         identify=scratchpad_device, on_change=scratchpad_changed))
    app.include_router(clipboard_router(store, agents, agent_auth, identity["platform"]))

    def latest_alert_sample(device):
        if device == "hub":
            monitor = getattr(app.state, "monitor", None)
            return {**((monitor.latest if monitor else None) or {}), "peripherals": [
                p.model_dump(mode="json") for p in inventory.devices.devices]}
        with agents.lock:
            agent = agents.devices.get(device)
            return agent.snapshot if agent else {}

    app.include_router(alerts_router(store, settings, config_path, latest_alert_sample))

    def low_batteries(snapshot):
        levels = {"host": (snapshot.get("battery") or {}).get("percent")}
        for device in snapshot.get("peripherals", []):
            level = device.get("battery")
            if level is None:
                level = min((part["battery"] for key, part in (device.get("parts") or {}).items()
                             if key != "case" and part.get("battery") is not None), default=None)
            levels[device["id"]] = level
        return [key for key, level in levels.items()
                if level is not None and level <= settings.alerts.peripheral_battery_percent]

    @app.get("/api/alerts/ambient")
    async def ambient_batteries(response: Response):
        response.headers["Cache-Control"] = "no-store"
        # Replace Deck's existing hub inventory read with the same cached inventory
        # plus its status. Agent classifications ride on the existing device list.
        inventory_view = (await inventory.peripherals("hub")).model_dump(mode="json")
        monitor = getattr(app.state, "monitor", None)
        snapshot = (monitor.latest if monitor else None) or {}
        return {**inventory_view, "low": low_batteries({"battery": snapshot.get("battery"),
                                                       "peripherals": inventory_view["devices"]})}

    app.include_router(wallpaper_router(data_dir, wallpaper_lock))
    app.include_router(backup_router(backups))

    @app.get("/api/system/info", tags=["system"])
    async def info(request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        monitor = getattr(app.state, "monitor", None)
        if monitor is not None:
            monitor.note_local_request()
        return {**await features.info(), "foreground_app": deck.foreground.get("hub"),
                "focus_revision": life.timer.revision,
                "host_session": is_host(request), "direct_host": config_path is not None and direct(request)}

    app.include_router(inventory_router(inventory, agent_auth))
    app.include_router(native_control_router(deck_actions))
    app.include_router(updates_router(identity["platform"], static_dir / "index.html"))
    app.include_router(health_router(health))
    app.include_router(weather_router(weather))
    app.include_router(calendar_router(calendar))
    app.include_router(agents_router(agents, agent_auth, on_peripherals, deck.set_foreground, low_batteries, ai_tasks=ai_tasks))
    app.include_router(life_router(life, agent_auth, agents))
    app.include_router(rates_router(rates, rate_pins, rate_history, config_path))
    app.include_router(expenses_router(expenses))
    app.include_router(ai_router(ai_state, store, power, briefing, ai_tools))
    app.include_router(usage_router(AiUsage(usage_ledger, settings.ai_usage, health.zone)))
    app.include_router(media_router(media, LyricsCache(store), agents))
    app.include_router(deck_router(deck, deck_actions))
    app.include_router(deck_icons_router(data_dir))
    app.include_router(deck_plugin_router(plugin_manager, is_host))

    sampling_write_lock = asyncio.Lock()

    @app.get("/api/ai-tasks")
    async def get_ai_tasks(response: Response):
        response.headers["Cache-Control"] = "no-store"
        return ai_tasks.refresh()

    @app.get("/api/system/sampling")
    async def get_sampling(response: Response) -> SamplingPreference:
        response.headers["Cache-Control"] = "no-store"
        monitor = getattr(app.state, "monitor", None)
        mode = settings.sampling_mode if monitor is None else monitor.sampling_mode
        return SamplingPreference(mode=mode)

    @app.put("/api/system/sampling")
    async def update_sampling(preference: SamplingPreference) -> SamplingPreference:
        if config_path is None:
            raise HTTPException(409, "此服务未指定配置文件，无法保存采样模式")
        monitor = getattr(app.state, "monitor", None)
        if monitor is None:
            raise HTTPException(503, "硬件监控尚未启动")
        async with sampling_write_lock:
            try:
                await run_in_threadpool(update_settings_file, config_path,
                                        lambda document, _: document.update(sampling_mode=preference.mode))
            except (OSError, ValueError):
                raise HTTPException(409, "无法保存采样模式，请检查服务端配置文件后重试") from None
            monitor.set_sampling_mode(preference.mode)
        return preference

    @app.websocket("/ws/metrics")
    async def metrics(websocket: WebSocket):
        monitor: Monitor = websocket.app.state.monitor
        await websocket.accept()
        queue = monitor.subscribe()

        async def send_snapshots():
            revision = app.state.scratchpad_revision
            sent_ai_tasks = ai_tasks.latest
            if sent_ai_tasks["enabled"] or sent_ai_tasks["codex_tasks_enabled"] or sent_ai_tasks["tasks"]:
                await asyncio.wait_for(websocket.send_json({"type": "ai_tasks", **sent_ai_tasks}), timeout=5)
            while True:
                snapshot = await queue.get()
                if ai_tasks.latest is not sent_ai_tasks:
                    sent_ai_tasks = ai_tasks.latest
                    await asyncio.wait_for(websocket.send_json({"type": "ai_tasks", **sent_ai_tasks}), timeout=5)
                if revision != app.state.scratchpad_revision:
                    revision = app.state.scratchpad_revision
                    await asyncio.wait_for(websocket.send_json({"type": "scratchpad_changed"}), timeout=5)
                if snapshot is not None:
                    frame = {**snapshot, "focus_revision": life.timer.revision}
                    await asyncio.wait_for(websocket.send_json(frame), timeout=5)

        async def receive_client_states():
            while True:
                message = await websocket.receive()
                if message["type"] == "websocket.disconnect":
                    return
                payload = message.get("text")
                if not payload or len(payload) > 256:
                    continue
                try:
                    state = MetricsClientState.model_validate_json(payload)
                except ValidationError:
                    continue
                monitor.set_client_state(queue, visible=state.visible, active_telemetry=state.active_telemetry)

        shutdown = asyncio.create_task(websocket.app.state.stream_shutdown.wait())
        tasks = [asyncio.create_task(send_snapshots()), asyncio.create_task(receive_client_states()), shutdown]
        tasks.append(asyncio.create_task(life.timer.stream(websocket.send_json)))
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            results = await asyncio.gather(*done, return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException) and not isinstance(result, DISCONNECT_ERRORS + (asyncio.TimeoutError,)):
                    raise result
            if shutdown not in done and any(isinstance(result, asyncio.TimeoutError) for result in results):
                # 半开连接的关闭帧也可能卡住，最多等待两秒。
                with suppress(Exception):
                    await asyncio.wait_for(websocket.close(code=1013), timeout=2)
        finally:
            monitor.unsubscribe(queue)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        if shutdown in done:
            with suppress(*DISCONNECT_ERRORS, asyncio.TimeoutError):
                await asyncio.wait_for(websocket.close(code=1012), timeout=0.2)

    if (static_dir / "index.html").is_file():
        app.mount("/", FrontendFiles(directory=static_dir, html=True), name="frontend")
    else:
        @app.get("/", include_in_schema=False)
        def index():
            return {"service": "Vitals", "docs": "/docs"}

    return app


class HubMonitor(Monitor):
    tailnet = None
    ai_tasks = None

    def publish(self, snapshot):
        super().publish(snapshot)
        if self.ai_tasks is not None:
            self.ai_tasks.monitor_tick()
        if self.tailnet is not None:
            self.tailnet.observe_interfaces(snapshot["network"]["interfaces"])


def discover_tailnet_addresses():
    try:
        return running_tailnet().get("TailscaleIPs") or []
    except RuntimeError:
        return []


def selected_tailnet_addresses(host, addresses):
    configured = ipaddress.ip_address(host)
    if not isinstance(addresses, list):
        return set()
    verified = {ipaddress.ip_address(ip) for ip in addresses if isinstance(ip, str) and tailnet_address(ip)}
    return {str(ip) for ip in verified if ip == configured or (configured.is_unspecified and ip.version == configured.version)}


@contextmanager
def bound_sockets(host: str, port: int, desktop: bool = False, *, selected=None):
    # 先占用端口，再启动数据库和后台任务。Windows 需要独占绑定以阻止通配地址与指定接口重复监听。
    hosts = [host]
    if not loopback_host(host):
        if not ipaddress.ip_address(host).is_unspecified and not tailnet_address(host):
            raise OSError("Configured listener is not a Tailscale address")
        if selected is None:
            selected = selected_tailnet_addresses(host, discover_tailnet_addresses())
        hosts = sorted(selected)
    addresses = [addr for value in hosts for addr in
                 socket.getaddrinfo(value, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)]
    bound_hosts = {address[0] for *_, address in addresses}
    # A standalone hub bound to a specific tailnet interface also needs its local redemption origin.
    for loopback, wildcard in (("127.0.0.1", "0.0.0.0"), ("::1", "::")):
        if (desktop or loopback == "127.0.0.1" or ":" in host) and not {loopback, wildcard} & bound_hosts:
            addresses.extend(socket.getaddrinfo(loopback, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP))
    with ExitStack() as resources:
        listeners = []
        for family, kind, protocol, _, address in addresses:
            direct = tailnet_address(address[0]) and selected is not None and address[0] in selected
            if not (ipaddress.ip_address(address[0]).is_loopback or direct):
                raise OSError("Refusing unverified listener address")
            listener = None
            try:
                listener = resources.enter_context(socket.socket(family, kind, protocol))
                configure_socket(listener, (address[0], port, *address[2:]))
            except OSError:
                if direct:
                    if listener is not None:
                        listener.close()
                    continue
                raise
            if port == 0:
                port = listener.getsockname()[1]
            listeners.append(listener)
        yield listeners


def desktop_access_errors(record: logging.LogRecord) -> bool:
    # Uvicorn access records carry peer, method, path, protocol and status.
    if isinstance(record.args, tuple) and len(record.args) == 5:
        peer, method, path, protocol, status = record.args
        if isinstance(status, int):
            if status < 400:
                return False
            record.args = (peer, method, str(path).partition("?")[0], protocol, status)
    return True


class HubLogFormatter(logging.Formatter):
    def format(self, record):
        at = datetime.fromtimestamp(record.created).astimezone().isoformat(timespec="milliseconds")
        prefix = f"{at} {record.levelname} {record.name}: "
        return "\n".join(prefix + line for line in super().format(record).split("\n"))


def main():
    if sys.argv[1:] == ["--claude-hook"]:
        from mac_agent.claude_hook import main as claude_hook_main

        raise SystemExit(claude_hook_main())
    parser = argparse.ArgumentParser(description="Start the Vitals hub")
    parser.add_argument("--config", type=Path, default=ROOT / "config.json")
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data")
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    parser.add_argument("--desktop-stdio", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    handler = logging.StreamHandler()
    handler.setFormatter(HubLogFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    try:
        run_hub(args)
    except ValidationError as error:
        # Validation errors can contain the original configuration, including credentials.
        logger.error("Vitals 启动失败：%s（%d 项配置无效）", type(error).__name__, error.error_count())
        raise SystemExit(1) from None
    except Exception:
        logger.exception("Vitals 启动失败")
        raise SystemExit(1) from None


def run_hub(args):
    settings = load_settings(args.config, port_override=args.port, migrate_local_only=True)
    if args.host is not None:
        settings = Settings.model_validate({**settings.model_dump(), "host": args.host})
    logging.getLogger("httpx").setLevel(logging.WARNING)
    with ExitStack() as resources:
        host = settings.host
        if settings.local_only and not loopback_host(host):
            host = "::1" if ":" in host else "127.0.0.1"
        direct = not loopback_host(host)

        def select(addresses):
            return selected_tailnet_addresses(host, addresses)

        selected = select(discover_tailnet_addresses()) if direct else set()
        try:
            listeners = resources.enter_context(bound_sockets(host, settings.port, desktop=args.desktop_stdio, selected=selected))
        except OSError as error:
            logger.error("Vitals 无法绑定 %s:%s（%s）", settings.host, settings.port, error)
            raise SystemExit(1) from None
        allowed = {s.getsockname()[0] for s in listeners if tailnet_address(s.getsockname()[0])}
        app = create_app(settings, data_dir=args.data_dir.resolve(), config_path=args.config.resolve(),
                         interactive_media=args.desktop_stdio, publish_desktop_pairing=True,
                         tailnet_listeners=allowed)
        log_config = deepcopy(uvicorn.config.LOGGING_CONFIG)
        log_config["formatters"] = {name: {"()": HubLogFormatter} for name in log_config["formatters"]}
        config = uvicorn.Config(
            app, host=settings.host, port=settings.port,
            workers=1, proxy_headers=False, ws_max_size=16 * 1024, ws_ping_interval=20, ws_ping_timeout=20,
            timeout_graceful_shutdown=5 if args.desktop_stdio else None,
            log_config=log_config,
        )
        if args.desktop_stdio:
            logging.getLogger("uvicorn.access").addFilter(desktop_access_errors)
        logger.info("Vitals 正在监听 %s:%s", settings.host, settings.port)
        server = HubServer(config)
        if direct:
            server.tailnet = TailnetListeners(settings.port, discover_tailnet_addresses, select, allowed, selected)
            app.state.tailnet = server.tailnet
        if args.desktop_stdio:
            # The tray owns the write end. EOF also shuts down the hub if the tray crashes.
            def wait_for_desktop():
                os.read(sys.stdin.fileno(), 1)
                server.should_exit = True

            Thread(target=wait_for_desktop, daemon=True, name="desktop-lifetime").start()
        if sys.platform == "darwin":
            from .foreground_macos import run_hub_server

            run_hub_server(server, listeners)
        else:
            server.run(sockets=listeners)


if __name__ == "__main__":
    main()
elif not getattr(sys, "frozen", False):
    app = create_app(publish_desktop_pairing=True)
