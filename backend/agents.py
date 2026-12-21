"""远程设备快照、一次性指令下发及共享 Agent 鉴权。"""

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
from hmac import compare_digest
from io import BytesIO
import json
import logging
import re
from secrets import token_hex, token_urlsafe
from threading import Lock
from time import monotonic, time
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, IPvAnyAddress, StrictBool, StringConstraints, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from mac_agent.keyboard_policy import DISABLED, NOT_GRANTED
from mac_agent.clipboard_transfer import TEXT_BYTES, checked_text
from mac_agent.scene_control import audio_level
from .ai_tasks_hub import (
    HOST_DEVICE_ID, OFFLINE_STALE_SECONDS, AgentReport, age_tasks, agent_config, parse_agent_report, retain_tasks,
)
from .command_limits import BurstLimit
from .config import DEVICE_PATTERN
from .control_models import DisplayList
from .inventory_models import APPS_UPLOAD_VERSION, AgentPeripheral, live_peripherals
from .host_session import is_host, require_host
from .streaming import EventStreamResponse
from mac_agent.deck_url import validate_url
from .lyrics import metadata_track_id
from . import updates


OFFLINE_AFTER = 15
PROFILE_INTERVAL = 15
RESULT_TIMEOUT = 60
KEEPALIVE_SECONDS = 20
STREAM_FALLBACK_DELAY = 0.75
MAX_DEVICES = 32
MAX_COMMANDS = 32
MAX_LATE_SCENE_COMMANDS = 128
SCENE_RECEIPT_TTL = 48 * 3600
SCENE_COMMAND_CAPABILITY = "scene_commands_v1"
SCENE_VALIDITY_SECONDS = 6
HASH_PATTERN = r"^[a-f0-9]{64}$"
MAX_ARTWORK = 512 * 1024
HUB_DEVICE_ID = "hub"
DECK_CAPABILITY_ERRORS = {
    "open_url": "此设备不支持打开网址",
    "keep_awake": "此设备不支持保持唤醒",
    "clipboard_set": "此设备不支持剪贴板写入",
}
NATIVE_COMMAND_CAPABILITIES = {
    "scene_read": ("scene_control_v2", "请更新 Mac Agent 以使用场景恢复"),
    "scene_write": ("scene_control_v2", "请更新 Mac Agent 以使用场景恢复"),
    "apps_sync": ("apps", "该设备不支持应用列表"),
    "app_launch": ("app_launch", "该设备不支持启动应用"),
    "brightness_get": ("brightness", "该设备不支持亮度控制"),
    "brightness": ("brightness", "该设备不支持亮度控制"),
    "appearance": ("appearance_toggle", "该设备不支持外观切换"),
    "dnd": ("dnd_toggle", "该设备不支持勿扰模式"),
    "open_folder": ("open_folder", "该设备不支持打开文件夹"),
}
DeviceId = Annotated[str, Path(pattern=DEVICE_PATTERN)]
Digest = Annotated[str, StringConstraints(pattern=HASH_PATTERN)]
DeviceUID = Annotated[str, StringConstraints(min_length=1, max_length=256)]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Percent = Annotated[float, Field(ge=0, le=100, allow_inf_nan=False)]
Bytes = Annotated[int, Field(ge=0, strict=True)]
Speed = Annotated[float, Field(ge=0, allow_inf_nan=False)]
bearer = HTTPBearer(auto_error=False)
logger = logging.getLogger(__name__)


class DeviceAccessError(HTTPException):
    def __init__(self, status, detail, code):
        super().__init__(status, detail, headers={"WWW-Authenticate": "Bearer"} if status == 401 else {})
        self.code = code
        if code in {"device_revoked", "device_not_enrolled"}:
            self.headers["X-Vitals-Pairing"] = code


async def device_access_error(request, error):
    return JSONResponse({"detail": error.detail, "code": error.code}, error.status_code,
                        headers={"Cache-Control": "no-store", **error.headers})


class AgentAuthentication:
    def __init__(self, config):
        self.shared = config.token.get_secret_value().encode() if config.token else b""
        self.registry = None

    def install_error_handler(self, app):
        app.add_exception_handler(DeviceAccessError, device_access_error)

    def __call__(self, request: Request, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]):
        token = credentials.credentials.encode() if credentials else b""
        shared = bool(self.shared and compare_digest(token, self.shared))
        device_id = request.path_params.get("device_id")
        route = request.scope["route"].path.rsplit("/", 1)[-1]
        if route == "enroll" and shared:
            return None
        if self.registry is not None:
            digest = sha256(token).hexdigest()
            with self.registry.lock:
                profile = self.registry.enrollments.get(device_id)
                if not profile and device_id and self.registry.is_revoked(device_id):
                    raise DeviceAccessError(403, "Agent token 无效", "device_revoked")
                if profile and profile.token_hash and compare_digest(digest, profile.token_hash):
                    if profile.kind != "viewer" or route in {"receipt-code", "enroll"}:
                        return profile.token_hash
                    raise HTTPException(403, "无法确认本机设备身份")
                # Reminders sync has no device ID or device-scoped resources in its payload.
                if device_id is None and digest in self.registry.agent_hashes:
                    return
                if self.shared and token and device_id and not profile and not shared and route != "enroll":
                    raise DeviceAccessError(401, "Agent token 无效", "device_not_enrolled")
                if shared:
                    if device_id is None or (device_id in self.registry.legacy_ids and not profile and route != "receipt-code"):
                        return
                    raise DeviceAccessError(401, "Agent token 无效", "device_token_required")
        if not self.shared:
            raise HTTPException(503, "尚未配置 Agent token")
        raise HTTPException(401, "Agent token 无效", headers={"WWW-Authenticate": "Bearer"})


def require_agent_token(config):
    return AgentAuthentication(config)


class EnrollmentRequest(BaseModel):
    kind: Literal["agent", "viewer"]
    name: Label


@dataclass
class Enrollment:
    kind: str
    name: str
    token_hash: str | None
    receipt_session_hash: str | None = None
    receipt_code: tuple[str, float] | None = None
    receipt_code_rate: BurstLimit = field(default_factory=lambda: BurstLimit(3, window_seconds=60))


class Battery(BaseModel):
    percent: Percent
    charging: StrictBool
    state: Literal["charging", "charged", "discharging", "not_charging", "unknown"] | None = None
    minutes_left: Annotated[int, Field(ge=0, strict=True)] | None = None
    cycle_count: Bytes | None = None
    health_percent: Percent | None = None
    temperature_c: Annotated[float, Field(ge=-50, le=100, allow_inf_nan=False)] | None = None


class CPU(BaseModel):
    usage_percent: Percent
    name: Label | None = None
    physical_cores: Bytes | None = None
    logical_cores: Bytes | None = None


class Memory(BaseModel):
    used_bytes: Bytes
    total_bytes: Bytes
    percent: Percent
    available_bytes: Bytes | None = None


class Disk(BaseModel):
    mountpoint: Label
    name: Label | None = None
    free_bytes: Bytes
    total_bytes: Bytes


class NetworkInterface(BaseModel):
    name: Label
    addresses: list[IPvAnyAddress] = Field(max_length=16)
    tailscale: StrictBool = False


class NetworkInfo(BaseModel):
    interfaces: list[NetworkInterface] = Field(default_factory=list, max_length=32)


