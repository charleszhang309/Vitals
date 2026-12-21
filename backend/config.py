"""从项目目录加载并校验本机配置。"""

from contextlib import contextmanager
import errno
from hashlib import sha256
import ipaddress
import json
import logging
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
from string import Formatter
from secrets import token_hex
from threading import Lock
from time import monotonic, sleep
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (BaseModel, ConfigDict, Field, HttpUrl, SecretStr, StrictBool, TypeAdapter, ValidationError,
                      field_validator, model_validator)

from .control_models import CUSTOM_FOLDER_ID


ROOT = Path(__file__).resolve().parent.parent
MIB = 1024**2
GIB = 1024**3
OPENAI_MODEL = "gpt-6-luna"
OPENAI_HOSTS = {"api.openai.com", "us.api.openai.com", "eu.api.openai.com"}
SamplingMode = Literal["smart", "realtime", "eco"]
DEVICE_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
LAUNCHER_ID_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}$"
POWER_MODE_NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
CONFIG_LOCK_TIMEOUT = 5.0
_config_write_lock = Lock()


class ConfigModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, hide_input_in_errors=True)


class LhmConfig(ConfigModel):
    url: HttpUrl = HttpUrl("http://localhost:8085/data.json")
    timeout_seconds: float = Field(default=1.0, gt=0, le=1.5)
    fan_mapping: dict[str, Literal["cpu", "gpu", "chassis", "pump"]] = Field(default_factory=dict)


class TaskConfig(ConfigModel):
    source: Literal["auto", "cpu", "gpu"] = "auto"
    high_percent: float = Field(default=70, ge=0, lt=100)
    high_seconds: float = Field(default=300, gt=0)
    low_percent: float = Field(default=10, gt=0, le=100)
    low_seconds: float = Field(default=120, gt=0)

    @model_validator(mode="after")
    def check_thresholds(self):
        if self.low_percent >= self.high_percent:
            raise ValueError("low_percent 必须小于 high_percent")
        return self


class AlertEnabled(ConfigModel):
    cpu_temperature: StrictBool = True
    gpu_temperature: StrictBool = True
    disk_space: StrictBool = True
    peripheral_battery: StrictBool = True


class AlertConfig(ConfigModel):
    cpu_temperature_c: float = Field(default=90, gt=0)
    gpu_temperature_c: float = Field(default=90, gt=0)
    temperature_seconds: float = Field(default=30, ge=0)
    disk_free_gib: float = Field(default=15, ge=0)
    peripheral_battery_percent: float = Field(default=20, ge=5, le=50)
    cooldown_seconds: float = Field(default=1800, gt=0)
    enabled: AlertEnabled = Field(default_factory=AlertEnabled)


class WebhookConfig(ConfigModel):
    kind: Literal["disabled", "bark", "json"] = "disabled"
    bark_url_template: str | None = None
    json_url: HttpUrl | None = None
    timeout_seconds: float = Field(default=5, gt=0, le=30)
    daily_briefing_time: str | None = Field(default=None, pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")

    @model_validator(mode="after")
    def check_destination(self):
        if self.kind == "bark":
            if not self.bark_url_template:
                raise ValueError("启用 Bark 时必须填写 bark_url_template")
            fields = set()
            for _, name, spec, conversion in Formatter().parse(self.bark_url_template):
                if name is None:
                    continue
                if name not in {"title", "body"} or spec or conversion:
                    raise ValueError("Bark 模板仅支持 {title} 和 {body}")
                fields.add(name)
            if fields != {"title", "body"}:
                raise ValueError("Bark 模板必须包含 {title} 和 {body}")
            TypeAdapter(HttpUrl).validate_python(self.bark_url_template.format(title="title", body="body"))
        if self.kind == "json" and self.json_url is None:
            raise ValueError("启用 JSON Webhook 时必须填写 json_url")
        return self


class PowerMode(ConfigModel):
    guid: UUID | None
    fan_profile: Path | None = None

    @field_validator("fan_profile")
    @classmethod
    def check_profile(cls, path: Path | None):
        if path is not None and path.suffix.lower() != ".json":
            raise ValueError("风扇配置文件必须是 .json")
        return path


class WeatherConfig(ConfigModel):
    city_name: str = Field(default="伦敦", min_length=1, max_length=100)
    city_name_en: str | None = Field(default=None, min_length=1, max_length=100)
    latitude: float = Field(default=51.5074, ge=-90, le=90)
    longitude: float = Field(default=-0.1278, ge=-180, le=180)


class HealthConfig(ConfigModel):
    export_dir: Path | None = None
    export_dir_real: str | None = None
    timezone: str = "UTC"
    ingest_token: SecretStr | None = None

    @field_validator("timezone")
    @classmethod
    def check_timezone(cls, value: str):
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as error:
            raise ValueError("使用有效的 IANA 时区，例如 Europe/London") from error
        return value


class AgentsConfig(ConfigModel):
    token: SecretStr | None = None


class CodexDevice(ConfigModel):
    node_id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=200)


