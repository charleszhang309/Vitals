"""Device Deck profiles, their global revision, and runtime API."""

import asyncio
import json
import re
from dataclasses import dataclass
from time import monotonic
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from starlette.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints, ValidationInfo, field_validator, model_validator

from .agents import DEVICE_PATTERN, SceneDispatch

from .control import power_host_request
from .command_limits import BurstLimit
from .deck_actions import DeckActions, PluginCallError, execute_macro, on_enter_allowed, parameters
from .deck_icons import MAX_ICON_VALUE_LENGTH, validate_icon_value
from .deck_scenes import SCENE_TRANSITION_TIMEOUT, ActiveScene, SceneCommandError, SceneControls, Transition
from .launchers import LauncherId
from .streaming import EventStreamResponse


GRIDS = {"3x2": 6, "4x3": 12, "5x3": 15, "6x3": 18}
PALETTES = ("slate", "blue", "teal", "green", "amber", "pink", "purple", "red")
Key = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,48}$")]
DeviceKey = Annotated[str, StringConstraints(pattern=DEVICE_PATTERN)]
Generation = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]
AutoApp = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^[^/\\:\x00-\x1f]+$")]
REVISION_CONFLICT = "Deck 已在另一台设备修改，请重新载入后再保存"
MAX_PROFILES = 32
MAX_LAYOUT_BYTES = 256 * 1024
RUN_RESERVATION_SECONDS = 30


@dataclass(frozen=True)
class RunReservation:
    generation: str
    client_ip: str
    revision: int
    scene: str
    slot: int
    next_step: int
    expires_at: float


class LayoutBodyRoute(APIRoute):
    """Limit draft bytes before FastAPI reads JSON and keep validation errors private."""

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def preview_request(request: Request):
            if request.method in {"POST", "PUT"}:
                # A compact save wraps the document with a revision and two field names.
                limit = MAX_LAYOUT_BYTES + 64 if request.method == "PUT" else MAX_LAYOUT_BYTES
                length = request.headers.get("content-length", "").lstrip("0")
                if length.isascii() and length.isdecimal() and (len(length) > 10 or int(length) > limit):
                    raise HTTPException(413, "Deck 布局超过大小限制")
                receive = request.receive
                consumed = 0

                async def bounded_receive():
                    nonlocal consumed
                    message = await receive()
                    consumed += len(message.get("body", b""))
                    if consumed > limit:
                        raise HTTPException(413, "Deck 布局超过大小限制")
                    return message

                request = Request(request.scope, receive=bounded_receive)
            try:
                return await handle(request)
            except RequestValidationError:
                raise HTTPException(422, "Deck 按键配置无效") from None

        return preview_request


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Action(Model):
    id: Key
    params: dict = Field(default_factory=dict, max_length=24)

    @model_validator(mode="after")
    def valid_parameters(self):
        parameters(self.id, self.params)
        return self


class Step(Model):
    action: Action
    delay_ms: int = Field(default=0, ge=0, le=3000)

    @property
    def skip_on_enter(self):
        # Older layouts could save Open Playlist before it became manual-only.
        return (self.action.id == "plugin" and self.action.params.get("plugin_id") == "music-plus"
                and self.action.params.get("action_id") == "open-playlist")


class Feedback(Model):
    plugin_id: Key
    feedback_id: Key | None = None
    variable_id: Key | None = None
    args: dict = Field(default_factory=dict, max_length=24)

    @model_validator(mode="after")
    def selector(self):
        if (self.feedback_id is None) == (self.variable_id is None) or (self.variable_id and self.args):
            raise ValueError("请选择一个插件状态或变量")
        return self