class Network(NetworkInfo):
    upload_bytes_per_sec: Speed | None = None
    download_bytes_per_sec: Speed | None = None
    total_upload_bytes: Bytes | None = None
    total_download_bytes: Bytes | None = None


class Process(BaseModel):
    name: Label
    rss_bytes: Bytes
    pid: Annotated[int, Field(ge=0, strict=True)] | None = None


class AudioDevice(BaseModel):
    id: DeviceUID
    name: Label


class Volume(BaseModel):
    percent: Percent | None = None
    muted: StrictBool | None = None
    device_id: DeviceUID | None = None
    devices: list[AudioDevice] = Field(default_factory=list, max_length=64)
    input_percent: Percent | None = None
    input_muted: StrictBool | None = None
    input_device_id: DeviceUID | None = None
    input_devices: list[AudioDevice] = Field(default_factory=list, max_length=64)


class Media(BaseModel):
    title: str = Field(default="", max_length=300)
    artist: str = Field(default="", max_length=300)
    status: Literal["playing", "paused", "stopped", "unknown"] = "unknown"
    player: str = Field(default="", max_length=200)
    album: str = Field(default="", max_length=300)
    position_seconds: Speed | None = None
    duration_seconds: Speed | None = None
    updated_at: AwareDatetime | None = None
    track_id: Digest | None = None
    artwork_version: Digest | None = None


class MacPermissions(BaseModel):
    keyboard_control_enabled: StrictBool | None = None
    post_event: StrictBool | None = None
    screen_recording: StrictBool | None = None


class ForegroundApp(BaseModel):
    app: Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^[^/\\:\x00-\x1f]+$")]
    name: Label


class RemindersStatus(BaseModel):
    list_name: Label | None = None
    last_success_at: AwareDatetime | None = None
    last_error: Literal["apple", "hub", "sync"] | None = None
    item_count: int | None = Field(default=None, ge=0, strict=True)


class Heartbeat(BaseModel):
    foreground_app: ForegroundApp | None = Field(default=None, exclude=True)
    ai_tasks: Any = Field(default=None, exclude=True, repr=False)
    permissions: MacPermissions | None = None
    name: Label
    os: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)]
    timestamp: AwareDatetime
    agent_version: Annotated[str, StringConstraints(max_length=32)] | None = None
    battery: Battery | None = None
    cpu: CPU | None = None
    memory: Memory | None = None
    disks: list[Disk] = Field(default_factory=list, max_length=48)
    network: Network | None = None
    network_info: NetworkInfo | None = Field(default=None, exclude=True)
    top_processes: list[Process] = Field(default_factory=list, max_length=64)
    volume: Volume | None = None
    volume_checked_at: AwareDatetime | None = None
    media: Media | None = None
    caffeinate: StrictBool | None = None
    capabilities: list[Label] = Field(default_factory=list, max_length=32)
    peripherals: list[AgentPeripheral] = Field(default_factory=list, max_length=16)
    appearance: Literal["light", "dark"] | None = None
    dnd: StrictBool | None = None
    reminders: RemindersStatus | None = None


class EmptyPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SetVolume(EmptyPayload):
    percent: int = Field(ge=0, le=100, strict=True)


class SetMute(EmptyPayload):
    muted: StrictBool


class SetAudioDevice(EmptyPayload):
    device_id: DeviceUID


class AudioDeviceCommand(EmptyPayload):
    action: Literal["audio_device_set", "input_audio_device_set"]
    payload: SetAudioDevice


class VolumeCommand(EmptyPayload):
    action: Literal["volume_set", "input_volume_set"]
    payload: SetVolume


class MuteCommand(EmptyPayload):
    action: Literal["volume_mute", "input_volume_mute"]
    payload: SetMute


class ButtonCommand(EmptyPayload):
    action: Literal["media_play_pause", "media_next", "media_previous", "lock", "display_sleep", "display_lock",
                    "sleep", "caffeinate_toggle", "clipboard_push"]
    payload: EmptyPayload = Field(default_factory=EmptyPayload)


class ConfirmedShutdownCommand(EmptyPayload):
    # Internal only. The device command endpoint must not accept this type.
    action: Literal["shutdown"] = "shutdown"
    payload: EmptyPayload = Field(default_factory=EmptyPayload)


class ScreenshotCommand(EmptyPayload):
    action: Literal["screenshot"] = "screenshot"
    payload: EmptyPayload = Field(default_factory=EmptyPayload)


class DeckKeyboardPayload(EmptyPayload):
    shortcut: str | None = Field(default=None, max_length=48)
    preset: str | None = Field(default=None, max_length=32)
    text: str | None = Field(default=None, max_length=500)


class DeckKeyboardCommand(EmptyPayload):
    # Only the Deck engine can enqueue typed desktop input.
    action: Literal["deck_keyboard"] = "deck_keyboard"
    payload: DeckKeyboardPayload


class OpenUrl(EmptyPayload):
    url: Annotated[str, Field(strict=True, min_length=1, max_length=2048), AfterValidator(validate_url)]


class OpenUrlCommand(EmptyPayload):
    action: Literal["open_url"] = "open_url"
    payload: OpenUrl


class KeepAwake(EmptyPayload):
    action: Literal["toggle", "on", "off"] = "toggle"
    minutes: int = Field(default=0, strict=True, ge=0, le=720)


class KeepAwakeCommand(EmptyPayload):
    action: Literal["keep_awake"] = "keep_awake"
    payload: KeepAwake


class ClipboardSet(EmptyPayload):
    text: str = Field(strict=True, min_length=1, max_length=20000)


class ClipboardSetCommand(EmptyPayload):
    action: Literal["clipboard_set"] = "clipboard_set"
    payload: ClipboardSet


class ScratchpadClipboardText(EmptyPayload):
    kind: Literal["text"]
    text: Annotated[str, Field(strict=True, max_length=TEXT_BYTES), AfterValidator(checked_text)]


class ScratchpadClipboardImage(EmptyPayload):
    kind: Literal["image"]
    item_id: int = Field(gt=0, strict=True)


class ScratchpadClipboardCommand(EmptyPayload):
    action: Literal["clipboard_set"] = "clipboard_set"
    payload: Annotated[ScratchpadClipboardText | ScratchpadClipboardImage, Field(discriminator="kind")]


ScenePercent = Annotated[int, Field(strict=True, ge=0, le=100)]
SceneChannel = Literal["1", "2"]
SceneChannelLevels = Annotated[dict[SceneChannel, ScenePercent] | dict[SceneChannel, StrictBool], Field(min_length=1)]
SceneValue = StrictBool | ScenePercent | Literal["playing", "paused"] | SceneChannelLevels


class SceneReading(EmptyPayload):
    identity: str = Field(max_length=512)
    value: SceneValue


class SceneField(EmptyPayload):
    field: Literal["percent", "input_percent", "muted", "input_muted", "media"]


class SceneWrite(SceneField):
    expected: SceneReading
    value: SceneValue


class ReadSceneCommand(EmptyPayload):
    action: Literal["scene_read"] = "scene_read"
    payload: SceneField


class WriteSceneCommand(EmptyPayload):
    action: Literal["scene_write"] = "scene_write"
    payload: SceneWrite


