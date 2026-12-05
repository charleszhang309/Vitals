"""Scene undo records. Only the running hub owns these, and only until the layout changes."""

import asyncio
from dataclasses import dataclass, field
import logging
from time import monotonic
from uuid import UUID

from fastapi import HTTPException

from . import controls_windows
from .control import SceneFanError, power_host_request
from .agents import ReadSceneCommand, SceneDispatch, WriteSceneCommand
from .media import SceneAudioChange, SceneMediaChange
from mac_agent import scene_control
from mac_agent.scene_clock import SceneCommandRejected


logger = logging.getLogger(__name__)
RESTORABLE = {"power", "volume", "mute", "app_volume", "app_mute", "media"}
SCENE_PENDING_AFTER = 6
SCENE_TRANSITION_TIMEOUT = 15


@dataclass(frozen=True)
class Setting:
    name: str
    identity: str = ""
    app: str = ""


@dataclass
class ActiveScene:
    scene: str
    changes: dict = field(default_factory=dict)
    enter_error: dict | None = None
    restore: list = field(default_factory=list)

    definition: object = None
    media_initial: dict = field(default_factory=dict)
    host_power_undo: bool = False

    def record(self, setting, before, after):
        if setting.name == "media":
            before = self.media_initial.setdefault(setting, before)
            self.changes.pop(setting, None)
        if before == after:
            return
        previous = self.changes.pop(setting, None)
        if previous and previous[1] == before:
            before = previous[0]
        if before != after and (setting.name != "media" or (
            not setting.identity.endswith("/") and (before, after) == ("playing", "paused")
        )):
            self.changes[setting] = before, after


@dataclass
class Transition:
    key: tuple[str, str]
    scene: str
    late: asyncio.Future
    dispatch: SceneDispatch
    generation: str
    task: asyncio.Task | None = None
    command_id: str | None = None


class SceneCommandError(HTTPException):
    def __init__(self, detail, command_id=None):
        super().__init__(504 if detail in {"timeout", "unknown"} else 409, detail)
        self.command_id = command_id

    def report(self):
        return {"detail": self.detail, **({"command_id": self.command_id} if self.command_id else {})}


