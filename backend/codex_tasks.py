"""In-memory Codex tasks. All mutable task state belongs to the hub event loop."""
import asyncio
from collections import OrderedDict
from hashlib import sha256
import json
import os
import secrets
from pathlib import Path
from threading import BoundedSemaphore, Lock, Thread
import time
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import Field, ValidationError

from mac_agent.ai_tasks import sanitize_title
from .ai_tasks_hub import SESSION_ID
from . import codex_changes, codex_git
from .codex_access import Actor, Probes, identify, project_directory
from .codex_client import Failure, Server, locate
from .codex_requests import COMMAND, FILE, KINDS, QUESTION, Pending, deny, inner_command, now, path_info, visible
from .config import ConfigModel
from .setup_api import json_object


KEEP = 1800
CLEAN_TIMEOUT = 3
RETRY_WINDOW = 3600
SYSTEM = Actor("System")
MAX_PENDING = 16
MAX_BYTES = 2 * 1024 * 1024


def size(value):
    return len(json.dumps(value, ensure_ascii=False).encode())


def directory_identity(project, manager):
    folder = project_directory(project.path, manager.data_dir, manager.config_path)
    if folder != Path(project.path):
        raise HTTPException(422, "项目路径已更改，请重新选择。")
    stat = folder.stat()
    # On Windows st_dev and st_ino are the volume serial and file index.
    if not stat.st_ino:
        raise HTTPException(422, "项目路径已更改，请重新选择。")
    return folder, stat.st_dev, stat.st_ino


POLICY = {"approvalPolicy": "on-request", "approvalsReviewer": "user"}


class Start(ConfigModel):
    prompt: str = Field(min_length=1, max_length=8000)
    project_id: str = Field(min_length=1, max_length=128)
    access: Literal["read", "write"]
    client_request_id: UUID


def overrides(folder, access):
    path = str(folder)
    common = {**POLICY, "cwd": path, "runtimeWorkspaceRoots": [path]}
    write = access == "write"
    sandbox = {"type": "readOnly", "networkAccess": False}
    if write:
        sandbox.update(type="workspaceWrite", writableRoots=[path], excludeTmpdirEnvVar=True, excludeSlashTmp=True)
    config = {"projects": {path: {"trust_level": "untrusted"}},
              "sandbox_workspace_write.network_access": False,
              "sandbox_workspace_write.exclude_tmpdir_env_var": True,
              "sandbox_workspace_write.exclude_slash_tmp": True,
              "sandbox_workspace_write.writable_roots": [path] if write else []}
    thread = {**common, "ephemeral": False, "sandbox": "workspace-write" if write else "read-only",
              "config": config, "useSearchMcp": False}
    return thread, {**common, "sandboxPolicy": sandbox}


def verify(result, folder, access):
    def canonical(value):
        path = Path(value)
        if not path.is_absolute():
            raise ValueError
        return path.resolve(strict=True)

    try:
        sandbox = result["sandbox"]
        write = access == "write"
        roots = sandbox.get("writableRoots", [])
        workspace = result["runtimeWorkspaceRoots"]
        if (all(result[k] == v for k, v in POLICY.items()) and canonical(result["cwd"]) == folder
                and isinstance(workspace, list) and [canonical(p) for p in workspace] == [folder]
                and sandbox["type"] == ("workspaceWrite" if write else "readOnly")
                and sandbox["networkAccess"] is False and isinstance(roots, list)
                and all(canonical(root).is_relative_to(folder) for root in roots)
                and (not write and not roots or write and "writableRoots" in sandbox
                     and sandbox["excludeTmpdirEnvVar"] is True and sandbox["excludeSlashTmp"] is True)):
            return
    except (ValueError, TypeError, OSError, RuntimeError, KeyError, AttributeError):
        pass
    raise Failure("unsafe_settings")


class Audit:
    def __init__(self, data_dir):
        self.path = data_dir / "codex-audit.jsonl"
        self.lock = Lock()

    def append(self, actor, action, kind, outcome):
        try:
            entry = dict(time=now(), device_name=actor.name,
                         node="host" if actor.node is None else sha256(actor.node.encode()).hexdigest(),
                         action=action, kind=kind, outcome=outcome)
            line = (json.dumps(entry) + "\n").encode()
            with self.lock:
                if self.path.exists() and self.path.stat().st_size + len(line) > 256 * 1024:
                    self.path.replace(self.path.with_suffix(".jsonl.1"))
                with self.path.open("ab") as stream:
                    stream.write(line)
        except Exception:
            pass