Command = Annotated[VolumeCommand | MuteCommand | AudioDeviceCommand | ButtonCommand, Field(discriminator="action")]


class CommandResult(EmptyPayload):
    ok: StrictBool
    message: str = Field(default="", max_length=500)
    value: StrictBool | DisplayList | SceneReading | None = None
    code: Literal["expired", "stale", "unconfirmed"] | None = None


class AliasChange(EmptyPayload):
    device_id: str = Field(pattern=DEVICE_PATTERN)
    alias: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)] | None


@dataclass(frozen=True)
class SceneDispatch:
    epoch: str
    generation: int
    expires_at: float


@dataclass
class AgentCommand:
    action: str
    payload: dict
    queued_at: float
    sent_at: float | None = None
    result: CommandResult | None = None
    completed_at: datetime | None = None
    waiter: asyncio.Future | None = None
    scene: SceneDispatch | None = None
    scene_deadline_ms: int | None = None
    late_receipt: tuple | None = None

    def public_result(self):
        if self.result is None:
            return {}
        result = self.result.model_dump(exclude_none=True)
        if isinstance(self.result.value, SceneReading) and isinstance(self.result.value.value, dict):
            result["value"]["value"] = audio_level(self.payload["field"], self.result.value.value)
        return result

    def status(self, now):
        if self.result is not None:
            return "succeeded" if self.result.ok else "failed"
        if self.sent_at is None:
            if self.scene is not None and now >= min(self.queued_at + SCENE_VALIDITY_SECONDS, self.scene.expires_at):
                return "expired"
            return "queued" if now - self.queued_at <= OFFLINE_AFTER else "expired"
        return "delivered" if now - self.sent_at <= RESULT_TIMEOUT else "expired"


@dataclass
class Device:
    snapshot: dict
    last_seen: datetime
    heartbeat_at: float
    foreground_app: dict | None = None
    receipt_session_hash: str | None = None
    commands: dict[UUID, AgentCommand] = field(default_factory=dict)
    late_scene_commands: dict[UUID, AgentCommand] = field(default_factory=dict)
    artwork: tuple[str, bytes] | None = None
    stream_wake: asyncio.Event | None = None
    stream_loop: asyncio.AbstractEventLoop | None = None
    refresh_requested: bool = False
    profile_dirty: bool = False
    revoked: bool = False
    viewed_until: float = float("-inf")
    audio_refresh_pending: bool = False
    heartbeat_timeout: float = OFFLINE_AFTER
    rate: BurstLimit = field(default_factory=lambda: BurstLimit(40))
    ai_tasks: AgentReport | None = field(default=None, repr=False)
    retired_ai_task_epochs: set[str | None] = field(default_factory=set, repr=False)
    ai_tasks_resync: bool = False
    ai_tasks_generation: int = 0

    def online(self, now):
        return not self.revoked and now - self.heartbeat_at <= self.heartbeat_timeout

    def accept_ai_tasks(self, report, *, provided, offline_seconds, wall_ms):
        previous = self.ai_tasks
        reconnecting = offline_seconds >= OFFLINE_STALE_SECONDS
        if offline_seconds > 0 or (report and previous and report.epoch != previous.epoch
                                   and report.epoch not in self.retired_ai_task_epochs):
            # A heartbeat may reconnect between two hub snapshots.
            self.ai_tasks_generation += 1
        if report is not None and report.epoch not in self.retired_ai_task_epochs:
            if previous is None or report.epoch != previous.epoch:
                if previous is not None:
                    self.retired_ai_task_epochs.add(previous.epoch)
                self.ai_tasks = report
                self.ai_tasks_resync = False
                return report.seq
            if report.seq >= previous.seq:
                if report.seq > previous.seq or reconnecting or self.ai_tasks_resync:
                    self.ai_tasks = report
                self.ai_tasks_resync = False
                return report.seq

        if reconnecting and previous is not None:
            previous.tasks = list(age_tasks(previous.tasks, wall_ms, offline_seconds))
            self.ai_tasks_resync = True
        if previous is not None and not provided and not self.ai_tasks_resync:
            return previous.seq
        return None

    def require_scratchpad_clipboard(self):
        if self.snapshot["os"] != "macos" or "clipboard" not in self.snapshot["capabilities"]:
            raise HTTPException(409, "该设备不支持中转站剪贴板写入")

    def claim(self, now, minimum_age=0):
        # 由注册表持锁调用，SSE 和心跳共用同一份下发状态。
        if self.online(now):
            for identifier, command in self.commands.items():
                if command.status(now) == "queued" and now - command.queued_at >= minimum_age:
                    command.sent_at = now
                    envelope = {"id": str(identifier), "action": command.action, "payload": command.payload}
                    if command.action == "apps_sync":
                        envelope["apps_upload_version"] = APPS_UPLOAD_VERSION
                    if command.action == "scene_write" and command.payload["field"] == "media":
                        envelope["scene_unconfirmed_receipt"] = True
                    if scene := command.scene:
                        envelope.update(scene_epoch=scene.epoch, scene_generation=scene.generation,
                                        scene_deadline_ms=command.scene_deadline_ms)
                    yield envelope