class Tile(Model):
    kind: Literal["action", "toggle", "live", "folder"] = "action"
    title: str = Field(default="", max_length=40)
    icon: str = Field(default="", max_length=MAX_ICON_VALUE_LENGTH)
    color: Literal[PALETTES] = "slate"
    span: Literal[1, 2] = 1
    steps: list[Step] = Field(default_factory=list, max_length=8)
    page: Key | None = None
    live: Literal["cpu", "gpu", "focus", "ai", "ai_tasks", "system", "peripherals", "memory", "network"] | None = None
    live_source: str | None = Field(default=None, max_length=48)
    feedback: Feedback | None = None

    @field_validator("icon")
    @classmethod
    def check_icon(cls, icon: str) -> str:
        return validate_icon_value(icon)

    @field_validator("span", mode="before")
    @classmethod
    def check_span(cls, span):
        if type(span) is not int:
            raise ValueError("Deck 按键宽度无效")
        return span

    @model_validator(mode="after")
    def check_kind(self):
        if self.live == "ai_tasks" and self.span != 1:
            raise ValueError("AI 任务按键只能占一格")
        if self.live_source is not None and self.live == "ai" and self.live_source not in {
            "auto", "codex", "claude", "deepseek", "openai", "anthropic", "vitals"
        }:
            raise ValueError("AI 用量来源无效")
        if self.live_source is not None and self.live == "peripherals" and not re.fullmatch(r"[a-z0-9_-]{1,48}", self.live_source):
            raise ValueError("外设标识无效")
        if self.kind in {"action", "toggle"}:
            valid = bool(self.steps) and not self.page and not self.live and (self.kind == "toggle" or not self.feedback)
        elif self.kind == "folder":
            valid = bool(self.page) and not (self.steps or self.live or self.feedback)
        else:
            valid = not (self.steps or self.page) and bool(self.live) != bool(self.feedback)
        if not valid or sum(step.delay_ms for step in self.steps) > 10_000:
            raise ValueError("Deck 按键配置无效")
        return self


class Scene(Model):
    id: Key
    on_enter: list[Step] = Field(default_factory=list, max_length=8)
    restore_on_leave: bool = False
    icon: str = Field(default="", max_length=16)
    color: Literal[PALETTES] = "slate"
    auto_apps: list[AutoApp] = Field(default_factory=list, max_length=16)
    title: str = Field(min_length=1, max_length=32)
    grid: Literal[tuple(GRIDS)] = "4x3"
    folder: bool = False
    tiles: list[Tile | None] = Field(default_factory=list, max_length=18)

    @field_validator("auto_apps")
    @classmethod
    def normalize_apps(cls, apps):
        normalized = [app.lower() if app.lower().endswith(".exe") else app for app in apps]
        if any(not app.strip() or app != app.strip() or len(app) > 128 for app in normalized):
            raise ValueError("Invalid app identity")
        return normalized

    @model_validator(mode="after")
    def capacity(self, info: ValidationInfo):
        if sum(step.delay_ms for step in self.on_enter) > 10_000:
            raise ValueError("场景进入动作总延时不能超过 10 秒")
        context = info.context or {}
        if not context.get("stored") and not self.allows_on_enter(stored=context.get("saving")):
            raise ValueError("场景进入动作不能包含客户端操作")
        if len(self.tiles) > GRIDS[self.grid] or not self.title.strip():
            raise ValueError("Deck 场景配置无效")
        columns = int(self.grid[0])
        for index, tile in enumerate(self.tiles):
            if tile and tile.span == 2 and ((index + 1) % columns == 0 or
                                           (index + 1 < len(self.tiles) and self.tiles[index + 1])):
                raise ValueError("宽键需要同一行右侧有空位")
        return self

    def allows_on_enter(self, *, stored=False):
        return all((stored and step.skip_on_enter) or on_enter_allowed(step.action.id, step.action.params)
                   for step in self.on_enter)