class SceneControls:
    def __init__(self, actions, target, client, transition, still_active):
        self.actions, self.target, self.client = actions, target, client
        self.transition = transition
        self.still_active = still_active

    def remaining(self):
        return max(0, self.transition.dispatch.expires_at - monotonic())

    async def delay(self, seconds):
        if self.target == "hub":
            await asyncio.sleep(seconds)
            return
        try:
            async with asyncio.timeout(self.remaining()):
                await asyncio.sleep(seconds)
        except TimeoutError:
            raise SceneCommandError("timeout") from None

    async def read(self, name, app=""):
        if app:
            rows = await asyncio.to_thread(controls_windows.app_audio, app, individual=True)
            rows.sort(key=lambda row: (row["active"], row["percent"], row["name"]), reverse=True)
            return {Setting(name, row["stream"], app): row[name] for row in rows}
        if self.target != "hub":
            result = await self.remote(ReadSceneCommand(payload={"field": name}))
            return {Setting(name, result.identity): result.value} if result is not None else {}
        if name == "power":
            state = await asyncio.to_thread(self.actions.power.active_power)
            return {Setting(name): (state["guid"], state["mode"], state["overlay"]["active"])}
        if self.actions.platform == "macos":
            reading = await asyncio.to_thread(scene_control.read, name)
            return {Setting(name, reading["identity"]): reading["value"]} if reading is not None else {}
        if name == "media":
            state = await self.actions.media.state(self.client, fresh=True)
            if state.get("reason") in {"desktop_unavailable", "media_unavailable"}:
                raise HTTPException(503, "Windows 媒体会话未响应")
            for track in state["sessions"]:
                if track["session_id"] == state["current_session_id"]:
                    identity = track["session_id"] + "/" + (track.get("track_id") or "")
                    return {Setting(name, identity): track["status"]}
            return {}
        reading = await self.actions.media.read_scene_audio(self.client, name)
        return {Setting(name, reading["identity"]): reading["value"]} if reading is not None else {}

    async def remote(self, command, *, on_late=None):
        agents = self.actions.agents
        transition = self.transition
        if not self.remaining():
            raise SceneCommandError("timeout")
        receipt = agents.enqueue(self.target, command, scene=transition.dispatch)
        transition.command_id = receipt["id"]
        identifier = UUID(receipt["id"])
        try:
            remaining = self.remaining()
            wait = min(remaining, SCENE_PENDING_AFTER) if not transition.late.done() else remaining
            result = await agents.wait_result(self.target, identifier, wait)
            if result is None and wait < remaining:
                transition.late.set_result(None)
                result = await agents.wait_result(self.target, identifier, self.remaining())
            if result is None:
                status, result = agents.finish_scene_wait(self.target, identifier, on_late)
                if result is None:
                    raise SceneCommandError(status, str(identifier))
            if result.code is not None:
                raise SceneCommandError(result.code, str(identifier))
            if not result.ok:
                raise HTTPException(409, result.message or "设备执行 Deck 动作失败")
            return result if isinstance(command, WriteSceneCommand) else result.value
        finally:
            transition.command_id = None

    async def write(self, setting, before, wanted, *, active=None):
        name = setting.name
        if setting.app:
            row = await asyncio.to_thread(controls_windows.app_audio, setting.app, stream=setting.identity,
                                         expected=before, **{name: wanted})
            return row[name] if row else None
        if name == "power":
            try:
                return await asyncio.to_thread(self.actions.power.scene_power, before, wanted)
            except SceneFanError as error:
                if active is not None:
                    active.record(setting, before, error.observed)
                raise
        payload = {"field": name, "value": wanted, "expected": {"identity": setting.identity, "value": before}}
        def record_dispatch():
            if active is not None and name == "media":
                # Undo still requires a live match for this track and the requested paused state.
                active.record(setting, before, wanted)

        if self.target != "hub":
            def late(result):
                if not self.still_active(active):
                    return
                if result.code == "unconfirmed":
                    record_dispatch()
                elif result.ok and result.value is not False:
                    active.record(setting, before, result.value.value)

            try:
                result = await self.remote(WriteSceneCommand(payload=payload), on_late=late if active else None)
            except SceneCommandError as error:
                if error.detail == "unconfirmed":
                    record_dispatch()
                raise
            if name in scene_control.AUDIO_FIELDS and result.value is False and result.message == scene_control.AUDIO_DEVICE_CHANGED:
                raise SceneCommandError(scene_control.AUDIO_DEVICE_CHANGED)
            observed = result.value.value if result.value is not False else None
            partial = result.message == scene_control.PARTIAL_AUDIO_WRITE
        elif self.actions.platform == "macos":
            try:
                reading = await asyncio.to_thread(scene_control.write, payload)
            except SceneCommandRejected as error:
                if error.code == "unconfirmed":
                    record_dispatch()
                raise SceneCommandError(error.code) from None
            if reading == scene_control.AUDIO_DEVICE_CHANGED:
                raise SceneCommandError(scene_control.AUDIO_DEVICE_CHANGED)
            observed = reading["value"] if reading is not False else None
            partial = bool(reading and reading.get("partial"))
        elif name == "media":
            session, track = setting.identity.split("/", 1)
            try:
                changed = await self.actions.media.scene_media(self.client, SceneMediaChange(
                    session_id=session, track_id=track or None, expected=before, value=wanted))
            except HTTPException as error:
                if error.detail == "unconfirmed":
                    record_dispatch()
                    raise SceneCommandError("unconfirmed") from None
                raise
            return wanted if changed else None
        else:
            return await self.actions.media.scene_audio(self.client, SceneAudioChange(**payload))
        if partial:
            if active is not None and observed is not None:
                active.record(setting, before, observed)
            raise SceneCommandError("readback_mismatch")
        return observed

    async def enter(self, action, active, snapshot):
        if self.target != "hub" and not self.remaining():
            raise SceneCommandError("timeout")
        op, args = action.id, action.params
        platform, _ = self.actions.target(self.target)
        conditional = snapshot or (self.target != "hub" and op in {"volume", "mute", "media"})
        if (not conditional or op not in RESTORABLE or (op == "media" and args["action"] != "toggle")
                or (op in {"app_volume", "app_mute", "power"} and (platform != "windows" or self.target != "hub"))):
            options = {"scene": self} if self.target != "hub" else {}
            if op in {"launcher", "power"}:
                options["on_enter"] = True
            return await self.actions.invoke(action, self.target, self.client, **options)
        name = {"volume": "percent", "mute": "muted", "app_volume": "percent", "app_mute": "muted"}.get(op, op)
        if args.get("direction") == "input":
            name = "input_" + name
        app = args.get("app", "")
        readings = await self.read(name, app)
        if not readings:
            raise HTTPException(409, "无法读取当前设备状态")
        for setting, before in readings.items():
            if name == "power":
                wanted = args["mode"]
            elif name == "media":
                wanted = "paused" if before == "playing" else "playing"
            elif name.endswith("muted"):
                wanted = not all(scene_control.audio_level(name, value) for value in readings.values())
            else:
                level = next(iter(readings.values())) if app else scene_control.audio_level(name, before)
                if isinstance(before, dict) and not args["step"]:
                    continue
                wanted = max(0, min(100, round(level + args["step"])))
            if wanted == before or (isinstance(before, dict) and all(level == wanted for level in before.values())):
                continue
            applied = await self.write(setting, before, wanted, active=active if snapshot else None)
            if applied is None:
                raise HTTPException(409, "执行期间设备状态已变化")
            if snapshot:
                active.record(setting, before, applied)
            if name == "media" and applied != wanted:
                raise SceneCommandError("readback_mismatch")
            # Older Agents can return the channel readback without flagging a failed setter.
            if isinstance(before, dict) and (
                not isinstance(applied, dict) or applied.keys() != before.keys()
                or any(type(level) is not type(wanted) or (
                    abs(level - wanted) > 1 if type(wanted) is int else level != wanted
                ) for level in applied.values())
            ):
                raise SceneCommandError("readback_mismatch")
        return {}

    async def restore(self, previous):
        reports = []
        for setting, (before, applied) in reversed(previous.changes.items()):
            row = {"field": setting.name, "app": setting.app or None}
            try:
                if setting.name == "power" and previous.host_power_undo:
                    # Only restore this recorded snapshot, conditional on the live value still matching.
                    token = power_host_request.set(True)
                    try:
                        observed = await self.write(setting, applied, before)
                    finally:
                        power_host_request.reset(token)
                else:
                    observed = await self.write(setting, applied, before)
                if observed is None:
                    status = "skipped"
                else:
                    if setting.name.endswith("percent"):
                        if isinstance(before, dict):
                            matched = isinstance(observed, dict) and observed.keys() == before.keys() and all(
                                type(observed[key]) is int and abs(observed[key] - level) <= 1
                                for key, level in before.items())
                        else:
                            matched = type(observed) is int and abs(observed - before) <= 1
                    elif setting.name == "power":
                        matched = observed[0] == before[0] and (before[2] is None or observed[2] == before[2])
                    else:
                        matched = type(observed) is type(before) and observed == before
                    status = "restored" if matched else "failed"
                    if not matched:
                        row["detail"] = "readback_mismatch"
            except SceneCommandError as error:
                status = "skipped" if error.detail == scene_control.AUDIO_DEVICE_CHANGED else "failed"
                row.update(error.report())
            except Exception as error:
                logger.warning("Scene restore failed for %s on %s (%s)", setting.name, self.target, type(error).__name__)
                status = "failed"
            reports.append({**row, "status": status})
        return reports