class Stale(Exception):
    pass


class TurnEnded(Exception):
    """The turn completed during the final pre-write check."""


def text_input(text):
    return [{"type": "text", "text": text, "text_elements": []}]


class Task:
    def __init__(self, manager, server, tid, actor, project, start, turn_params, identity):
        self.manager, self.server = manager, server
        self.id, self.turn_params = tid, turn_params
        self.project, self.identity = project, identity
        self.cleanup = None
        self.generation = 0
        stamp = now()
        self.turn_started_at = stamp
        self.data = dict(id=tid, status_id="codex:host:" + tid, title=sanitize_title(start.prompt),
                         project=project.name, device_name=actor.name, access=start.access, prompt=visible(start.prompt),
                         state="starting", error=None, started_at=stamp, updated_at=stamp, ended_at=None,
                         revision=0, steps=[], result=None, history=[])
        self.turn = None
        self.stopping = False
        self.turn_ended = asyncio.Event()
        self.bound = asyncio.Event()
        self.pending = []
        self.changes = {}
        self.edits = codex_changes.Edits()
        self.before = None
        self.salt = secrets.token_bytes(16)
        self.claim = asyncio.Lock()
        self.expiry = None

    @property
    def active(self):
        return self.data["ended_at"] is None

    def detail(self):
        return {**self.data, "changes": self.edits.detail(), "pending_count": len(self.pending),
                "request": self.pending[0].view if self.pending else None}

    def status(self):
        d = self.data
        state, detail = d["state"], None
        if state == "needs_user":
            detail = "question" if self.pending[0].view["kind"] == "question" else "approval"
        if state in ("error", "interrupted"):
            detail = "interrupted" if state == "interrupted" else "failed"
            state = "error"
        return dict(id=d["status_id"], tool="codex", device_id="host", device_name=self.manager.hub.host_name,
                    project=d["project"], title=d["title"], state="running" if state == "starting" else state,
                    detail=detail, confidence="confirmed", client="vitals", turn_started_at=self.turn_started_at,
                    last_activity_at=d["updated_at"], ended_at=d["ended_at"], managed=True, revision=d["revision"])

    def change(self, state=None, immediate=False):
        if not self.active:
            return
        d = self.data
        state = state or ("needs_user" if self.pending else "running" if self.turn else "starting")
        immediate |= state != d["state"]
        d.update(state=state, revision=d["revision"] + 1, updated_at=now())
        if state in ("error", "interrupted", "completed"):
            d["ended_at"] = d["updated_at"]
            self.changes.clear()
            self.server.close()
            self.manager.finished(self)
        self.manager.publish(immediate)

    def record(self, pending, actor, outcome):
        self.pending.remove(pending)
        paths = [file["path_info"] for file in pending.view["files"]]
        label = ", ".join(p["text"] for p in paths)[:300] if paths else pending.label()
        self.data["history"].append(dict(at=now(), device_name=actor.name, kind=pending.view["kind"],
                                         outcome=outcome, label=label, paths=paths))
        del self.data["history"][:-100]
        if outcome == "declined":
            self.step(pending.item, pending.view["kind"], label, "declined", paths=paths)

    def expire(self, *, keep_async=False):
        old = [p for p in self.pending if not keep_async or p.rpc is not None]
        for pending in old:
            self.record(pending, SYSTEM, "expired")
        return old

    def finish(self, state, error=None):
        if self.active:
            self.expire()
            self.data["error"] = error
            self.change(state)

    def step(self, item, kind, text, status, code=None, paths=None):
        steps = self.data["steps"]
        old = next((s for s in steps if s["id"] == item), None)
        if old:
            if old["status"] == "declined":
                return
            steps.remove(old)
        steps.append(dict(id=item, kind=kind, text=text[:300], status=status, at=now()))
        if paths:
            steps[-1]["paths"] = paths
        if code:
            steps[-1]["code"] = code
        del steps[:-50]

    def add_pending(self, pending, index=None):
        if len(self.pending) >= MAX_PENDING:
            raise Failure()
        folder = self.identity[0]
        view = pending.view
        for extra in view["extra_folders"].values():
            extra["info"] = path_info(folder, extra.pop("path"))
        if view["cwd"]:
            view["cwd_info"] = path_info(folder, pending.params["cwd"])
        for file in view["files"]:
            file["path_info"] = path_info(folder, file["path"])
            if file["move_path"]:
                file["move_info"] = path_info(folder, file["move_path"])
        self.check_bytes(pending)
        self.pending.insert(len(self.pending) if index is None else index, pending)

    def check_bytes(self, extra=None):
        requests = self.pending + ([extra] if extra else [])
        available = MAX_BYTES - size(self.changes) - sum(size(p.params) + size(p.view) for p in requests)
        if len(self.changes) > 256 or available < 0:
            raise Failure()
        self.edits.fit(available)
        return available

    def item_event(self, method, params):
        item = params.get("item") or {}
        key = item.get("id") or params.get("itemId")
        if not isinstance(key, str) or len(key) > 256:
            raise Failure()
        kind = item.get("type")
        status = "running"
        if method == "item/completed":
            status = {"failed": "failed", "declined": "declined"}.get(item.get("status"), "done")
        replaced = False
        if kind == "fileChange" or method == "item/fileChange/patchUpdated":
            changes = item.get("changes", params.get("changes", []))
            if method == "item/completed":
                self.changes.pop(key, None)
                for pending in self.pending.copy():
                    if pending.item == key and pending.view["kind"] == "file":
                        self.record(pending, SYSTEM, "expired")
                        replaced = True
            else:
                if len(changes) > 1024 or size(changes) > MAX_BYTES:
                    raise Failure()
                self.generation += 1
                self.changes[key] = (self.generation, changes)
                self.check_bytes()
                for i, pending in enumerate(self.pending):
                    if pending.item == key and pending.view["kind"] == "file":
                        self.record(pending, SYSTEM, "expired")
                        self.add_pending(Pending.create(FILE, pending.rpc, pending.params, changes, self.generation), i)
                        replaced = True
            paths = [path_info(self.identity[0], c["path"]) for c in changes]
            self.step(key, "file", ", ".join(p["text"] for p in paths), status, paths=paths)
        elif kind == "commandExecution":
            command = item["command"]
            if status in ("done", "failed"):
                self.edits.command()
            self.step(key, "command", visible((inner_command(command) or command)[:300]), status)
        elif kind == "agentMessage":
            text = visible(item.get("text", "")[:20000])
            self.step(key, "message", text, status)
            if status == "done":
                self.data["result"] = text[:20000]
                if item.get("delivery") == "async" and item.get("questions"):
                    self.add_pending(Pending.create(QUESTION, None, dict(
                        turnId=self.turn, itemId=key, questions=item["questions"])))
                    replaced = True
        else:
            return
        self.change(immediate=replaced)

    def configured(self):
        return any(p.id == self.project.id and Path(p.path) == self.identity[0]
                   for p in self.manager.config.projects)

    async def guard(self, actor, pending=None, *, project=True):
        if project:
            identity = await asyncio.to_thread(directory_identity, self.project, self.manager)
            if not self.configured() or identity != self.identity:
                raise HTTPException(422, "项目路径已更改，请重新选择。")
        self.manager.check(actor)
        if not self.active or self.stopping:
            raise Stale
        if pending:
            if (not self.pending or self.pending[0] is not pending
                    or (pending.rpc is not None and pending.turn != self.turn)):
                raise Stale
            if pending.view["kind"] == "file" and pending.generation != self.changes.get(pending.item, (0,))[0]:
                raise Stale

    async def begin(self, text, actor, pending=None, record=None):
        def sent():
            if record:
                record()
            self.turn_started_at = now()
            self.bound.clear()
            self.turn_ended.clear()
            self.turn = self.cleanup = None
            self.changes.clear()
            self.data["result"] = None
            self.change()

        def bind(result):
            turn = result["turn"]["id"]
            if not isinstance(turn, str) or not turn or len(turn) > 256:
                raise Failure()
            self.turn = turn
            self.edits.begin()
            self.bound.set()
            if not self.stopping:
                self.change()

        await self.server.call("turn/start", {**self.turn_params, "threadId": self.id,
                               "input": text_input(text)},
                               guard=lambda: self.guard(actor, pending), committed=sent, bind=bind)

    async def clean(self):
        params = {"threadId": self.id}
        await self.server.call("thread/backgroundTerminals/clean", params)
        while True:
            reply = await self.server.call("thread/backgroundTerminals/list", params)
            if not isinstance(reply["data"], list):
                raise Failure()
            if reply["data"]:
                params.pop("cursor", None)
                await asyncio.sleep(0.15)
            elif reply["nextCursor"] is None:
                return
            elif isinstance(reply["nextCursor"], str) and reply["nextCursor"] != params.get("cursor"):
                params["cursor"] = reply["nextCursor"]
            else:
                raise Failure()

    async def settle(self, status):
        try:
            async with asyncio.timeout(CLEAN_TIMEOUT):
                if self.stopping and not self.turn:
                    try:
                        await asyncio.wait_for(self.bound.wait(), CLEAN_TIMEOUT / 3)
                    except TimeoutError:
                        pass
                if self.stopping and self.turn and not self.turn_ended.is_set():
                    try:
                        async with asyncio.timeout(CLEAN_TIMEOUT / 3):
                            await self.server.call("turn/interrupt", {"threadId": self.id, "turnId": self.turn})
                    except (Failure, TimeoutError):
                        pass
                await self.clean()
        except Exception:
            if not self.stopping:
                self.finish("error", "cleanup_failed")
                return
        if not self.active:
            return
        if self.stopping:
            self.finish("interrupted")
        elif status == "completed" and self.pending:
            self.cleanup = None
        elif status in ("interrupted", "completed"):
            self.finish(status)
        else:
            self.finish("error", "turn_failed")

    def stop(self):
        if self.active and not self.stopping:
            self.stopping = True
            self.expire()
            self.change(immediate=True)
            if not self.cleanup:
                self.cleanup = asyncio.create_task(self.settle("interrupted"))
        return self.cleanup

    async def interrupt(self):
        if cleanup := self.stop():
            await asyncio.shield(cleanup)

    async def deliver(self, text, actor, pending, record):
        async def steer_guard():
            await self.guard(actor, pending)
            if self.turn_ended.is_set():
                raise TurnEnded

        if not self.turn_ended.is_set():
            try:
                result = await self.server.call("turn/steer", {
                    "threadId": self.id, "expectedTurnId": self.turn, "input": text_input(text)
                }, guard=steer_guard)
            except TurnEnded:
                pass
            except Failure as error:
                # Only an explicit rejection can be retried. The completion
                # notification may follow the rejection on the same pipe.
                if error.code != "rpc_error":
                    raise
                try:
                    await asyncio.wait_for(self.turn_ended.wait(), CLEAN_TIMEOUT)
                except TimeoutError:
                    raise error from None
            else:
                if result.get("turnId") != self.turn:
                    raise Failure()
                if pending not in self.pending:
                    raise Stale
                record()
                # Completion and even terminal cleanup can precede the ACK.
                if self.turn_ended.is_set() and not self.cleanup and not self.pending:
                    self.finish("completed")
                return
        if self.cleanup:
            await asyncio.shield(self.cleanup)
        await self.begin(text, actor, pending, record)

    async def answer(self, key, body, actor):
        try:
            async with self.claim:
                pending = self.pending[0] if self.pending else None
                if not pending or pending.view["id"] != key:
                    raise Stale
                outcome, reply = pending.answer(body)

                def record():
                    self.record(pending, actor, outcome)
                    self.change(immediate=True)

                if pending.rpc is None:
                    await self.deliver(reply, actor, pending, record)
                else:
                    await self.server.send({"id": pending.rpc, "result": reply}, committed=record,
                                           guard=lambda: self.guard(actor, pending, project=outcome != "declined"))
        except Stale:
            return JSONResponse({"detail": "请求已处理或已过期。", "task": self.detail()}, 409)
        except Failure as error:
            self.finish("interrupted" if self.stopping else "error", error.code)
            return self.detail()
        await asyncio.to_thread(self.manager.audit.append, actor, "answer", pending.view["kind"], outcome)
        return self.detail()