class CodexProject(ConfigModel):
    id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=80)
    path: str = Field(min_length=1, max_length=4096)

    @field_validator("name")
    @classmethod
    def project_name(cls, value):
        if not value.strip() or not value.isprintable() or "/" in value or "\\" in value:
            raise ValueError("项目名称无效")
        return value


class CodexTasksConfig(ConfigModel):
    enabled: StrictBool = False
    devices: list[CodexDevice] = Field(default_factory=list, max_length=20)
    projects: list[CodexProject] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def unique_ids(self):
        if (len({item.id for item in self.projects}) != len(self.projects)
                or len({item.node_id for item in self.devices}) != len(self.devices)):
            raise ValueError("设备或项目编号重复")
        return self


class AiTaskPushConfig(ConfigModel):
    enabled: StrictBool = False
    needs_user: StrictBool = True
    completed: StrictBool = True
    error: StrictBool = True


class AiTasksConfig(ConfigModel):
    enabled: StrictBool = False
    codex: StrictBool = True
    claude_code: StrictBool = True
    retention_hours: int = Field(default=12, strict=True, ge=1, le=72)
    claude_hooks: dict[Annotated[str, Field(pattern=DEVICE_PATTERN)], StrictBool] = Field(default_factory=dict)
    push: AiTaskPushConfig = Field(default_factory=AiTaskPushConfig)