class Layout(Model):
    auto_switch: bool = True
    version: Literal[1] = 1
    scenes: list[Scene] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def scene_links(self):
        apps = [app for scene in self.scenes for app in scene.auto_apps]
        if len(apps) != len(set(apps)):
            raise ValueError("Duplicate foreground app")
        ids = {scene.id for scene in self.scenes}
        if len(ids) != len(self.scenes) or all(scene.folder for scene in self.scenes):
            raise ValueError("Deck 至少需要一个独立场景")
        if any(tile.page not in ids or tile.page == scene.id
               for scene in self.scenes for tile in scene.tiles if tile and tile.kind == "folder"):
            raise ValueError("Deck 文件夹链接无效")
        return self

    def tile(self, scene_id, slot):
        for scene in self.scenes:
            if scene.id == scene_id and 0 <= slot < len(scene.tiles) and scene.tiles[slot]:
                return scene.tiles[slot]
        raise HTTPException(404, "找不到该 Deck 按键")


def default_layout():
    def action(title, icon, identifier, args=None, kind="action", color="slate"):
        return Tile(kind=kind, title=title, icon=icon, color=color, steps=[Step(action=Action(id=identifier, params=args or {}))])

    return Layout(scenes=[
        Scene(id="daily", title="日常", grid="3x2", tiles=[
            action("", "🔈", "mute", kind="toggle", color="blue"),
            action("", "⏱", "focus", {"action": "toggle"}, kind="toggle", color="teal"),
            action("", "▣", "preset", {"preset": "region_screenshot"}, color="slate"),
            Tile(kind="live", live="cpu", icon="🌡", color="amber"),
            Tile(kind="live", live="ai", icon="✦", color="purple"),
            Tile(kind="folder", page="desktop", icon="▦", color="blue"),
        ]),
        Scene(id="media", title="媒体", grid="3x2", tiles=[
            action("", "⏮", "media", {"action": "previous"}),
            action("", "⏯", "media", {"action": "toggle"}, kind="toggle", color="blue"),
            action("", "⏭", "media", {"action": "next"}),
            action("", "−", "volume", {"step": -10}),
            action("", "+", "volume", {"step": 10}),
            Tile(kind="live", live="gpu", icon="🌡", color="amber"),
        ]),
        Scene(id="desktop", title="工作", grid="3x2", folder=True, tiles=[
            action("", "←", "preset", {"preset": "desktop_left"}),
            action("", "→", "preset", {"preset": "desktop_right"}),
            action("", "◉", "desktop", {"action": "display_off"}),
        ]),
    ])


class WriteLayout(Model):
    revision: int = Field(ge=0)
    layout: Layout

    @field_validator("layout", mode="before")
    @classmethod
    def parse_for_save(cls, value):
        # Only a revision-checked save can compare legacy steps with the stored profile.
        return Layout.model_validate(value, context={"saving": True})


class Selection(Model):
    revision: int = Field(ge=0)
    scene: Key
    slot: int = Field(ge=0, lt=18)


class Run(Selection):
    target: DeviceKey = "hub"
    step: int | None = Field(default=None, ge=0, lt=8)
    clipboard: str | None = Field(default=None, max_length=20000)
    generation: Generation | None = None


class CancelRun(Model):
    target: DeviceKey
    generation: Generation


class Activate(Model):
    revision: int = Field(ge=0)
    device: DeviceKey | None = None
    target: DeviceKey = "hub"
    scene: Key
    expected_generation: Generation


class FeedbackRequest(Model):
    revision: int = Field(ge=0)
    scene: Key
    slots: list[Annotated[int, Field(ge=0, lt=18)]] = Field(max_length=18)
    target: DeviceKey = "hub"


class FaderChange(Model):
    percent: int | None = Field(default=None, ge=0, le=100)
    muted: StrictBool | None = None
    input_percent: int | None = Field(default=None, ge=0, le=100)
    input_muted: StrictBool | None = None

    @model_validator(mode="after")
    def has_change(self):
        if not self.model_dump(exclude_none=True):
            raise ValueError("至少设置一项音频控制")
        return self


def seed_deck_profiles(db):
    db.execute("INSERT OR IGNORE INTO deck_layout VALUES (1, 0, ?)", (default_layout().model_dump_json(),))
    db.execute("""INSERT OR IGNORE INTO deck_profiles (device_id, document)
                  SELECT 'hub', document FROM deck_layout WHERE id=1""")