# Keep blocked filesystem calls out of the shared executor. Two spare
# workers allow recovery after a timeout without unbounded thread creation.
_GIT_WORKERS = BoundedSemaphore(4)


async def git_worker(read, timeout):
    if not _GIT_WORKERS.acquire(blocking=False):
        raise TimeoutError
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def deliver(value, error):
        if not future.done():
            if error:
                future.set_exception(error)
            else:
                future.set_result(value)

    def work():
        try:
            try:
                result = read()
            except Exception as error:
                loop.call_soon_threadsafe(deliver, None, error)
            else:
                loop.call_soon_threadsafe(deliver, result, None)
        except RuntimeError:
            pass  # loop closed during shutdown
        finally:
            _GIT_WORKERS.release()

    thread = Thread(target=work, daemon=True, name="codex-project")
    try:
        thread.start()
    except RuntimeError:
        _GIT_WORKERS.release()
        raise TimeoutError from None
    try:
        return await asyncio.wait_for(future, timeout)
    finally:
        if future.cancelled() and os.name == "nt" and thread.is_alive():
            import ctypes
            from ctypes import wintypes
            kernel = ctypes.WinDLL("kernel32")
            kernel.OpenThread.restype = wintypes.HANDLE
            handle = kernel.OpenThread(1, False, thread.native_id)  # THREAD_TERMINATE
            if handle:
                try:
                    if thread.is_alive():
                        kernel.CancelSynchronousIo(wintypes.HANDLE(handle))
                finally:
                    kernel.CloseHandle(wintypes.HANDLE(handle))