class CalendarSource(ConfigModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$")
    name: str = Field(min_length=1, max_length=80)
    type: Literal["icloud", "google", "outlook", "ics"]
    color: str = Field(default="#007AFF", pattern=r"^#[0-9a-fA-F]{6}$")
    writable: bool = True
    calendar_id: str | None = Field(default=None, max_length=400)
    apple_id: SecretStr | None = None
    app_password: SecretStr | None = None
    client_id: SecretStr | None = None
    client_secret: SecretStr | None = None
    refresh_token: SecretStr | None = None
    tenant: str = Field(default="common", pattern=r"^[a-zA-Z0-9.-]{1,100}$")
    url: SecretStr | None = None

    @property
    def can_write(self):
        return self.writable and self.type != "ics"


class CalendarConfig(ConfigModel):
    sources: list[CalendarSource] = Field(default_factory=list, max_length=16)

    @field_validator("sources")
    @classmethod
    def unique_sources(cls, sources):
        if len({source.id for source in sources}) != len(sources):
            raise ValueError("日历来源 ID 不能重复")
        return sources


class FinanceConfig(ConfigModel):
    base_currency: str = "CAD"
    target_currencies: list[str] = Field(default_factory=lambda: ["CNY", "USD"], min_length=1, max_length=12)

    @field_validator("base_currency")
    @classmethod
    def currency(cls, value):
        value = value.strip().upper()
        if not re.fullmatch(r"[A-Z]{3}", value):
            raise ValueError("请使用三位币种代码")
        return value

    @field_validator("target_currencies")
    @classmethod
    def currencies(cls, values):
        return list(dict.fromkeys(cls.currency(value) for value in values))


class AiConfig(ConfigModel):
    enabled: bool = False
    base_url: HttpUrl = HttpUrl("https://api.openai.com/v1")
    api_key: SecretStr | None = None
    model: str = Field(default=OPENAI_MODEL, min_length=1, max_length=100, pattern=r"^\S+$")
    include_vitals_context: bool = True

    @field_validator("base_url")
    @classmethod
    def check_base_url(cls, value: HttpUrl):
        if value.username or value.password or value.query or value.fragment:
            raise ValueError("AI base_url 只能包含服务地址和路径")
        return value

    @field_validator("model", mode="before")
    @classmethod
    def normalize_model(cls, value):
        return value.strip() if isinstance(value, str) else value

    @property
    def configured(self) -> bool:
        return bool(self.api_key and self.api_key.get_secret_value().strip()
                    and self.base_url.scheme == "https" and self.base_url.host in OPENAI_HOSTS
                    and self.base_url.port in {None, 443} and (self.base_url.path or "").rstrip("/") == "/v1")

    @property
    def available(self) -> bool:
        return self.enabled and self.configured


class AiUsageConfig(ConfigModel):
    deepseek_api_key: SecretStr | None = None
    openai_admin_key: SecretStr | None = None
    anthropic_admin_key: SecretStr | None = None


class Launcher(ConfigModel):
    id: str = Field(pattern=LAUNCHER_ID_PATTERN)
    name: str = Field(min_length=1, max_length=64)
    kind: Literal["app", "url"]
    target: str = Field(min_length=1, max_length=2048)

    @field_validator("name", "target", mode="before")
    @classmethod
    def normalize_text(cls, value):
        if not isinstance(value, str):
            return value
        value = value.strip()
        if any(ord(character) < 32 or ord(character) == 127 for character in value):
            raise ValueError("启动项不可包含控制字符")
        return value

    @model_validator(mode="after")
    def check_target(self):
        if self.kind == "url":
            url = HttpUrl(self.target)
            if url.username or url.password:
                raise ValueError("启动链接不可包含用户名或密码")
            self.target = str(url)
        else:
            windows = PureWindowsPath(self.target)
            mac = PurePosixPath(self.target)
            windows_ok = (windows.is_absolute() and re.fullmatch(r"[A-Za-z]:", windows.drive)
                          and windows.suffix.lower() == ".exe" and ".." not in windows.parts
                          and not any(set(part) & set('<>:"|?*') for part in windows.parts[1:]))
            mac_ok = (mac.anchor == "/" and mac.suffix == ".app" and ".." not in mac.parts and "\\" not in self.target)
            if not (windows_ok or mac_ok):
                raise ValueError("应用启动项必须指定本地 .exe 或 .app 的绝对路径")
        return self


class DeckWebhook(ConfigModel):
    id: str = Field(pattern=LAUNCHER_ID_PATTERN)
    name: str = Field(min_length=1, max_length=64)
    url: HttpUrl | None = None
    method: Literal["GET", "POST"] = "POST"
    allow_local: StrictBool = False

    @model_validator(mode="after")
    def validate_url(self):
        if self.url and (self.url.username or self.url.password or self.url.fragment):
            raise ValueError("Deck webhook URL 不可包含用户凭据或片段")
        return self


class DeckFolder(ConfigModel):
    id: str = Field(pattern=rf"^{CUSTOM_FOLDER_ID}$")
    name: str = Field(min_length=1, max_length=64)
    path: str = Field(min_length=1, max_length=1024)

    @field_validator("path")
    @classmethod
    def absolute_directory(cls, value):
        if not Path(value).is_absolute():
            raise ValueError("自定义文件夹必须使用绝对路径")
        return value


class DeckConfig(ConfigModel):
    folders: list[DeckFolder] = Field(default_factory=list, max_length=64)
    enabled_plugins: list[str] = Field(default_factory=list, max_length=64)
    webhooks: list[DeckWebhook] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def validate_entries(self):
        if len({item.id for item in self.folders}) != len(self.folders):
            raise ValueError("自定义文件夹 ID 不可重复")
        if any(not re.fullmatch(r"(?:[a-z0-9][a-z0-9_-]{0,47}|_example)", item) for item in self.enabled_plugins):
            raise ValueError("Deck 插件 ID 无效")
        if len({item.id for item in self.webhooks}) != len(self.webhooks):
            raise ValueError("Deck webhook ID 不可重复")
        return self


def default_modes() -> dict[str, PowerMode]:
    return {
        "silent": PowerMode(guid=UUID("a1841308-3541-4fab-bc81-f71556f20b4a")),
        "balanced": PowerMode(guid=UUID("381b4222-f694-41f0-9685-ff5bb260df2e")),
        "performance": PowerMode(guid=UUID("8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c")),
    }


class Settings(ConfigModel):
    # 仅绑定 Tailscale 接口时，将 host 改为本机的 Tailscale IP。
    host: str = "0.0.0.0"
    local_only: StrictBool = False
    port: int = Field(default=3993, strict=True, ge=1, le=65535)
    upload_limit_mib: int = Field(default=50, strict=True, gt=0)
    sampling_mode: SamplingMode = "smart"
    peripherals_vendor_hid: bool = Field(default=True, strict=True)
    peripherals_include_phones: bool = Field(default=False, strict=True)
    lhm: LhmConfig = Field(default_factory=LhmConfig)
    task: TaskConfig = Field(default_factory=TaskConfig)
    alerts: AlertConfig = Field(default_factory=AlertConfig)
    webhook: WebhookConfig = Field(default_factory=WebhookConfig)
    weather: WeatherConfig = Field(default_factory=WeatherConfig)
    health: HealthConfig = Field(default_factory=HealthConfig)
    agents: AgentsConfig = Field(default_factory=AgentsConfig)
    calendar: CalendarConfig = Field(default_factory=CalendarConfig)
    finance: FinanceConfig = Field(default_factory=FinanceConfig)
    ai: AiConfig = Field(default_factory=AiConfig)
    ai_usage: AiUsageConfig = Field(default_factory=AiUsageConfig)
    ai_tasks: AiTasksConfig = Field(default_factory=AiTasksConfig)
    codex_tasks: CodexTasksConfig = Field(default_factory=CodexTasksConfig)
    launchers: list[Launcher] = Field(default_factory=list, max_length=32)
    deck: DeckConfig = Field(default_factory=DeckConfig)
    fancontrol_mode_sensor: bool = False
    fancontrol_exe: Path | None = None
    power_modes: dict[str, PowerMode] = Field(default_factory=default_modes)

    @model_validator(mode="before")
    @classmethod
    def ignore_retired_serve_record(cls, document):
        if isinstance(document, dict) and "serve_port_change" in document:
            document = document.copy()
            del document["serve_port_change"]
        return document

    @field_validator("host")
    @classmethod
    def check_host(cls, host: str):
        if host != "localhost":
            ipaddress.ip_address(host)
        return host

    @field_validator("launchers")
    @classmethod
    def unique_launcher_ids(cls, launchers: list[Launcher]) -> list[Launcher]:
        if len({launcher.id for launcher in launchers}) != len(launchers):
            raise ValueError("启动项 ID 不可重复")
        return launchers

    @field_validator("fancontrol_exe")
    @classmethod
    def check_exe(cls, path: Path | None):
        if path is not None and path.suffix.lower() != ".exe":
            raise ValueError("fancontrol_exe 必须指向 .exe 文件")
        return path

    @field_validator("power_modes")
    @classmethod
    def check_mode_names(cls, modes: dict[str, PowerMode]):
        for name in modes:
            if not POWER_MODE_NAME.fullmatch(name):
                raise ValueError("模式名须以小写英文字母开头，最多 32 个字符")
        return modes


def _settings_from_bytes(raw, port_override):
    if port_override is None:
        return Settings.model_validate_json(raw.decode("utf-8-sig"))
    document = json.loads(raw)
    if isinstance(document, dict):
        document["port"] = port_override
    return Settings.model_validate(document)


def load_settings(path: Path = ROOT / "config.json", *, port_override: int | None = None,
                  migrate_local_only: bool = False) -> Settings:
    log = logging.getLogger(__name__)
    for attempt in range(4):
        original = read_config_bytes(path)
        raw = original if original is not None else b"{}"
        settings = _settings_from_bytes(raw, port_override)
        if not migrate_local_only or "local_only" in settings.model_fields_set:
            return settings
        from .setup_api import TAILSCALE_ERRORS, loopback_host, tailscale_candidates, tailscale_status
        if not loopback_host(settings.host):
            return settings
        document = json.loads(raw)
        saved_port = document.get("port", Settings.model_fields["port"].default)
        private_serve = False
        if type(saved_port) is int and 1 <= saved_port <= 65535:
            try:
                _, status = tailscale_status(tailscale_candidates(), saved_port)
                private_serve = status["serve_enabled"]
            except TAILSCALE_ERRORS:
                pass
        document["local_only"] = settings.local_only = not private_serve
        if port_override is not None:
            log.info("Port override: applying beta loopback policy in memory (local_only=%s)", settings.local_only)
            return settings
        if attempt == 3:
            log.warning("Config changed during migration; applying local_only=%s in memory", settings.local_only)
            return settings
        try:
            with config_file_lock(path):
                if read_config_bytes(path) != original:
                    continue
                replace_config_document(path, document, original, revision=config_revision(original))
        except ConfigChanged:
            continue
        except OSError as error:
            log.warning("Cannot persist loopback migration (%s); applying local_only=%s in memory",
                        type(error).__name__, settings.local_only)
            return settings
        log.info("Migrated beta loopback settings on port %s: local_only=%s", saved_port, settings.local_only)
        return settings


def settings_with_port_fallback(document, fallback_port: int | None) -> tuple[Settings, bool]:
    try:
        return Settings.model_validate(document), False
    except ValidationError as error:
        if fallback_port is None or any(issue["loc"] != ("port",) for issue in error.errors(include_input=False)):
            raise
        return Settings.model_validate({**document, "port": fallback_port}), True


class ConfigChanged(Exception):
    pass


def config_revision(raw: bytes | None) -> str:
    return sha256(raw or b"").hexdigest()


def read_config_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def load_settings_snapshot(path: Path, *, fallback_port: int | None = None) -> tuple[Settings, bool, str]:
    raw = read_config_bytes(path)
    settings, invalid_port = settings_with_port_fallback(json.loads(raw) if raw is not None else {}, fallback_port)
    return settings, invalid_port, config_revision(raw)


@contextmanager
def config_file_lock(path: Path, *, timeout: float = CONFIG_LOCK_TIMEOUT, deadline: float | None = None):
    if deadline is None:
        deadline = monotonic() + timeout
    # Keep the lock file in place so all writers lock the same file across replacements.
    with path.with_name(path.name + ".lock").open("a+b") as stream:
        stream.seek(0)
        fd = stream.fileno()
        if os.name == "nt":
            import msvcrt

            def acquire():
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

            def release():
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            def acquire():
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

            def release():
                fcntl.flock(fd, fcntl.LOCK_UN)

        while monotonic() < deadline:
            try:
                acquire()
                break
            except OSError as error:
                if error.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    raise
                remaining = deadline - monotonic()
                if remaining > 0:
                    sleep(min(0.05, remaining))
        else:
            raise TimeoutError("等待配置文件写入锁超时")
        try:
            yield
        finally:
            release()


def update_settings_file(path: Path, update, *, fallback_port: int | None = None) -> Settings:
    return update_settings_snapshot(path, update, fallback_port=fallback_port)[0]


def update_settings_snapshot(path: Path, update, *, fallback_port: int | None = None,
                             revision: str | None = None) -> tuple[Settings, str]:
    path = path.resolve()
    deadline = monotonic() + CONFIG_LOCK_TIMEOUT
    if not _config_write_lock.acquire(timeout=CONFIG_LOCK_TIMEOUT):
        raise TimeoutError("等待配置文件写入锁超时")
    try:
        with config_file_lock(path, deadline=deadline):
            return _update_settings_file(path, update, fallback_port, revision)
    finally:
        _config_write_lock.release()


def _update_settings_file(path: Path, update, fallback_port: int | None, revision: str | None) -> tuple[Settings, str]:
    original = read_config_bytes(path)
    current_revision = config_revision(original)
    if revision is not None and revision != current_revision:
        raise ConfigChanged
    document = json.loads(original) if original is not None else {}
    previous, invalid_port = settings_with_port_fallback(document, fallback_port)
    has_retired_serve_record = "serve_port_change" in document
    document.pop("serve_port_change", None)
    update(document, previous)
    result = Settings.model_validate(document)
    if not invalid_port and not has_retired_serve_record and result == previous:
        return result, current_revision
    return result, replace_config_document(path, document, original, revision)


def replace_config_document(path, document, original, revision):
    pending = None
    try:
        staging = path.parent / (".config-" + token_hex(16) + ".tmp")
        if os.name == "nt":
            from .host_secret_windows import create_private_file
            descriptor = create_private_file(staging)
        else:
            descriptor = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        pending = staging
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(document, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        saved_revision = config_revision(pending.read_bytes())
        if read_config_bytes(path) != original:
            if revision is not None:
                raise ConfigChanged
            raise OSError("配置文件已被其他进程更新")
        pending.replace(path)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)
    return saved_revision


def save_ai_preferences(path: Path, updates: dict[str, bool]) -> AiConfig:
    preferences = {name: value for name, value in updates.items()
                   if name in {"enabled", "include_vitals_context"}}
    return update_settings_file(path, lambda document, _: document.setdefault("ai", {}).update(preferences)).ai


def save_alert_settings(path: Path, updates: dict) -> AlertConfig:
    enabled = updates.get("enabled", {})

    def update(document, _):
        alerts = document.setdefault("alerts", {})
        alerts.update({name: value for name, value in updates.items() if name != "enabled"})
        if enabled:
            alerts.setdefault("enabled", {}).update(enabled)

    return update_settings_file(path, update).alerts


def save_power_slots(path: Path, slots: dict[str, UUID | None], validate, *, revision: str | None = None):
    def update(document, previous):
        validate(slots)
        modes = {name: mode.model_dump(mode="json") for name, mode in previous.power_modes.items()}
        for name, guid in slots.items():
            modes.setdefault(name, {})["guid"] = str(guid) if guid is not None else None
        document["power_modes"] = modes

    saved, saved_revision = update_settings_snapshot(path, update, revision=revision)
    return saved.power_modes, saved_revision