class AgentRegistry:
    def __init__(self, connect=None):
        self.scene_epoch = uuid4().hex
        self.epoch_origin = time() - monotonic()
        self.devices: dict[str, Device] = {}
        self.enrollments: dict[str, Enrollment] = {}
        self.agent_hashes = set()
        self.legacy_ids = set()
        self.has_revocations = False
        self._aliases: dict[str, str] = {}
        self.connect = connect
        self.lock = Lock()
        self.profile_lock = Lock()
        self.ai_tasks_config = None
        self.ai_tasks_clock = time

    def set_ai_tasks_config(self, config):
        with self.lock:
            previously_enabled = self.ai_tasks_config and self.ai_tasks_config.enabled
            self.ai_tasks_config = config
            if previously_enabled and not config.enabled:
                for device in self.devices.values():
                    device.ai_tasks = None
                    device.retired_ai_task_epochs.clear()
                    device.ai_tasks_resync = False

    def ai_tasks_snapshot(self, cutoff, wall_ms):
        tasks, devices = [], []
        generations = {}
        with self.lock:
            config = self.ai_tasks_config
            now = monotonic()
            for device_id, device in sorted(self.devices.items()):
                if device.revoked or device_id == HOST_DEVICE_ID:
                    continue
                offline_seconds = now - device.heartbeat_at - device.heartbeat_timeout
                if offline_seconds > config.retention_hours * 3600:
                    device.ai_tasks = None
                online = device.online(now)
                name = self._aliases.get(device_id, device.snapshot["name"])
                report = device.ai_tasks
                hooks = report.hooks if report else {"installed": None, "error": None}
                if report:
                    if online and not device.ai_tasks_resync:
                        generations[device_id] = device.ai_tasks_generation
                    report.tasks = retain_tasks(age_tasks(report.tasks, wall_ms, offline_seconds), config, cutoff)
                    tasks.extend({**task, "device_name": name} for task in report.tasks)
                devices.append({"device_id": device_id, "device_name": name, "online": online,
                                "collecting": online and report is not None,
                                "hooks": {"desired": config.claude_hooks.get(device_id, False), **hooks}})
        return tasks, devices, generations

    def hub_time_ms(self, now):
        return int((self.epoch_origin + now) * 1000)

    def scene_clock_headers(self):
        return {"X-Vitals-Scene-Epoch": self.scene_epoch, "X-Vitals-Hub-Time-Ms": str(self.hub_time_ms(monotonic()))}

    @staticmethod
    def migrate_enrollment(db, *, adopt_legacy=True):
        columns = {row[1] for row in db.execute("PRAGMA main.table_info(agent_profiles)")}
        for column in ("device_token_hash", "device_kind", "device_name"):
            if column not in columns:
                db.execute(f"ALTER TABLE agent_profiles ADD COLUMN {column} TEXT")

        if "legacy_agent" not in columns:
            db.execute("ALTER TABLE agent_profiles ADD COLUMN legacy_agent INTEGER NOT NULL DEFAULT 0")
            if adopt_legacy:
                db.execute("UPDATE agent_profiles SET legacy_agent=1 WHERE device_kind IS NULL AND snapshot IS NOT NULL")

    def restore_profiles(self, *, adopt_legacy=True):
        with self.connect() as db:
            self.migrate_enrollment(db, adopt_legacy=adopt_legacy)
            db.execute("UPDATE agent_profiles SET receipt_session_hash=NULL WHERE device_token_hash IS NULL "
                       "AND receipt_session_hash IS NOT NULL")
            self.has_revocations = bool(db.execute("SELECT 1 FROM agent_profiles WHERE device_kind IS NOT NULL "
                                                   "AND device_token_hash IS NULL LIMIT 1").fetchone())
            rows = db.execute("SELECT * FROM agent_profiles WHERE device_token_hash IS NOT NULL "
                              "OR alias IS NOT NULL OR snapshot IS NOT NULL OR legacy_agent=1 ORDER BY last_seen DESC").fetchall()
        with self.lock:
            self.legacy_ids = {row["device_id"] for row in rows if row["legacy_agent"] and not row["device_kind"]}
            self.enrollments = {
                row["device_id"]: Enrollment(row["device_kind"], row["device_name"], row["device_token_hash"],
                                             row["receipt_session_hash"])
                for row in rows if row["device_kind"] and row["device_token_hash"]
            }
            self.agent_hashes = {p.token_hash for p in self.enrollments.values() if p.kind == "agent"}
            self._aliases = {row["device_id"]: row["alias"] for row in rows if row["alias"]}
            for row in rows:
                device_id = row["device_id"]
                if device_id == HUB_DEVICE_ID or not row["snapshot"] or not re.fullmatch(DEVICE_PATTERN, device_id):
                    continue
                try:
                    snapshot = Heartbeat.model_validate_json(row["snapshot"]).model_dump(mode="json")
                    seen = datetime.fromisoformat(row["last_seen"])
                    if seen.utcoffset() is None:
                        continue
                except (ValidationError, ValueError, TypeError):
                    continue
                self.devices[device_id] = Device(snapshot, seen, float("-inf"), revoked=bool(row["device_kind"] and not row["device_token_hash"]))
                if len(self.devices) >= MAX_DEVICES:
                    break

    def is_revoked(self, device_id):
        # Called under lock. Live snapshots cache their state. Historical lookups
        # use the device_id PRIMARY KEY and never materialize the revocation list.
        if not self.has_revocations or device_id is None:
            return False
        if device := self.devices.get(device_id):
            return device.revoked
        with self.connect() as db:
            return bool(db.execute("SELECT 1 FROM agent_profiles WHERE device_id=? AND device_kind IS NOT NULL "
                                   "AND device_token_hash IS NULL", (device_id,)).fetchone())

    def discard_enrollment(self, device_id):
        if previous := self.enrollments.pop(device_id, None):
            self.agent_hashes.discard(previous.token_hash)

    def enroll(self, device_id, payload, token_hash=None, host=False):
        if device_id == HUB_DEVICE_ID:
            raise HTTPException(422, "设备 ID hub 保留给本机")
        token = token_urlsafe(32)
        profile = Enrollment(payload.kind, payload.name, sha256(token.encode()).hexdigest())
        with self.profile_lock, self.connect() as db, self.lock:
            db.execute("BEGIN IMMEDIATE")
            self.migrate_enrollment(db)
            previous = self.enrollments.get(device_id)
            if self.is_revoked(device_id) and not host:
                raise DeviceAccessError(403, "Agent token 无效", "device_revoked")
            if previous and not host and (token_hash != previous.token_hash or previous.kind != payload.kind):
                raise DeviceAccessError(401, "Agent token 无效", "device_token_required")
            if token_hash and not previous:
                raise DeviceAccessError(401, "Agent token 无效", "device_token_required")
            existed = previous is not None
            if not existed and len(self.enrollments) >= MAX_DEVICES:
                raise HTTPException(409, "Agent 设备数量已达上限")
            db.execute("""INSERT INTO agent_profiles(device_id,device_kind,device_name,device_token_hash)
                          VALUES(?,?,?,?) ON CONFLICT(device_id) DO UPDATE SET device_kind=excluded.device_kind,
                          device_name=excluded.device_name,device_token_hash=excluded.device_token_hash,
                          receipt_session_hash=NULL,legacy_agent=0""", (device_id, profile.kind, profile.name, profile.token_hash))
            if profile.kind == "viewer":
                db.execute("UPDATE agent_profiles SET snapshot=NULL,last_seen=NULL WHERE device_id=?", (device_id,))
            db.commit()
            owner_rotation = previous is not None and token_hash == previous.token_hash and previous.kind == payload.kind
            self.invalidate_sessions(device_id, keep_receipts=owner_rotation)
            self.legacy_ids.discard(device_id)
            if profile.kind == "viewer":
                self.devices.pop(device_id, None)
            elif device := self.devices.get(device_id):
                device.revoked = False
            self.discard_enrollment(device_id)
            if profile.kind == "agent":
                self.agent_hashes.add(profile.token_hash)
            self.enrollments[device_id] = profile
        logger.info("Device token %s for %s", "rotated" if existed else "issued", device_id)
        return token

    def invalidate_sessions(self, device_id, *, keep_receipts=False):
        # Called under the registry lock on rotation and revocation.
        device = self.devices.get(device_id)
        if device:
            device.heartbeat_at = float("-inf")
            for identifier, command in list(device.commands.items()):
                if keep_receipts and command.sent_at is not None and command.action not in {"screenshot", "apps_sync"}:
                    if command.action == "clipboard_set":
                        command.payload = {}  # Keep the receipt, expire the image download.
                    continue
                del device.commands[identifier]
                if (waiter := command.waiter) is not None and not waiter.done() and not waiter.get_loop().is_closed():
                    def finish(future=waiter):
                        if not future.done():
                            future.set_result(None)
                    waiter.get_loop().call_soon_threadsafe(finish)
            if not keep_receipts:
                device.late_scene_commands.clear()
            device.receipt_session_hash = None
            if device.stream_wake is not None:
                device.stream_loop.call_soon_threadsafe(device.stream_wake.set)
                device.stream_wake = device.stream_loop = None
            # Inventory snapshots and in-flight icon uploads bind to this object's identity.
            self.devices[device_id] = Device(
                device.snapshot, device.last_seen, float("-inf"), commands=device.commands,
                late_scene_commands=device.late_scene_commands, profile_dirty=device.profile_dirty,
                revoked=device.revoked, rate=device.rate,
            )

    def revoke(self, device_id):
        with self.profile_lock, self.connect() as db, self.lock:
            profile = self.enrollments.get(device_id)
            if profile is None and not self.is_revoked(device_id):
                raise HTTPException(404, "找不到该设备")
            db.execute("UPDATE agent_profiles SET device_token_hash=NULL, receipt_session_hash=NULL WHERE device_id=?",
                       (device_id,))
            db.commit()
            self.invalidate_sessions(device_id)
            self.discard_enrollment(device_id)
            self.has_revocations = True
            if device := self.devices.get(device_id):
                device.revoked = True

    def recipients(self):
        with self.lock:
            return [{"device_id": key, "name": self._aliases.get(key,
                     self.devices[key].snapshot["name"] if key in self.devices else profile.name)}
                    for key, profile in self.enrollments.items()]

    @staticmethod
    def save_profile(db, device_id, snapshot, last_seen):
        db.execute("""INSERT INTO agent_profiles(device_id,snapshot,last_seen) VALUES(?,?,?)
                      ON CONFLICT(device_id) DO UPDATE SET snapshot=excluded.snapshot,last_seen=excluded.last_seen""",
                   (device_id, json.dumps(snapshot, ensure_ascii=False), last_seen.isoformat()))

    def flush_profiles(self):
        with self.profile_lock:
            with self.lock:
                profiles = [(device_id, device.snapshot, device.last_seen) for device_id, device in self.devices.items()
                            if device.profile_dirty]
            if not profiles:
                return
            # SQLite can be busy while expenses or other stores write to the same database.
            with self.connect() as db:
                for device_id, snapshot, last_seen in profiles:
                    self.save_profile(db, device_id, snapshot, last_seen)
            with self.lock:
                for device_id, snapshot, _ in profiles:
                    device = self.devices[device_id]
                    if device.snapshot is snapshot:
                        device.profile_dirty = False

    def aliases(self):
        with self.lock:
            return dict(self._aliases)

    def rename(self, payload):
        with self.profile_lock:
            with self.connect() as db:
                if payload.alias is None:
                    db.execute("UPDATE agent_profiles SET alias=NULL WHERE device_id=?", (payload.device_id,))
                    if payload.device_id not in self.enrollments and not self.has_revocations:
                        db.execute("DELETE FROM agent_profiles WHERE device_id=? AND snapshot IS NULL", (payload.device_id,))
                    elif self.has_revocations:
                        db.execute("DELETE FROM agent_profiles WHERE device_id=? AND snapshot IS NULL AND device_kind IS NULL",
                                   (payload.device_id,))
                else:
                    db.execute("""INSERT INTO agent_profiles(device_id,alias) VALUES(?,?)
                                  ON CONFLICT(device_id) DO UPDATE SET alias=excluded.alias""",
                               (payload.device_id, payload.alias))
            with self.lock:
                if payload.alias is None:
                    self._aliases.pop(payload.device_id, None)
                else:
                    self._aliases[payload.device_id] = payload.alias
                return dict(self._aliases)

    def remove(self, device_id):
        if device_id == HUB_DEVICE_ID:
            raise HTTPException(409, "不能移除本机 Hub")
        with self.profile_lock, self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            with self.lock:
                device = self.devices.get(device_id)
                if device is None:
                    raise HTTPException(404, "找不到该设备")
                if device.online(monotonic()):
                    raise HTTPException(409, "只能移除离线设备")
                enrolled = device_id in self.enrollments or device.revoked
                if enrolled:
                    db.execute("""UPDATE agent_profiles SET alias=NULL,snapshot=NULL,last_seen=NULL,
                                  device_token_hash=NULL,receipt_session_hash=NULL WHERE device_id=?""", (device_id,))
                else:
                    db.execute("DELETE FROM agent_profiles WHERE device_id=?", (device_id,))
                db.commit()
                if enrolled:
                    self.has_revocations = True
                    self.discard_enrollment(device_id)
                self._aliases.pop(device_id, None)
                self.legacy_ids.discard(device_id)
                del self.devices[device_id]
                wake, device.stream_wake = device.stream_wake, None
                return wake

    def issue_receipt_code(self, device_id, token_hash):
        if device_id == HUB_DEVICE_ID:
            raise HTTPException(422, "设备 ID hub 保留给本机")
        with self.profile_lock, self.lock:
            device = self.enrollments.get(device_id)
            if not device or not token_hash or device.token_hash != token_hash:
                raise DeviceAccessError(401, "Agent token 无效", "device_token_required")
            now = monotonic()
            device.receipt_code_rate.take(now)
            code = token_hex(8)
            device.receipt_code = (code, now + 300)
            return code

    def redeem_receipt_code(self, device_id, code):
        with self.profile_lock:
            with self.lock:
                device = self.enrollments.get(device_id)
                grant = device.receipt_code if device else None
                if not grant or monotonic() >= grant[1] or not compare_digest(grant[0].encode(), code.encode()):
                    raise HTTPException(403, "设备验证码无效或已过期")
            session = token_urlsafe(32)
            digest = sha256(session.encode()).hexdigest()
            with self.connect() as db:
                db.execute("UPDATE agent_profiles SET receipt_session_hash=? WHERE device_id=?", (digest, device_id))
            with self.lock:
                device.receipt_code = None
                device.receipt_session_hash = digest
            return session

    def receipt_identity(self, device_id, session):
        if not session:
            return None
        with self.lock:
            device = self.enrollments.get(device_id)
            if device and device.receipt_session_hash and compare_digest(
                    device.receipt_session_hash, sha256(session.encode()).hexdigest()):
                return device_id
        return None

    def heartbeat(self, device_id, snapshot, *, cadence_headers=None, token_hash=None):
        if device_id == HUB_DEVICE_ID:
            raise HTTPException(422, "设备 ID hub 保留给本机")
        network_info = snapshot.network_info
        foreground = snapshot.foreground_app
        has_ai_tasks = "ai_tasks" in snapshot.model_fields_set
        ai_tasks = snapshot.ai_tasks
        snapshot = snapshot.model_dump(mode="json")
        if network_info and network_info.interfaces:
            network = snapshot["network"]
            if network is None:
                network = snapshot["network"] = Network().model_dump(mode="json")
            if not network["interfaces"]:
                network["interfaces"] = network_info.model_dump(mode="json")["interfaces"]
        media = snapshot["media"]
        if media and not media["track_id"]:
            media["track_id"] = metadata_track_id(media)
            # 旧版快照不能提供与曲目绑定的封面版本。
            media["artwork_version"] = None
        snapshot["top_processes"] = sorted(snapshot["top_processes"], key=lambda row: -row["rss_bytes"])[:5]
        with self.lock:
            profile = self.enrollments.get(device_id)
            if (profile and token_hash != profile.token_hash) or (not profile and (token_hash or self.is_revoked(device_id))):
                raise DeviceAccessError(401, "Agent token 无效", "device_token_required")
            now = monotonic()
            seen = datetime.now(timezone.utc)
            device = self.devices.get(device_id)
            if device is None:
                if len(self.devices) >= MAX_DEVICES:
                    raise HTTPException(409, "Agent 设备数量已达上限")
                device = self.devices[device_id] = Device(snapshot, seen, now)
            config = self.ai_tasks_config
            ack = None
            if config and config.enabled and device_id != HOST_DEVICE_ID:
                offline_seconds = now - device.heartbeat_at - device.heartbeat_timeout
                if offline_seconds > config.retention_hours * 3600:
                    device.ai_tasks = None
                report = parse_agent_report(ai_tasks, device_id, snapshot["name"]) if has_ai_tasks else None
                ack = device.accept_ai_tasks(report, provided=has_ai_tasks, offline_seconds=offline_seconds,
                                             wall_ms=int(self.ai_tasks_clock() * 1000))
            device.foreground_app = foreground.model_dump() if foreground else None
            device.heartbeat_timeout = OFFLINE_AFTER
            if cadence_headers is not None:
                viewed = now < device.viewed_until
                if snapshot["os"] == "macos":
                    # The heartbeat that wakes the agent can still carry the idle reading.
                    stamp = snapshot.get("volume_checked_at")
                    same_read = stamp is not None and stamp == device.snapshot.get("volume_checked_at")
                    device.audio_refresh_pending = not viewed or (
                        device.audio_refresh_pending and (snapshot["volume"] is None or same_read))
                interval = 3 if viewed or device.stream_wake is None else 25
                cadence_headers["X-Vitals-Sample-Interval"] = str(interval)
                cadence_headers["X-Vitals-Sample-Detail"] = "live" if viewed else "idle"
                device.heartbeat_timeout = interval + 12
            if cadence_headers is None or snapshot["os"] != "macos":
                device.audio_refresh_pending = False
            device.snapshot, device.last_seen, device.heartbeat_at = snapshot, seen, now
            device.profile_dirty = True
            minimum_age = STREAM_FALLBACK_DELAY if device.stream_wake is not None else 0
            commands = list(device.claim(now, minimum_age))
            media = snapshot["media"] or {}
            version = media.get("artwork_version") if media.get("track_id") else None
            if device.artwork and device.artwork[0] != version:
                device.artwork = None
            response = {"commands": commands}
            if config is not None:
                response["ai_tasks_config"] = agent_config(config, device_id)
                response["ai_tasks_ack"] = ack
            if version is not None:
                response["artwork_needed"] = device.artwork is None
            return response

    @staticmethod
    def public_snapshot(device):
        snapshot = {**device.snapshot, "peripherals": list(live_peripherals(device.snapshot.get("peripherals", [])))}
        if device.audio_refresh_pending:
            snapshot["audio_refresh_pending"] = True
        media = snapshot["media"]
        if media and media["artwork_version"] and not device.artwork:
            return {**snapshot, "media": {**media, "artwork_version": None}}
        return snapshot

    def reminders_status(self):
        with self.lock:
            now = monotonic()
            sources = (device for device in self.devices.values()
                       if device.snapshot["os"] == "macos" and device.snapshot.get("reminders") is not None)
            source = max(sources, key=lambda device: (device.online(now), device.last_seen), default=None)
            return source.snapshot["reminders"] if source else None

    def current_media(self, device_id):
        with self.lock:
            device = self.devices.get(device_id)
            return device.snapshot["media"] if device and device.online(monotonic()) else None

    def set_artwork(self, device_id, version, contents, token_hash=None):
        with self.lock:
            device = self.devices.get(device_id)
            profile = self.enrollments.get(device_id)
            if (device and device.revoked) or token_hash != (profile.token_hash if profile else None):
                raise DeviceAccessError(401, "Agent token 无效", "device_token_required")
            media = device.snapshot["media"] if device else None
            if not media or media["artwork_version"] != version or not media["track_id"]:
                raise HTTPException(409, "封面与当前曲目不匹配")
            if sha256(media["track_id"].encode() + contents).hexdigest() != version:
                raise HTTPException(422, "封面版本无效")
            device.artwork = version, contents

    def get_artwork(self, device_id, version=None):
        with self.lock:
            device = self.devices.get(device_id)
            if device and device.artwork and (version is None or device.artwork[0] == version):
                return device.artwork
        raise HTTPException(404, "该曲目暂无封面")

    def list(self, *, viewed_target="hub"):
        with self.lock:
            now = monotonic()
            for device_id, device in self.devices.items():
                if viewed_target is None or device_id == viewed_target:
                    if (now >= device.viewed_until and device.heartbeat_timeout > OFFLINE_AFTER
                            and device.stream_wake is not None and device.stream_loop is not None):
                        device.refresh_requested = True
                        device.stream_loop.call_soon_threadsafe(device.stream_wake.set)
                    device.viewed_until = now + 8
            return [
                {"device_id": device_id, "name": self._aliases.get(device_id, device.snapshot["name"]), "os": device.snapshot["os"],
                 "foreground_app": device.foreground_app, "agent_version": device.snapshot.get("agent_version"),
                 "agent_outdated": agent_is_outdated(device.snapshot.get("agent_version")),
                 "snapshot": self.public_snapshot(device), "last_seen": device.last_seen.isoformat(), "online": device.online(now),
                 "commands": [{"id": str(identifier), "action": command.action, "status": command.status(now),
                               **command.public_result(),
                               **({"completed_at": command.completed_at.isoformat()} if command.completed_at else {})}
                              for identifier, command in device.commands.items() if command.action != "screenshot"]}
                for device_id, device in self.devices.items()
            ]

    def enqueue(self, device_id, payload, *, scene=None, waiter=None):
        return self.enqueue_batch(device_id, [payload], scene=scene, waiter=waiter)[0]

    def _online_device(self, device_id, now):
        device = self.devices.get(device_id)
        if device is None:
            raise HTTPException(404, "找不到该设备")
        if not device.online(now):
            raise HTTPException(409, "设备已休眠或离线")
        return device

    def check_clipboard_target(self, device_id):
        with self.lock:
            self._online_device(device_id, monotonic()).require_scratchpad_clipboard()

    def enqueue_batch(self, device_id, payloads, *, scene=None, waiter=None):
        # 从异步 POST 路由调用，使 Event.set 在流所在的事件循环执行。
        with self.lock:
            now = monotonic()
            device = self._online_device(device_id, now)
            if scene is not None and SCENE_COMMAND_CAPABILITY not in device.snapshot["capabilities"]:
                raise HTTPException(409, "请更新 Mac Agent 以安全执行 Deck 场景")
            volume = device.snapshot["volume"] or {}
            for payload in payloads:
                if payload.action == "deck_keyboard":
                    permission = device.snapshot.get("permissions") or {}
                    if permission.get("keyboard_control_enabled") is False:
                        raise HTTPException(409, DISABLED)
                    if permission.get("post_event") is False:
                        raise HTTPException(409, NOT_GRANTED)
                native = NATIVE_COMMAND_CAPABILITIES.get(payload.action)
                if native and native[0] not in device.snapshot.get("capabilities", ()):
                    raise HTTPException(409, native[1])
                if isinstance(payload, ScratchpadClipboardCommand):
                    device.require_scratchpad_clipboard()
                elif payload.action in DECK_CAPABILITY_ERRORS and payload.action not in device.snapshot["capabilities"]:
                    raise HTTPException(409, DECK_CAPABILITY_ERRORS[payload.action])
                if payload.action == "deck_keyboard" and (
                    device.snapshot["os"] != "macos" or "deck_keyboard" not in device.snapshot["capabilities"]
                ):
                    raise HTTPException(409, "该设备不支持 Deck 键盘操作，请更新 Mac Agent")
                if payload.action == "screenshot" and (
                    device.snapshot["os"] != "macos" or "screenshot" not in device.snapshot["capabilities"]
                ):
                    raise HTTPException(409, "该设备不支持截图，请更新 Mac Agent")
                if payload.action in {"audio_device_set", "input_audio_device_set"}:
                    is_input = payload.action == "input_audio_device_set"
                    devices = volume.get("input_devices" if is_input else "devices", [])
                    if not any(item["id"] == payload.payload.device_id for item in devices):
                        label = "输入" if is_input else "输出"
                        raise HTTPException(409, f"该{label}设备已不可用")
                if payload.action == "input_volume_set" and volume.get("input_percent") is None:
                    raise HTTPException(409, "当前设备不支持麦克风音量控制")
                if payload.action == "input_volume_mute" and volume.get("input_muted") is None:
                    raise HTTPException(409, "当前设备不支持麦克风静音控制")
            device.rate.take(now, len(payloads))
            extra = len(device.commands) + len(payloads) - MAX_COMMANDS
            if extra > 0:
                removable = [key for key, command in device.commands.items()
                             if command.status(now) not in {"queued", "delivered"}]
                if len(removable) < extra:
                    raise HTTPException(429, "设备指令队列已满")
                for key in removable[:extra]:
                    del device.commands[key]
            queued = []
            deadline = None if scene is None else self.hub_time_ms(min(now + SCENE_VALIDITY_SECONDS, scene.expires_at))
            for payload in payloads:
                identifier = uuid4()
                device.commands[identifier] = AgentCommand(payload.action, payload.payload.model_dump(), now,
                                                           scene=scene, scene_deadline_ms=deadline, waiter=waiter)
                queued.append({"id": str(identifier), "status": "queued"})
            if device.stream_wake is not None:
                device.stream_wake.set()
            return queued

    def require_delivery(self, device_id, cmd_id, action):
        with self.lock:
            device = self.devices.get(device_id)
            command = device.commands.get(cmd_id) if device else None
            if command is None or command.action != action or command.status(monotonic()) != "delivered":
                raise HTTPException(404, "设备请求已失效")
            return command.payload.copy()

    async def wait_result(self, device_id, cmd_id, timeout):
        with self.lock:
            device = self.devices.get(device_id)
            command = device.commands.get(cmd_id) if device else None
            if command is None:
                return None
            if command.result is not None:
                return command.result
            waiter = asyncio.get_running_loop().create_future()
            command.waiter = waiter
        try:
            return await asyncio.wait_for(waiter, timeout)
        except TimeoutError:
            return None
        finally:
            with self.lock:
                command.waiter = None

    def require_screenshot_delivery(self, device_id, cmd_id, *, publish=None):
        with self.lock:
            device = self.devices.get(device_id)
            command = device.commands.get(cmd_id) if device else None
            if command is None or command.action != "screenshot" or command.status(monotonic()) != "delivered":
                raise HTTPException(404, "截图请求已失效")
            if publish is not None:
                publish()

    def discard_screenshot(self, device_id, cmd_id):
        with self.lock:
            device = self.devices.get(device_id)
            command = device.commands.get(cmd_id) if device else None
            if command and command.action == "screenshot":
                del device.commands[cmd_id]

    def require_device(self, device_id):
        with self.lock:
            if device_id not in self.devices:
                raise HTTPException(404, "找不到该设备")

    def command_state(self, device_id, command_id):
        with self.lock:
            device = self.devices.get(device_id)
            command = device.commands.get(command_id) if device else None
            return command.status(monotonic()) if command else "expired", command.result if command else None

    def cancel_queued(self, device_id, command_id):
        with self.lock:
            device = self.devices.get(device_id)
            command = device.commands.get(command_id) if device else None
            if command and command.sent_at is None:
                del device.commands[command_id]
                return True
            return False

    def finish_scene_wait(self, device_id, command_id, on_late):
        with self.lock:
            device = self.devices.get(device_id)
            command = device.commands.get(command_id) if device else None
            if command is None:
                return "unknown", None
            if command.result is not None:
                return command.status(monotonic()), command.result
            del device.commands[command_id]
            if command.sent_at is None:
                return "timeout", None
            history = device.late_scene_commands
            now = monotonic()
            while history:
                oldest = next(iter(history))
                if len(history) < MAX_LATE_SCENE_COMMANDS and now - history[oldest].sent_at < SCENE_RECEIPT_TTL:
                    break
                del history[oldest]
            command.late_receipt = (asyncio.get_running_loop(), on_late)
            history[command_id] = command
            return "unknown", None

    async def stream(self, device_id, token_hash=None):
        wake = asyncio.Event()
        with self.lock:
            device = self.devices.get(device_id)
            profile = self.enrollments.get(device_id)
            if device is None or device.revoked or token_hash != (profile.token_hash if profile else None):
                return
            if device.stream_wake is not None:
                device.stream_wake.set()
            device.stream_wake = wake
            device.stream_loop = asyncio.get_running_loop()

        try:
            loop = asyncio.get_running_loop()
            keepalive_at = loop.time() + KEEPALIVE_SECONDS
            yield b": connected\n\n"
            while True:
                remaining = keepalive_at - loop.time()
                if remaining <= 0:
                    keepalive_at = loop.time() + KEEPALIVE_SECONDS
                    yield b": keepalive\n\n"
                    continue
                wake.clear()
                with self.lock:
                    if device.stream_wake is not wake:
                        return
                    command = next(device.claim(monotonic()), None)
                    refresh = device.refresh_requested and command is None
                    if refresh:
                        device.refresh_requested = False
                if refresh:
                    keepalive_at = loop.time() + KEEPALIVE_SECONDS
                    yield b": viewer\n\n"
                    continue
                if command is not None:
                    yield f"event: command\ndata: {json.dumps(command, ensure_ascii=False)}\n\n".encode()
                    continue
                try:
                    await asyncio.wait_for(wake.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    continue
        finally:
            with self.lock:
                if device.stream_wake is wake:
                    device.stream_wake = None
                    device.stream_loop = None
                    device.refresh_requested = False

    def result(self, device_id, cmd_id, result, *, token_hash=None):
        with self.lock:
            profile = self.enrollments.get(device_id)
            if not profile and self.is_revoked(device_id):
                raise DeviceAccessError(403, "Agent token 无效", "device_revoked")
            if token_hash and not profile:
                raise DeviceAccessError(401, "Agent token 无效", "device_not_enrolled")
            if token_hash != (profile.token_hash if profile else None):
                raise HTTPException(401, "Agent token 无效", headers={"WWW-Authenticate": "Bearer"})
            device = self.devices.get(device_id)
            command = (device.commands.get(cmd_id) or device.late_scene_commands.get(cmd_id)) if device else None
            if command is None or command.sent_at is None or command.action == "screenshot":
                raise HTTPException(404, "找不到该设备的已下发指令")
            if result.code is not None and (command.scene is None or result.ok or result.value is not None):
                raise HTTPException(422, "设备指令结果无效")
            if result.code == "unconfirmed" and (command.action != "scene_write" or command.payload["field"] != "media"):
                raise HTTPException(422, "设备指令结果无效")
            if result.ok and command.action in {"brightness", "brightness_get"}:
                if not isinstance(result.value, DisplayList):
                    raise HTTPException(422, "显示器状态无效")
            elif result.ok and command.action == "scene_read":
                if result.value is not None and not isinstance(result.value, SceneReading):
                    raise HTTPException(422, "场景状态无效")
            elif result.ok and command.action == "scene_write":
                if result.value is not False:
                    expected = command.payload["expected"]
                    if not isinstance(result.value, SceneReading) or result.value.identity != expected["identity"]:
                        raise HTTPException(422, "场景状态无效")
                    before, observed = expected["value"], result.value.value
                    if type(observed) is not type(before) or (isinstance(before, dict) and (
                        observed.keys() != before.keys() or any(type(observed[key]) is not type(before[key]) for key in before)
                    )):
                        raise HTTPException(422, "场景状态无效")
            elif isinstance(result.value, (DisplayList, SceneReading)):
                raise HTTPException(422, "设备指令结果无效")
            if command.result is not None and command.result != result:
                raise HTTPException(409, "已记录该指令的结果")
            if command.result is None:
                command.result = result
                command.completed_at = datetime.now(timezone.utc)
                if command.action == "clipboard_set":
                    command.payload = {}
                if waiter := command.waiter:
                    def notify():
                        if not waiter.done():
                            waiter.set_result(result)
                    waiter.get_loop().call_soon_threadsafe(notify)
                if late := command.late_receipt:
                    loop, callback = late
                    command.late_receipt = None
                    logger.info("Late scene receipt %s on %s (%s)", cmd_id, device_id,
                                result.code or ("succeeded" if result.ok else "failed"))
                    if callback and not loop.is_closed():
                        loop.call_soon_threadsafe(callback, result)


def agent_is_outdated(version: str | None) -> bool:
    try:
        return updates.semver_key(version) < updates.semver_key(updates.APP_VERSION)
    except ValueError:
        return False


def agents_router(registry, authenticate, on_peripherals=None, on_foreground=None, low_batteries=None, *, ai_tasks=None):
    if isinstance(authenticate, AgentAuthentication):
        authenticate.registry = registry
    router = APIRouter(prefix="/api/agents", tags=["agents"])

    @router.get("")
    def list_agents(request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        devices = registry.list(viewed_target=request.headers.get("X-Vitals-Viewed-Device"))
        if low_batteries:
            for device in devices:
                snapshot = device["snapshot"]
                snapshot["low_batteries"] = low_batteries(snapshot)
        return {"devices": devices, "hub_version": updates.APP_VERSION}

    @router.get("/aliases")
    def aliases(response: Response):
        response.headers["Cache-Control"] = "no-store"
        return {"aliases": registry.aliases()}

    @router.patch("/aliases")
    def rename(payload: AliasChange):
        return {"aliases": registry.rename(payload)}

    @router.delete("/{device_id}", status_code=204)
    async def remove(device_id: DeviceId):
        wake = await run_in_threadpool(registry.remove, device_id)
        if on_foreground:
            on_foreground(device_id, None)
        if wake is not None:
            wake.set()

    @router.post("/{device_id}/enroll")
    def enroll(device_id: DeviceId, payload: EnrollmentRequest, request: Request, response: Response,
               token_hash=Depends(authenticate)):
        response.headers["Cache-Control"] = "no-store"
        return {"device_token": registry.enroll(device_id, payload, token_hash, is_host(request))}

    @router.delete("/{device_id}/token", status_code=204, dependencies=[Depends(require_host)])
    def revoke(device_id: DeviceId):
        registry.revoke(device_id)

    @router.post("/{device_id}/receipt-code")
    def receipt_code(device_id: DeviceId, response: Response, token_hash=Depends(authenticate)):
        response.headers["Cache-Control"] = "no-store"
        return {"code": registry.issue_receipt_code(device_id, token_hash)}

    @router.post("/{device_id}/heartbeat")
    async def heartbeat(device_id: DeviceId, payload: Heartbeat, request: Request, response: Response,
                        token_hash=Depends(authenticate)):
        adaptive = request.headers.get("X-Vitals-Adaptive") == "1"
        result = await run_in_threadpool(
            registry.heartbeat, device_id, payload, cadence_headers=response.headers if adaptive else None,
            token_hash=token_hash)
        if ai_tasks is not None and ai_tasks.config.enabled:
            ai_tasks.refresh()
        if on_foreground:
            with registry.lock:
                device = registry.devices.get(device_id)
                on_foreground(device_id, device.foreground_app if device else None)
        if on_peripherals is not None and payload.peripherals:
            await on_peripherals(device_id, payload.peripherals)
        response.headers.update(registry.scene_clock_headers())
        return result

    @router.post("/{device_id}/artwork", status_code=204)
    async def upload_artwork(device_id: DeviceId, request: Request, version: Annotated[str, Query(pattern=HASH_PATTERN)],
                             token_hash=Depends(authenticate)):
        from PIL import Image

        if request.headers.get("content-type", "").split(";", 1)[0].lower() != "image/jpeg":
            raise HTTPException(415, "封面必须使用 image/jpeg")
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_ARTWORK:
                raise HTTPException(413, "封面过大")
            data.extend(chunk)
        try:
            with Image.open(BytesIO(data), formats=["JPEG"]) as image:
                if max(image.size) > 512:
                    raise ValueError("oversize")
                image.load()
        except (OSError, ValueError, Image.DecompressionBombError):
            raise HTTPException(422, "封面必须是最长边不超过 512 像素的有效 JPEG") from None
        registry.set_artwork(device_id, version, bytes(data), token_hash)

    @router.get("/{device_id}/artwork")
    def artwork(device_id: DeviceId, request: Request, version: Annotated[str | None, Query(pattern=HASH_PATTERN)] = None):
        digest, contents = registry.get_artwork(device_id, version)
        etag = f'"{digest}"'
        headers = {"ETag": etag, "Cache-Control": "private, max-age=86400, immutable" if version else "private, no-cache",
                   "X-Content-Type-Options": "nosniff"}
        if any(tag.strip() in {etag, "*"} for tag in request.headers.get("if-none-match", "").split(",")):
            return Response(status_code=304, headers=headers)
        return Response(contents, media_type="image/jpeg", headers=headers)

    @router.post("/{device_id}/command", status_code=202)
    async def command(device_id: DeviceId, payload: Command):
        return registry.enqueue(device_id, payload)

    @router.get("/{device_id}/commands/stream")
    async def command_stream(device_id: DeviceId, token_hash=Depends(authenticate)):
        registry.require_device(device_id)
        return EventStreamResponse(registry.stream(device_id, token_hash), media_type="text/event-stream",
                                   headers={"Cache-Control": "no-store, no-transform", "X-Accel-Buffering": "no",
                                            **registry.scene_clock_headers()})

    @router.post("/{device_id}/commands/{cmd_id}/result", status_code=204)
    def result(device_id: DeviceId, cmd_id: UUID, payload: CommandResult, token_hash=Depends(authenticate)):
        registry.result(device_id, cmd_id, payload, token_hash=token_hash)

    return router