def next_deck_revision(revision):
    return 1 if revision >= 2**53 - 2 else revision + 1


class DeckStore:
    def __init__(self, connect):
        self.connect = connect
        self.changed = asyncio.Event()
        self.foreground = {}
        self.notified_revision = None

    def initialize(self):
        with self.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS deck_layout (
                id INTEGER PRIMARY KEY CHECK (id = 1), revision INTEGER NOT NULL, document TEXT NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS deck_profiles (
                device_id TEXT PRIMARY KEY NOT NULL, document TEXT NOT NULL
            )""")
            seed_deck_profiles(db)

    def resolved(self, db, device):
        revision, source, document = db.execute("""
            SELECT l.revision, p.device_id, p.document FROM deck_layout l CROSS JOIN deck_profiles p
            WHERE l.id=1 AND p.device_id IN ('hub', ?) ORDER BY p.device_id=? DESC LIMIT 1
        """, (device, device)).fetchone()
        profiles = [row[0] for row in db.execute(
            "SELECT device_id FROM deck_profiles ORDER BY device_id='hub' DESC, device_id")]
        return {"revision": revision, "device": device, "source": source, "profiles": profiles,
                "layout": Layout.model_validate_json(document, context={"stored": True})}

    def read(self, device="hub"):
        with self.connect() as db:
            db.execute("BEGIN")
            return self.resolved(db, device)

    def advance_revision(self, db, revision):
        if revision > 2**53 - 1:
            raise HTTPException(409, "Deck 布局版本无效")
        if not db.execute("UPDATE deck_layout SET revision=? WHERE id=1 AND revision=?",
                          (next_deck_revision(revision), revision)).rowcount:
            raise HTTPException(409, REVISION_CONFLICT)

    def write(self, payload, device="hub"):
        with self.connect() as db:
            self.advance_revision(db, payload.revision)
            layout = payload.layout
            migrate = any(step.skip_on_enter for scene in layout.scenes for step in scene.on_enter)
            if migrate:
                stored = self.resolved(db, device)["layout"]
                previous = {scene.id: scene.on_enter for scene in stored.scenes}
                layout = layout.model_copy(deep=True)
                for scene in layout.scenes:
                    # Match each old step at most once, in its original scene.
                    remaining = previous.get(scene.id, [])
                    for step in scene.on_enter:
                        if step.skip_on_enter:
                            if step not in remaining:
                                raise HTTPException(422, "场景进入动作不能包含客户端操作")
                            remaining.remove(step)
                    scene.on_enter = [step for step in scene.on_enter if not step.skip_on_enter]
            document = layout.model_dump_json()
            if len(document.encode()) > MAX_LAYOUT_BYTES:
                raise HTTPException(413, "Deck 布局超过大小限制")
            other_profiles = db.execute("SELECT count(*) FROM deck_profiles WHERE device_id<>?", (device,)).fetchone()[0]
            if other_profiles >= MAX_PROFILES:
                raise HTTPException(413, "Deck 布局超过大小限制")
            db.execute("""INSERT INTO deck_profiles (device_id, document) VALUES (?, ?)
                          ON CONFLICT(device_id) DO UPDATE SET document=excluded.document""", (device, document))
            if device == "hub":
                db.execute("UPDATE deck_layout SET document=? WHERE id=1", (document,))
            result = self.resolved(db, device)
            if migrate:
                result["playlist_removed"] = True
            return result

    def delete(self, device, revision):
        with self.connect() as db:
            self.advance_revision(db, revision)
            if device == "hub":
                raise HTTPException(422, "无法删除主机的 Deck 布局")
            if not db.execute("DELETE FROM deck_profiles WHERE device_id=?", (device,)).rowcount:
                raise HTTPException(404, "找不到该设备的 Deck 布局")
            return self.resolved(db, device)

    async def publish(self, revision):
        self.notified_revision = revision
        self.wake()

    def wake(self):
        self.changed.set()
        self.changed = asyncio.Event()

    def set_foreground(self, device, value):
        if self.foreground.get(device) == value:
            return
        if value is None:
            self.foreground.pop(device, None)
        else:
            self.foreground[device] = value
        self.wake()

    async def events(self, device=None):
        notified = self.notified_revision
        revision = (await asyncio.to_thread(self.read))["revision"]
        yield f"data: {revision}\n\n"
        last_app = object()
        while True:
            changed = self.changed
            if self.notified_revision != notified:
                notified = self.notified_revision
                if notified != revision:
                    revision = notified
                    yield f"data: {revision}\n\n"
            value = self.foreground.get(device)
            if device is not None and value != last_app:
                last_app = value
                payload = json.dumps({"device": device, "foreground_app": value})
                yield f"event: foreground\ndata: {payload}\n\n"
            try:
                await asyncio.wait_for(changed.wait(), 20)
            except asyncio.TimeoutError:
                yield ": keepalive\n\n"


def deck_router(store: DeckStore, actions: DeckActions):
    router = APIRouter(prefix="/api/deck", tags=["deck"])
    executing = set()
    active = {}
    entering = {}
    generations = {}
    initial_generation = uuid4().hex
    scene_sequence = 0
    layout_lock = asyncio.Lock()

    def affected(device, source, target):
        return source == device or (source == "hub" and target == device)

    async def edit(device, method, *args):
        async with layout_lock:
            if any(affected(device, *transition.key) for transition in entering.values()):
                raise HTTPException(409, "该设备正在切换 Deck 场景")
            result = await asyncio.to_thread(method, *args)
            for key in list(active):
                if affected(device, *key):
                    previous = active.pop(key)
                    if key[0] == device == result["source"]:
                        scene = next((s for s in result["layout"].scenes if s.id == previous.scene), None)
                        if scene:
                            active[key] = previous if scene == previous.definition else ActiveScene(scene.id, definition=scene)
            await store.publish(result["revision"])
            return result
    # All mutations happen on the router's event loop, without intervening awaits.
    run_rates = {}
    reservations: dict[str, RunReservation] = {}
    next_sweep = 0

    def generation(target):
        return generations.get(target, initial_generation)

    def client_key(request, target):
        client_ip = request.scope.get("vitals.client_ip") or (request.client.host if request.client else "local")
        return client_ip, target

    def reservation_for(target):
        reservation = reservations.get(target)
        if target not in executing and reservation and reservation.expires_at <= monotonic():
            del reservations[target]
            return None
        return reservation

    def admit(client):
        nonlocal next_sweep
        now = monotonic()
        if now >= next_sweep:
            for key, rate in list(run_rates.items()):
                if not rate.timestamps or rate.timestamps[-1] <= now - 1:
                    del run_rates[key]
            for target, reservation in list(reservations.items()):
                if target not in executing and reservation.expires_at <= now:
                    del reservations[target]
            next_sweep = now + 1
        if client not in run_rates:
            run_rates[client] = BurstLimit(60)
        run_rates[client].take(now)

    async def check_launchers(scenes):
        ids = {step.action.params.get("id") for scene in scenes for step in scene.on_enter if step.action.id == "launcher"}
        if ids:
            settings = await asyncio.to_thread(actions.settings_now)
            if any(entry.kind == "url" and entry.id in ids for entry in settings.launchers):
                raise HTTPException(422, "场景进入动作不能打开客户端链接")

    async def load_profile(device, target):
        loaded = await asyncio.to_thread(store.read, target)
        if device is not None and device not in {target, loaded["source"]}:
            raise HTTPException(404, "找不到该 Deck 配置")
        return loaded

    def pending_info(transition):
        return {"device": transition.key[0], "scene": transition.scene, "command_id": transition.command_id}

    def current(revision, device):
        loaded = store.read(device)
        if loaded["revision"] != revision:
            raise HTTPException(409, REVISION_CONFLICT)
        return loaded["layout"]

    @router.get("")
    def layout(response: Response, device: DeviceKey = "hub"):
        response.headers["Cache-Control"] = "no-store"
        return store.read(device)

    router.route_class = LayoutBodyRoute

    @router.put("")
    async def save(payload: WriteLayout, device: DeviceKey = "hub"):
        await check_launchers(payload.layout.scenes)
        return await edit(device, store.write, payload, device)

    router.route_class = APIRoute

    @router.delete("/profiles/{device}")
    async def remove_profile(device: DeviceKey, revision: Annotated[int, Field(ge=0)]):
        return await edit(device, store.delete, device, revision)

    previews = APIRouter(route_class=LayoutBodyRoute)

    @previews.post("/validate")
    async def validate(document: Layout):
        if len(document.model_dump_json().encode()) > MAX_LAYOUT_BYTES:
            raise HTTPException(413, "Deck 布局超过大小限制")
        await check_launchers(document.scenes)
        return document

    @router.get("/events")
    async def events(device: DeviceKey | None = None):
        return EventStreamResponse(store.events(device), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    @router.get("/catalog")
    async def catalog(response: Response):
        response.headers["Cache-Control"] = "no-store"
        return await actions.catalog()

    @router.get("/audio")
    async def audio(target: DeviceKey, request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        _, snapshot = actions.target(target)
        return await actions.audio(request.app.state.media_client, snapshot)

    @router.post("/audio")
    async def set_audio(change: FaderChange, request: Request, target: DeviceKey = "hub"):
        volume = await actions.set_faders(target, request.app.state.media_client, change.model_dump(exclude_none=True))
        return Response(status_code=204) if volume is None else volume

    def skipped_playlist():
        return {"status": "skipped", "detail": "场景进入时已跳过打开歌单"}

    @router.get("/scene/active")
    async def active_scene(response: Response, target: DeviceKey = "hub", device: DeviceKey | None = None):
        response.headers["Cache-Control"] = "no-store"
        async with layout_lock:
            loaded = await load_profile(device, target)
            key = loaded["source"], target
            previous = active.get(key)
            transition = entering.get(target)
            # Pending activations finish through this route. Replay notices only, never effects.
            notices = []
            if previous:
                steps = previous.definition.on_enter
                if previous.enter_error:
                    steps = steps[:previous.enter_error["step"]]
                notices = [skipped_playlist() for step in steps if step.skip_on_enter]
            return {"device": key[0], "target": target, "revision": loaded["revision"],
                    **({"results": notices} if notices else {}),
                    "generation": generation(target), "scene": previous.scene if previous else None,
                    "pending": pending_info(transition) if transition else None,
                    "restore": previous.restore if previous else [], "enter_error": previous.enter_error if previous else None}

    @router.post("/scene/activate")
    async def activate(payload: Activate, request: Request, response: Response, manual: bool = False):
        nonlocal scene_sequence
        target = payload.target
        platform, _ = actions.target(target)
        if target != "hub" and platform != "macos":
            raise HTTPException(409, "场景激活仅支持主机和 Mac Agent")

        async def switch():
            # Only an explicit navigation may keep the initiating request's host authority.
            # Older clients do not distinguish foreground activation, so default to remote control.
            if not manual:
                power_host_request.set(False)
            current = ActiveScene(scene.id, definition=scene, host_power_undo=power_host_request.get())

            def still_active(candidate):
                pending = entering.get(target)
                return candidate is current and (pending is transition or (
                    pending is None and active.get(key) is current and generation(target) == transition.generation
                ))

            controls = SceneControls(actions, target, request.app.state.media_client, transition, still_active)
            results = []
            try:
                if previous:
                    current.restore = await controls.restore(previous)
                for index, step in enumerate(scene.on_enter):
                    if step.skip_on_enter:
                        results.append(skipped_playlist())
                        continue
                    try:
                        if step.delay_ms:
                            await controls.delay(step.delay_ms / 1000)
                        results.append(await controls.enter(step.action, current, scene.restore_on_leave))
                    except SceneCommandError as error:
                        current.enter_error = {"step": index, **error.report()}
                        break
                    except Exception as error:
                        current.enter_error = {"step": index, "detail": error.detail if isinstance(error, HTTPException)
                                               else "Deck 场景动作执行失败"}
                        break
                active[key] = current
                generations[target] = transition.generation
                return {**base, "generation": generations[target], "noop": False, "results": results,
                        "restore": current.restore, "enter_error": current.enter_error}
            finally:
                entering.pop(target, None)
                executing.discard(target)

        async with layout_lock:
            loaded = await load_profile(payload.device, target)
            if payload.expected_generation != generation(target):
                raise HTTPException(409, "stale")
            if payload.revision != loaded["revision"]:
                raise HTTPException(409, REVISION_CONFLICT)
            scene = next((item for item in loaded["layout"].scenes if item.id == payload.scene), None)
            if scene is None:
                raise HTTPException(404, "找不到该 Deck 场景")
            key = loaded["source"], target
            base = {"device": key[0], "target": target, "scene": scene.id, "revision": payload.revision}
            previous = active.get(key)
            transition = entering.get(target)
            duplicate = transition is not None and transition.key == key and transition.scene == scene.id
            if transition is None and previous and previous.scene == scene.id:
                return {**base, "generation": generation(target), "noop": True, "results": [], "restore": [],
                        "enter_error": previous.enter_error}
            if not duplicate:
                if target in executing or reservation_for(target):
                    raise HTTPException(409, "该设备正在执行 Deck 动作")
                if not scene.allows_on_enter(stored=True):
                    raise HTTPException(422, "场景进入动作不能包含客户端操作")
                await check_launchers([scene])
                # Reading launcher settings can yield to a tile run.
                if target in executing or reservation_for(target):
                    raise HTTPException(409, "该设备正在执行 Deck 动作")
                if scene.on_enter or (previous and previous.changes):
                    admit(client_key(request, target))
                scene_sequence += 1
                epoch = actions.agents.scene_epoch if target != "hub" else initial_generation
                dispatch = SceneDispatch(epoch, scene_sequence, monotonic() + SCENE_TRANSITION_TIMEOUT)
                transition = Transition(key, scene.id, asyncio.get_running_loop().create_future(), dispatch, uuid4().hex)
                entering[target] = transition
                executing.add(target)
                transition.task = asyncio.create_task(switch())

        # An HTTP disconnect must not interrupt a partially applied scene.
        await asyncio.wait({transition.task, transition.late}, return_when=asyncio.FIRST_COMPLETED)
        if transition.task.done():
            result = transition.task.result()
            return {**result, "noop": True, "results": [], "restore": []} if duplicate else result
        response.status_code = 202
        return {**base, "generation": payload.expected_generation, "status": "pending", "command_id": transition.command_id}

    def selected_tile(target, revision, scene, slot):
        return current(revision, target).tile(scene, slot)

    @router.get("/launchers/{launcher_id}/open", include_in_schema=False)
    async def open_link(launcher_id: LauncherId, target: DeviceKey, revision: int, scene: Key,
                        slot: Annotated[int, Field(ge=0, lt=18)], generation_token: Generation):
        async with layout_lock:
            tile = await asyncio.to_thread(selected_tile, target, revision, scene, slot)
            if target in entering or generation_token != generation(target):
                raise HTTPException(409, "stale")
            if not any(step.action.id == "launcher" and step.action.params.get("id") == launcher_id for step in tile.steps):
                raise HTTPException(404, "找不到该启动项")
            return RedirectResponse(f"/api/control/launchers/{launcher_id}/open",
                                    headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    @previews.get("/preview")
    async def preview(response: Response, target: DeviceKey, revision: Annotated[int, Field(ge=0)],
                      scene: Key, slot: Annotated[int, Field(ge=0, lt=18)]):
        tile = await asyncio.to_thread(selected_tile, target, revision, scene, slot)
        response.headers["Cache-Control"] = "no-store"
        return await actions.preview(tile.steps, target)

    @previews.post("/preview")
    async def preview_draft(tile: Tile, response: Response, target: DeviceKey):
        response.headers["Cache-Control"] = "no-store"
        return await actions.preview(tile.steps, target)

    router.include_router(previews)

    @router.post("/run/cancel", status_code=204)
    async def cancel_run(payload: CancelRun, request: Request):
        reservation = reservation_for(payload.target)
        if (reservation and reservation.generation == payload.generation
                and reservation.client_ip == client_key(request, payload.target)[0]):
            del reservations[payload.target]
        return Response(status_code=204)

    @router.post("/run")
    async def run(payload: Run, request: Request):
        target = payload.target
        client = client_key(request, target)
        reservation = reservation_for(target)
        continuation = payload.step is not None and payload.step > 0
        if target in executing or (reservation and (
                not continuation or payload.generation != reservation.generation or client[0] != reservation.client_ip)):
            raise HTTPException(409, "busy")
        if continuation:
            if not reservation or (payload.revision, payload.scene, payload.slot, payload.step) != (
                    reservation.revision, reservation.scene, reservation.slot, reservation.next_step):
                raise HTTPException(409, "stale")
            # Keep the grant cancellable until the step settles.
        elif payload.generation is None:
            raise HTTPException(409, "请重新加载 Deck 后再使用此按键。")
        elif payload.generation != generation(target):
            raise HTTPException(409, "stale")
        executing.add(target)
        try:
            actions.target(target)
            if not continuation:
                admit(client)
            tile = await asyncio.to_thread(selected_tile, payload.target, payload.revision, payload.scene, payload.slot)
            steps = tile.steps
            if not steps or (payload.step is not None and payload.step >= len(steps)):
                raise HTTPException(422, "找不到该 Deck 动作")
            if payload.step is not None:
                steps = [steps[payload.step]]
            media_client = request.app.state.media_client

            def invoke(action):
                if action.id == "clipboard":
                    return actions.invoke(action, target, media_client, clipboard=payload.clipboard)
                return actions.invoke(action, target, media_client)

            try:
                result = await execute_macro(steps, invoke)
            except (ValueError, OSError, RuntimeError) as error:
                raise HTTPException(409, str(error) if type(error) in {ValueError, RuntimeError} else "Deck 动作执行失败") from None
            if payload.step is None:
                return {"results": result}
            run_generation = reservation.generation if continuation else uuid4().hex
            if payload.step + 1 < len(tile.steps) and (not continuation or reservations.get(target) is reservation):
                reservations[target] = RunReservation(run_generation, client[0], payload.revision, payload.scene,
                                                      payload.slot, payload.step + 1, monotonic() + RUN_RESERVATION_SECONDS)
            return {"results": result, "generation": run_generation}
        finally:
            if continuation and reservations.get(target) is reservation:
                reservations.pop(target, None)
            executing.discard(payload.target)

    @router.post("/feedback")
    async def feedback(payload: FeedbackRequest, response: Response):
        response.headers["Cache-Control"] = "no-store"
        loaded = await asyncio.to_thread(current, payload.revision, payload.target)
        values, variables, variable_errors = {}, {}, {}
        for slot in dict.fromkeys(payload.slots):
            spec = loaded.tile(payload.scene, slot).feedback
            if not spec:
                continue
            try:
                if spec.variable_id:
                    if spec.plugin_id in variable_errors:
                        values[slot] = variable_errors[spec.plugin_id]
                        continue
                    if spec.plugin_id not in variables:
                        variables[spec.plugin_id] = await actions.plugin_call(actions.plugins.get_variables, spec.plugin_id)
                    value = variables[spec.plugin_id].get(spec.variable_id)
                else:
                    value = await actions.plugin_call(actions.plugins.get_state, spec.plugin_id, spec.feedback_id, spec.args)
                values[slot] = value
            except HTTPException as error:
                values[slot] = {"error": error.feedback if isinstance(error, PluginCallError) else "plugin_error"}
                if spec.variable_id:
                    variable_errors[spec.plugin_id] = values[slot]
        return {"values": values}

    return router
