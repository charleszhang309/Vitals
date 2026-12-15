"""In-memory AI task status and the hub-local collector lifecycle."""

import asyncio
from dataclasses import dataclass
import re
import time
from typing import Annotated, Any, Literal

from pydantic import Field, ValidationError

from mac_agent.ai_tasks import QUIET_SECONDS, STALE_SECONDS, sanitize_title

from .config import AiTasksConfig, ConfigModel


HOST_DEVICE_ID = "host"
MAX_TASKS = 50
OFFLINE_STALE_SECONDS = 120
STATE_ORDER = {state: index for index, state in enumerate(("needs_user", "running", "error", "completed"))}
SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
Millis = Annotated[int, Field(ge=0, le=2**53 - 1)]


class Task(ConfigModel, strict=True):
    id: str = Field(max_length=205)
    tool: Literal["codex", "claude_code"]
    device_id: str = Field(min_length=1, max_length=64)
    device_name: str = Field(min_length=1, max_length=200)
    project: str = Field(max_length=80)
    title: str | None
    state: Literal["running", "needs_user", "completed", "error"]
    detail: Literal["question", "approval", "quiet", "interrupted", "failed", "stale"] | None
    confidence: Literal["confirmed", "inferred"]
    client: Literal["desktop", "cli", "exec", "ide", "unknown"]
    turn_started_at: Millis | None
    last_activity_at: Millis
    ended_at: Millis | None


class HookStatus(ConfigModel, strict=True):
    installed: bool
    error: Literal["settings_unreadable", "settings_invalid", "settings_changed", "write_failed"] | None


class Report(ConfigModel, strict=True):
    tasks: list[Any] = Field(max_length=MAX_TASKS)
    hooks: HookStatus
    seq: int = Field(ge=0, le=2**53 - 1)
    epoch: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")


@dataclass
class AgentReport:
    epoch: str | None
    seq: int
    tasks: list[dict]
    hooks: dict


def validate_tasks(rows, device_id, device_name):
    tasks = {}
    for row in rows[:MAX_TASKS]:
        try:
            task = Task.model_validate(row)
        except ValidationError:
            continue
        tool, separator, source_id = task.id.partition(":")
        source_device, _, session_id = source_id.partition(":")
        if tool != task.tool or not separator or source_device != task.device_id or not SESSION_ID.fullmatch(session_id):
            continue
        if task.project and (not task.project.isprintable() or "/" in task.project or "\\" in task.project):
            continue
        identifier = f"{tool}:{device_id}:{session_id}"
        tasks[identifier] = {**task.model_dump(), "id": identifier, "device_id": device_id,
                             "device_name": device_name, "title": sanitize_title(task.title)}
    return list(tasks.values())


def parse_agent_report(value, device_id, device_name):
    if not isinstance(value, dict) or not isinstance(value.get("tasks"), list):
        return None
    try:
        report = Report.model_validate({**value, "tasks": value["tasks"][:MAX_TASKS]})
    except ValidationError:
        return None
    return AgentReport(report.epoch, report.seq, validate_tasks(report.tasks, device_id, device_name),
                       report.hooks.model_dump())


def age_tasks(tasks, now, offline_seconds=0):
    offline_deadline = None
    if offline_seconds >= OFFLINE_STALE_SECONDS:
        offline_deadline = now - int((offline_seconds - OFFLINE_STALE_SECONDS) * 1000)
    for task in tasks:
        if task["state"] in ("running", "needs_user"):
            deadline = task["last_activity_at"] + STALE_SECONDS * 1000
            if offline_deadline is not None or deadline < now:
                if offline_deadline is not None:
                    deadline = min(deadline, offline_deadline)
                task = {**task, "state": "error", "detail": "stale", "confidence": "inferred", "ended_at": deadline}
            elif task["state"] == "running" and now - task["last_activity_at"] > QUIET_SECONDS * 1000:
                task = {**task, "detail": "quiet", "confidence": "inferred"}
        yield task


def retain_tasks(tasks, config: AiTasksConfig, cutoff):
    return [task for task in tasks if getattr(config, task["tool"]) and (
        task["state"] not in {"completed", "error"}
        or (task["last_activity_at"] if task["ended_at"] is None else task["ended_at"]) >= cutoff)]


def agent_config(config: AiTasksConfig, device_id):
    if not config.enabled or device_id == HOST_DEVICE_ID:
        return {"enabled": False, "claude_hooks": False}
    return {"enabled": True, "codex": config.codex, "claude_code": config.claude_code,
            "retention_hours": config.retention_hours, "claude_hooks": config.claude_hooks.get(device_id, False)}