class CodexTasks:
    def __init__(self, config, hub, data_dir, config_path):
        self.config, self.hub = config, hub
        hub.codex_tasks_enabled = config.enabled
        if config.enabled:
            hub.codex_tasks_revision = secrets.token_urlsafe(16)
        self.data_dir, self.config_path = data_dir, config_path
        self.audit = Audit(data_dir)
        self.tasks = {}
        self.starts = {}
        self.ids = OrderedDict()
        self.probes = Probes()
        self.launching = set()
        self.git_runs = set()
        self.drain = None
        self.done = OrderedDict()
        self.push = None
        self.last_push = 0
        self.shutdown = False

    def publish(self, immediate=True):
        delay = self.last_push + 1 - time.monotonic()
        if not immediate and delay > 0:
            if not self.push:
                self.push = asyncio.get_running_loop().call_later(delay, self.publish)
            return
        if self.push:
            self.push.cancel()
            self.push = None
        self.last_push = time.monotonic()
        self.hub.managed = {t.data["status_id"]: t.status() for t in self.tasks.values()}
        self.hub.request_ids = {t.data["status_id"]: t.pending[0].view["id"]
                                for t in self.tasks.values() if t.pending}
        self.hub.refresh()

    def forget(self, tid):
        task = self.tasks.pop(tid)
        task.expiry.cancel()
        self.done.pop(tid)
        self.publish()

    def finished(self, task):
        self.done[task.id] = None
        task.expiry = asyncio.get_running_loop().call_later(KEEP, self.forget, task.id)
        if len(self.done) > 20:
            self.forget(next(iter(self.done)))

    def lost(self, server, code):
        for task in list(self.tasks.values()):
            if task.server is server and task.active:
                if task.stopping:
                    task.finish("interrupted")
                else:
                    task.finish("error", code)

    async def configure(self, config):
        if self.shutdown:
            return
        self.config = config
        self.hub.codex_tasks_revision = secrets.token_urlsafe(16)
        self.hub.codex_tasks_enabled = config.enabled
        self.hub.refresh()
        if not config.enabled:
            await self.clear()
        else:
            await asyncio.gather(*(t.interrupt() for t in self.tasks.values() if t.active and not t.configured()))

    def begin_shutdown(self):
        self.shutdown = True
        self.probes.close()
        if not self.drain and (self.config.enabled or self.tasks or self.starts):
            self.drain = asyncio.create_task(self.clear())
        return self.drain

    async def stop(self):
        if drain := self.begin_shutdown():
            await asyncio.shield(drain)

    async def clear(self):
        self.probes.close()
        for server in list(self.launching):
            server.close()
        cleanups = [t.stop() for t in self.tasks.values() if t.active]
        if cleanups:
            await asyncio.gather(*cleanups)
        for task in self.tasks.values():
            if task.expiry:
                task.expiry.cancel()
        self.tasks.clear()
        self.done.clear()
        self.ids.clear()
        if not self.shutdown:
            self.probes = Probes()
        if self.hub.managed or self.push or self.hub.codex_tasks_enabled:
            self.hub.codex_tasks_enabled = False
            self.publish()

    async def event(self, server, message):
        method = message["method"]
        params = message.get("params") or {}
        if method == "thread/settings/updated":
            settings = params["threadSettings"]
            folder, access = server.policy
            # ThreadSettings uses sandboxPolicy and puts workspace roots on environments.
            for env in settings.get("environments") or []:
                if env["environmentId"] != "local":
                    raise Failure("unsafe_settings")
                verify({**settings, "sandbox": settings["sandboxPolicy"], "cwd": env["cwd"],
                        "runtimeWorkspaceRoots": env["runtimeWorkspaceRoots"]}, folder, access)
            verify({"runtimeWorkspaceRoots": [str(folder)], **settings,
                    "sandbox": settings["sandboxPolicy"]}, folder, access)
            return
        task = self.tasks.get(params.get("threadId") or params.get("conversationId"))
        live = task and task.active and task.server is server and not task.stopping
        if task and task.server is server and task.stopping:
            return
        if "id" in message:
            rpc = message["id"]
            if type(rpc) not in (int, str) or len(str(rpc)) > 256 or (live and any(
                    p.rpc == rpc for p in task.pending)):
                raise Failure()
            if (live and task.turn and params.get("turnId") == task.turn and not task.turn_ended.is_set()
                    and method in KINDS and isinstance(params.get("itemId"), str) and 0 < len(params["itemId"]) <= 256):
                if size(params) > 512 * 1024:
                    raise Failure()
                try:
                    generation, changes = task.changes.get(params["itemId"], (0, []))
                    pending = Pending.create(method, rpc, params, changes, generation)
                except (KeyError, ValueError, TypeError, AttributeError):
                    pass
                else:
                    task.add_pending(pending)
                    task.change(immediate=True)
                    return
            if live:
                task.step(os.urandom(8).hex(), "message", "", "declined", "unsupported_request")
                task.change()

            async def still_running():
                if self.shutdown or not self.config.enabled or (task and task.stopping):
                    raise Stale

            try:
                await server.send(deny(method, rpc), guard=still_running)
            except Stale:
                return
            return
        if not task or not task.active or task.server is not server:
            return
        if method == "serverRequest/resolved":
            for pending in task.pending:
                if pending.rpc is not None and pending.rpc == params["requestId"]:
                    task.record(pending, SYSTEM, "expired")
                    task.change(immediate=True)
                    break
        elif (method == "turn/diff/updated" and task.turn and params.get("turnId") == task.turn
              and not task.turn_ended.is_set()):
            rows, cut = await asyncio.to_thread(codex_changes.parse, task.identity[0], params.get("diff"))
            if task.active:
                if params.get("_truncated") and rows:
                    rows[-1]["truncated"] = True
                task.edits.replace((rows, cut or bool(params.get("_truncated"))), task.check_bytes())
                task.change()
        elif method == "turn/completed":
            turn = params["turn"]
            if task.turn and turn["id"] == task.turn and not task.turn_ended.is_set():
                task.turn_ended.set()
                if task.expire(keep_async=turn["status"] == "completed"):
                    task.change(immediate=True)
                if not task.stopping:
                    task.cleanup = asyncio.create_task(task.settle(turn["status"]))
        elif (method in {"item/started", "item/completed", "item/fileChange/patchUpdated"}
              and live and task.turn and params.get("turnId") == task.turn and not task.turn_ended.is_set()):
            task.item_event(method, params)

    def check(self, actor):
        if not self.config.enabled or self.shutdown:
            raise HTTPException(409, "Codex 任务已关闭。")
        if actor is None or (actor.node and not any(d.node_id == actor.node for d in self.config.devices)):
            raise HTTPException(403, "此设备没有访问权限。")
        if not self.hub.windows_host:
            raise HTTPException(409, "仅支持 Windows 主机。")

    def get(self, tid):
        if tid not in self.tasks:
            raise HTTPException(404, "找不到这项任务。")
        return self.tasks[tid]

    async def read_project(self, slot, project, identity, salt, before=None, file_id=None, *, baseline=False):
        if slot in self.git_runs or len(self.git_runs) >= 2:
            raise HTTPException(429, "正在读取项目变更，请稍后重试。")
        self.git_runs.add(slot)
        timeout = 3 if baseline else 5
        deadline = time.monotonic() + timeout

        def read():
            try:
                if directory_identity(project, self) != identity:
                    raise codex_git.Unavailable()
                result = codex_git.snapshot(identity[0], salt, before, file_id,
                                            base=self.data_dir / "git-preview",
                                            baseline=baseline, timeout=deadline - time.monotonic())
                if directory_identity(project, self) != identity:
                    raise codex_git.Unavailable()
                return result
            except HTTPException:
                raise codex_git.Unavailable() from None
            except codex_git.Unavailable:
                raise
            except (Failure, OSError, ValueError, RuntimeError):
                raise codex_git.Unavailable("failed") from None

        try:
            return await git_worker(read, timeout)
        finally:
            self.git_runs.discard(slot)

    async def baseline(self, server, project, identity):
        try:
            return await self.read_project(server, project, identity, b"", baseline=True)
        except Exception:
            # Optional context must never prevent starting a turn.
            return None

    async def project_changes(self, task, actor, file_id=None):
        try:
            if not task.configured():
                raise codex_git.Unavailable()
            result = await self.read_project(task, task.project, task.identity, task.salt, task.before, file_id)
            if not task.configured():
                raise codex_git.Unavailable()
            return result
        except (TimeoutError, codex_git.Unavailable) as error:
            reason = "timeout" if isinstance(error, TimeoutError) else error.reason
            if file_id is None:
                return codex_git.unavailable(reason)
            if reason == "secret":
                raise HTTPException(409, "敏感文件不提供差异预览。") from None
            if reason == "unknown":
                raise HTTPException(404, "找不到这项变更。") from None
            raise HTTPException(409, "无法读取项目变更。") from None
        finally:
            self.check(actor)
            if self.get(task.id) is not task:
                raise HTTPException(404, "找不到这项任务。")

    async def start(self, actor, start):
        self.check(actor)
        key = start.client_request_id
        fingerprint = sha256(start.model_dump_json().encode()).digest()
        for old, (_, tid, expires) in list(self.ids.items()):
            if expires <= time.monotonic() and tid not in self.tasks:
                del self.ids[old]
        if key in self.ids or key in self.starts:
            previous = self.ids[key][0] if key in self.ids else self.starts[key][0]
            if previous != fingerprint:
                raise HTTPException(409, "请求编号已用于其他任务。")
            if key in self.starts:
                return await asyncio.shield(self.starts[key][1])
            tid = self.ids[key][1]
            if tid not in self.tasks:
                raise HTTPException(409, "任务记录已过期，请新建任务。")
            return self.get(tid)
        reservations = sum(k not in self.ids for k in self.starts)
        if len(self.ids) + reservations >= 1024:
            raise HTTPException(429, "任务记录已满，请稍后重试。")
        if sum(t.active for t in self.tasks.values()) + reservations >= 3:
            raise HTTPException(429, "最多同时运行三项任务。")
        project = next((p for p in self.config.projects if p.id == start.project_id), None)
        if not project or not start.prompt.strip():
            raise HTTPException(422, "请选择有效的项目并输入任务内容。")
        running = asyncio.create_task(self.create(actor, project, start, fingerprint))
        self.starts[key] = fingerprint, running
        return await asyncio.shield(running)

    async def create(self, actor, project, start, fingerprint):
        key = start.client_request_id
        config = self.config
        server = Server(self.event, self.lost)
        self.launching.add(server)
        task = baseline = None
        try:
            self.check(actor)
            if project not in self.config.projects:
                raise HTTPException(409, "设置已更改，请重试。")
            identity = await asyncio.to_thread(directory_identity, project, self)
            folder = identity[0]
            server.policy = folder, start.access
            exe = await self.probes.cached(locate)
            self.check(actor)
            if config is not self.config:
                raise HTTPException(409, "设置已更改，请重试。")
            await server.start(exe)
            self.check(actor)
            thread_params, turn_params = overrides(folder, start.access)
            baseline = asyncio.create_task(self.baseline(server, project, identity))
            result = await server.call("thread/start", thread_params)
            await asyncio.to_thread(verify, result, folder, start.access)
            tid = result["thread"]["id"]
            if not SESSION_ID.fullmatch(tid) or tid in self.tasks:
                raise Failure()
            await server.check_mcp(tid)
            self.check(actor)
            if config is not self.config or server.closed:
                raise Failure()
            task = Task(self, server, tid, actor, project, start, turn_params, identity)
            self.launching.remove(server)
            self.tasks[tid] = task
            self.ids[key] = fingerprint, tid, time.monotonic() + RETRY_WINDOW
            self.publish()
            try:
                try:
                    task.before = await asyncio.wait_for(baseline, 1)
                except TimeoutError:
                    task.before = None
                await task.begin(start.prompt, actor)
            except Stale:
                await task.interrupt()
            except Failure as error:
                task.finish("error", error.code)
            await asyncio.to_thread(self.audit.append, actor, "start", start.access, task.data["error"] or "started")
            return task
        except (Failure, KeyError, TypeError, OSError, AttributeError) as error:
            code = error.code if isinstance(error, Failure) else "protocol_error"
            await asyncio.to_thread(self.audit.append, actor, "start", start.access, code)
            raise HTTPException(409, "无法安全启动 Codex 任务。") from None
        finally:
            if baseline and not baseline.done():
                baseline.cancel()
            if server in self.launching:
                self.launching.remove(server)
                server.close()
            elif task and task.active and not task.turn and not task.stopping:
                task.finish("error", "server_start")
            self.starts.pop(key, None)