class AiTasksHub:
    def __init__(self, registry, config: AiTasksConfig, identity, on_change, *, clock=time.time, retry_clock=time.monotonic):
        from mac_agent.claude_hooks import HookReconciler

        self.registry = registry
        self.registry.ai_tasks_config = config
        self.registry.ai_tasks_clock = clock
        self.config = config
        self.host_name = identity["name"]
        self.windows_host = identity["platform"] == "windows"
        self.on_change = on_change
        self.clock = clock
        self.retry_clock = retry_clock
        self.started = False
        self.collector = self.runner = None
        self.host_tasks = []
        self.hook_policy = HookReconciler()
        self.hook_retry = None
        self.configure_lock = asyncio.Lock()
        self.host_hooks = {"installed": None, "error": None}
        self.latest = {"enabled": config.enabled, "retention_hours": config.retention_hours,
                       "tasks": [], "devices": [], "updated_at": int(clock() * 1000)}

    async def start(self):
        self.started = True
        await self.configure(self.config)

    async def stop(self):
        self.started = False
        if self.hook_retry is not None:
            await self.hook_retry
        async with self.configure_lock:
            await self.stop_runner()

    async def stop_runner(self):
        if self.runner is None:
            return
        runner, collector = self.runner, self.collector
        self.runner = self.collector = None
        self.host_tasks = []

        def stop():
            try:
                runner.stop()
            finally:
                collector.close()

        await asyncio.to_thread(stop)

    async def configure(self, config: AiTasksConfig):
        async with self.configure_lock:
            previous = self.config
            self.config = config
            self.registry.set_ai_tasks_config(config)
            if self.started and self.windows_host:
                if config.enabled:
                    options = {"codex": config.codex, "claude_code": config.claude_code,
                               "retention_hours": config.retention_hours}
                    if self.runner is None:
                        self.start_runner(options)
                    elif any(getattr(previous, key) != value for key, value in options.items()):
                        self.collector.configure(**options)
                else:
                    await self.stop_runner()
                await self.apply_hooks()
            self.refresh()

    def start_runner(self, options):
        from mac_agent.ai_tasks import AiTaskCollector, AiTaskRunner, default_hook_events_path

        loop = asyncio.get_running_loop()
        collector = AiTaskCollector(device_id=HOST_DEVICE_ID, device_name=self.host_name,
                                    hook_events_path=default_hook_events_path(), **options)

        def changed(tasks):
            loop.call_soon_threadsafe(self.update_host_tasks, collector, tasks)

        runner = AiTaskRunner(collector, changed)
        self.collector, self.runner = collector, runner
        try:
            runner.start()
        except Exception:
            self.collector = self.runner = None
            collector.close()
            raise

    def update_host_tasks(self, collector, tasks):
        if collector is self.collector and self.config.enabled:
            self.host_tasks = validate_tasks(tasks, HOST_DEVICE_ID, self.host_name)
            self.refresh()

    async def apply_hooks(self):
        desired = self.config.enabled and self.config.claude_hooks.get(HOST_DEVICE_ID, False)
        self.host_hooks = await asyncio.to_thread(self.hook_policy.reconcile, desired, self.retry_clock())

    def monitor_tick(self):
        if self.config.enabled:
            self.refresh()
        retry_at = self.hook_policy.retry_at
        if self.started and retry_at is not None and self.retry_clock() >= retry_at and self.hook_retry is None:
            self.hook_retry = asyncio.create_task(self.retry_hooks())

    async def retry_hooks(self):
        try:
            async with self.configure_lock:
                if self.started:
                    await self.apply_hooks()
                    self.refresh()
        finally:
            self.hook_retry = None

    def refresh(self):
        config = self.config
        now = int(self.clock() * 1000)
        tasks, devices = [], []
        if config.enabled:
            cutoff = now - config.retention_hours * 3_600_000
            tasks, devices = self.registry.ai_tasks_snapshot(cutoff, now)
            if self.windows_host:
                self.host_tasks = retain_tasks(self.host_tasks, config, cutoff)
                tasks.extend(self.host_tasks)
                devices.insert(0, {"device_id": HOST_DEVICE_ID, "device_name": self.host_name, "online": True,
                                   "collecting": self.runner is not None,
                                   "hooks": {"desired": config.claude_hooks.get(HOST_DEVICE_ID, False), **self.host_hooks}})
            tasks.sort(key=lambda task: (STATE_ORDER[task["state"]], -task["last_activity_at"], task["id"]))
        snapshot = {"enabled": config.enabled, "retention_hours": config.retention_hours,
                    "tasks": tasks, "devices": devices, "updated_at": self.latest["updated_at"]}
        if snapshot != self.latest:
            snapshot["updated_at"] = now
            self.latest = snapshot
            self.on_change()
        return self.latest