def codex_router(manager):
    router = APIRouter(prefix="/api/codex-tasks", include_in_schema=False)

    async def authorized(request):
        if request.method == "POST" and not request.scope.get("vitals.client_ip"):
            raise HTTPException(403, "无法验证设备地址。")
        actor = None
        if manager.config.enabled and not manager.shutdown:
            actor, _ = await identify(request, manager)
        manager.check(actor)
        return actor

    @router.get("/access")
    async def access(request: Request):
        actor = reason = None
        if not manager.config.enabled or manager.shutdown:
            reason = "disabled"
        elif not manager.hub.windows_host:
            reason = "unsupported"
        else:
            actor, reason = await identify(request, manager)
            if actor:
                try:
                    await manager.probes.cached(locate)
                except (Failure, OSError) as error:
                    reason = error.code if isinstance(error, Failure) else "codex_missing"
        if not manager.config.enabled or manager.shutdown:
            actor, reason = None, "disabled"
        elif actor and actor.node and not any(d.node_id == actor.node for d in manager.config.devices):
            actor, reason = None, "device_not_allowed"
        return {"enabled": manager.config.enabled and not manager.shutdown, "available": reason is None,
                "allowed": actor is not None, "reason": reason, "projects": [{"id": p.id, "name": p.name} for p in manager.config.projects]
                if actor else []}

    @router.post("", status_code=201)
    async def create(request: Request):
        actor = await authorized(request)
        try:
            start = Start.model_validate(await json_object(request))
        except ValidationError:
            raise HTTPException(422, "任务参数无效。") from None
        manager.check(actor)
        task = await manager.start(actor, start)
        manager.check(actor)
        return task.detail()

    @router.get("/{task_id}")
    async def detail(task_id: str, request: Request):
        await authorized(request)
        return manager.get(task_id).detail()

    @router.get("/{task_id}/changes")
    async def changes(task_id: str, request: Request):
        await authorized(request)
        return manager.get(task_id).edits.view()

    @router.get("/{task_id}/changes/project")
    @router.get("/{task_id}/changes/project/{file_id}")
    async def project(task_id: str, request: Request, file_id: str | None = None):
        actor = await authorized(request)
        return await manager.project_changes(manager.get(task_id), actor, file_id)

    @router.post("/{task_id}/requests/{request_id}")
    async def answer(task_id: str, request_id: str, request: Request):
        actor = await authorized(request)
        body = await json_object(request)
        manager.check(actor)
        result = await asyncio.shield(manager.get(task_id).answer(request_id, body, actor))
        manager.check(actor)
        return result

    @router.post("/{task_id}/interrupt")
    async def interrupt(task_id: str, request: Request):
        actor = await authorized(request)
        task = manager.get(task_id)
        await task.interrupt()
        await asyncio.to_thread(manager.audit.append, actor, "interrupt", task.data["access"], task.data["state"])
        manager.check(actor)
        return task.detail()

    return router

